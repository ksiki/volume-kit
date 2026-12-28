"""Многопанельный интерактивный график CVD & OI Flow на чистом QPainter.

Тонкий координатор: состояние виджета, двухслойный HiDPI-кэш (базовый
QPixmap + оверлей crosshair), hover/tooltip, жесты мыши/колеса.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QMouseEvent,
    QPainter,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.labels import PANEL_ORDER
from app.tools.cvd_oi_flow.paint_cache import (
    PaintStyles,
    build_styles,
    theme_token,
)
from app.tools.cvd_oi_flow.renderers import (
    RenderContext,
    compute_panel_rects,
    paint_base,
    paint_overlay,
)
from app.tools.cvd_oi_flow.scaling import PanelScale
from app.tools.cvd_oi_flow.tooltip import build_tooltip_html
from app.tools.cvd_oi_flow.viewport import TimeViewport

_MAX_BASE_SIDE = 8192
_MAX_BASE_PIXELS = 16_000_000


class CvdOiFlowChart(QWidget):
    """5 синхронизированных панелей с одним TimeViewport и crosshair."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bundle: DashboardBundle | None = None
        self._data: ChartData | None = None
        self._bundle_key: tuple[str, str] | None = None
        self._bundle_rev = 0
        self._viewport = TimeViewport()
        self._visible_panels: dict[str, bool] = {key: True for key in PANEL_ORDER}
        # Хук Stage 3: ручные шкалы панелей (в Stage 2 все в режиме auto).
        self._panel_scales: dict[str, PanelScale] = {
            key: PanelScale() for key in PANEL_ORDER
        }
        self._price_mode = "candles"
        self._oi_mode = "line"
        self._oi_show_exchanges = False
        self._hover_pos: QPointF | None = None
        self._panning = False
        self._pan_start_x = 0.0
        self._pan_anchor = 0.0
        self._tooltip_index: int | None = None

        self.setMouseTracking(True)
        self.setMinimumHeight(420)

        self._tooltip = QFrame(self)
        self._tooltip.setObjectName("OiChartTooltip")
        self._tooltip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        tooltip_lay = QVBoxLayout(self._tooltip)
        tooltip_lay.setContentsMargins(10, 8, 10, 8)
        self._tooltip_label = QLabel("")
        self._tooltip_label.setTextFormat(Qt.TextFormat.RichText)
        self._tooltip_label.setWordWrap(True)
        self._tooltip_label.setMaximumWidth(380)
        self._tooltip_label.setStyleSheet(
            "color: #F8FAFC; font-size: 12px; background: transparent;"
        )
        tooltip_lay.addWidget(self._tooltip_label)
        self._tooltip.hide()

        # Кэш базового слоя.
        self._styles: PaintStyles = build_styles()
        self._theme_token: tuple = theme_token()
        self._base_pixmap: QPixmap | None = None
        self._base_key: tuple | None = None
        self._base_build_count = 0
        self._overlay_paint_count = 0
        # Кэш геометрии панелей.
        self._panel_rects_cache: list[tuple[str, QRectF]] | None = None
        self._panel_rects_key: tuple | None = None
        # Диапазоны шкал последнего базового слоя (хук Stage 3: Y-бейдж).
        self._resolved_ranges: dict[str, tuple[float, float]] = {}
        # Хуки Stage 3/4 (в Stage 2 не используются).
        self._overlay_painters: list = []
        self._header_provider: object | None = None
        self._test_dpr: float | None = None

    # ==================== ПУБЛИЧНЫЙ API ====================

    def set_bundle(
        self, bundle: DashboardBundle, *, reset_view: bool = False
    ) -> None:
        new_key = (bundle.symbol, bundle.timeframe)
        old_key = self._bundle_key
        self._bundle = bundle
        self._data = ChartData.from_bundle(bundle)
        self._bundle_key = new_key
        self._bundle_rev += 1
        n = self._data.n
        if reset_view or old_key != new_key or self._viewport.visible_count <= 0:
            self._viewport.reset(n)
        else:
            self._viewport.clamp(n)
        self._viewport.hover_index = None
        self._hover_pos = None
        self._tooltip_index = None
        self._tooltip.hide()
        self.update()

    def set_panel_visibility(self, visible: dict[str, bool]) -> None:
        self._visible_panels = {
            key: bool(visible.get(key, True)) for key in PANEL_ORDER
        }
        if not any(self._visible_panels.values()):
            self._viewport.hover_index = None
            self._hover_pos = None
            self._tooltip_index = None
            self._tooltip.hide()
        self.update()

    def set_display_modes(
        self,
        *,
        price_mode: str,
        oi_mode: str,
        oi_show_exchanges: bool,
    ) -> None:
        self._price_mode = str(price_mode).strip().lower()
        self._oi_mode = str(oi_mode).strip().lower()
        self._oi_show_exchanges = bool(oi_show_exchanges)
        self.update()

    def reset_view(self) -> None:
        n = self._data.n if self._data is not None else 0
        self._viewport.reset(n)
        self.update()

    @property
    def viewport(self) -> TimeViewport:
        return self._viewport

    # ==================== ХУКИ STAGE 3/4 ====================

    def invalidate_render_cache(self) -> None:
        """Сбросить кэш базового слоя (например, при смене темы)."""
        self._base_key = None
        self._base_pixmap = None
        self.update()

    def set_overlay_painters(self, painters: list | None) -> None:
        """Хук Stage 4: колбэки ``fn(QPainter, RenderContext)`` над базой, под crosshair."""
        self._overlay_painters = list(painters or [])
        self.update()

    def set_header_provider(self, provider) -> None:
        """Хук Stage 3: ``provider(RenderContext, panel_key) -> list[(text,color)] | None``."""
        self._header_provider = provider
        self._base_key = None
        self.update()

    # ==================== ГЕОМЕТРИЯ ====================

    def _visible_panel_keys(self) -> list[str]:
        return [key for key in PANEL_ORDER if self._visible_panels.get(key, True)]

    def _panel_rects(self) -> list[tuple[str, QRectF]]:
        keys = self._visible_panel_keys()
        cache_key = (self.width(), self.height(), tuple(keys))
        if (
            self._panel_rects_cache is not None
            and self._panel_rects_key == cache_key
        ):
            return self._panel_rects_cache
        rects = compute_panel_rects(self.width(), self.height(), keys)
        self._panel_rects_key = cache_key
        self._panel_rects_cache = rects
        return rects

    @staticmethod
    def _x_bounds(panels: list[tuple[str, QRectF]]) -> tuple[float, float]:
        if not panels:
            return 0.0, 0.0
        rect = panels[0][1]
        return rect.left(), rect.width()

    def _visible_indices(self) -> tuple[int, int]:
        data = self._data
        n = data.n if data is not None else 0
        if n <= 0:
            return 0, -1
        start, end = self._viewport.view_start_end(n)
        first = max(0, math.floor(start))
        last = min(n - 1, math.ceil(end))
        if last < first:
            return 0, -1
        return first, last

    def _panel_at(self, pos: QPointF):
        for _key, rect in self._panel_rects():
            if rect.contains(pos):
                return rect
        return None

    # ==================== КЭШ И КОНТЕКСТ РЕНДЕРА ====================

    def _effective_dpr(self) -> float:
        if self._test_dpr is not None:
            dpr = float(self._test_dpr)
        else:
            dpr = float(self.devicePixelRatioF())
        if not math.isfinite(dpr) or dpr <= 0.0:
            return 1.0
        return max(1.0, min(4.0, dpr))

    def _refresh_theme(self) -> None:
        token = theme_token()
        if token != self._theme_token:
            self._styles = build_styles()
            self._theme_token = token
            self._base_key = None

    def _build_context(
        self,
        panels: list[tuple[str, QRectF]],
        first: int,
        last: int,
        data: ChartData,
    ) -> RenderContext:
        bundle = self._bundle
        assert bundle is not None
        n = data.n
        left = panels[0][1].left()
        width = panels[0][1].width()
        start, _ = self._viewport.view_start_end(n)
        slot = self._viewport.slot_width(width, n)
        ctx = RenderContext(
            data=data,
            bundle=bundle,
            panels=panels,
            visible_keys=self._visible_panel_keys(),
            price_mode=self._price_mode,
            oi_mode=self._oi_mode,
            oi_show_exchanges=self._oi_show_exchanges,
            styles=self._styles,
            scales=self._panel_scales,
            first=first,
            last=last,
            n=n,
            start=start,
            slot=slot,
            left=left,
            width=width,
            edge_first=max(0, first - 1),
            edge_last=min(n - 1, last + 1),
            visible_count=float(self._viewport.visible_count),
            widget_width=self.width(),
            widget_height=self.height(),
            header_provider=self._header_provider,
        )
        # Один и тот же словарь: значения переживают кэш-хит базового слоя.
        ctx.resolved_ranges = self._resolved_ranges
        return ctx

    def _base_cache_key(self, ctx: RenderContext) -> tuple:
        bundle = self._bundle
        dpr_key = round(self._effective_dpr(), 3)
        scale_state = tuple(
            (key, sc.auto, sc.min_val, sc.max_val)
            for key in PANEL_ORDER
            for sc in (self._panel_scales.get(key) or PanelScale(),)
        )
        return (
            self._bundle_rev,
            id(bundle),
            getattr(bundle, "updated_at_ms", 0),
            round(float(self._viewport.visible_count), 6),
            round(float(self._viewport.anchor_from_end), 6),
            round(float(self._viewport.right_offset_bars), 6),
            ctx.n,
            tuple(ctx.visible_keys),
            self._price_mode,
            self._oi_mode,
            self._oi_show_exchanges,
            ctx.widget_width,
            ctx.widget_height,
            dpr_key,
            scale_state,
            theme_token(),
        )

    def _render_base_pixmap(self, ctx: RenderContext) -> QPixmap | None:
        w, h = ctx.widget_width, ctx.widget_height
        if w <= 0 or h <= 0:
            return None
        dpr = self._effective_dpr()
        px_w = max(1, round(w * dpr))
        px_h = max(1, round(h * dpr))
        if (
            px_w > _MAX_BASE_SIDE
            or px_h > _MAX_BASE_SIDE
            or px_w * px_h > _MAX_BASE_PIXELS
        ):
            return None
        pixmap = QPixmap(px_w, px_h)
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(self._styles.surface_color)
        painter = QPainter(pixmap)
        try:
            painter.setClipRect(QRectF(0.0, 0.0, float(w), float(h)))
            paint_base(painter, ctx)
        finally:
            painter.end()
        return pixmap

    # ==================== ОТРИСОВКА ====================

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        data = self._data
        if data is None or data.n <= 0:
            painter.fillRect(self.rect(), self._styles.surface_color)
            painter.setPen(self._styles.text_muted_color)
            painter.setFont(self._styles.ui11)
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Нет данных для отображения",
            )
            return
        panels = self._panel_rects()
        if not panels:
            painter.fillRect(self.rect(), self._styles.surface_color)
            painter.setPen(self._styles.text_muted_color)
            painter.setFont(self._styles.ui11)
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Все панели скрыты — включите хотя бы одну на тулбаре",
            )
            return
        first, last = self._visible_indices()
        if last < first:
            painter.fillRect(self.rect(), self._styles.surface_color)
            return
        self._refresh_theme()
        ctx = self._build_context(panels, first, last, data)
        key = self._base_cache_key(ctx)
        if key != self._base_key:
            self._base_pixmap = self._render_base_pixmap(ctx)
            self._base_key = key
            self._base_build_count += 1
        # Z-order: 1) кэшированная база, 2) Stage 4 оверлеи, 3) crosshair,
        # 4) дочерний QFrame-тултип (рисуется Qt отдельно поверх виджета).
        if self._base_pixmap is not None:
            painter.drawPixmap(QPointF(0.0, 0.0), self._base_pixmap)
        else:
            paint_base(painter, ctx)
        paint_overlay(
            painter,
            ctx,
            self._viewport.hover_index,
            self._overlay_painters,
        )
        self._overlay_paint_count += 1

    # ==================== СОБЫТИЯ ТЕМЫ / DPR ====================

    def event(self, event: QEvent) -> bool:
        dpr_change = getattr(QEvent.Type, "DevicePixelRatioChange", None)
        if dpr_change is not None and event.type() == dpr_change:
            self._base_key = None
            self._base_pixmap = None
            self.update()
        return super().event(event)

    def changeEvent(self, event: QEvent) -> None:
        etype = event.type()
        if etype in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
            QEvent.Type.FontChange,
        ):
            self._refresh_theme()
            self._base_key = None
            self._base_pixmap = None
            self.update()
        super().changeEvent(event)

    # ==================== ТУЛТИП ====================

    def _update_tooltip(self) -> None:
        data = self._data
        bundle = self._bundle
        index = self._viewport.hover_index
        if (
            data is None
            or bundle is None
            or index is None
            or not (0 <= index < data.n)
        ):
            self._tooltip.hide()
            self._tooltip_index = None
            return
        if self._tooltip_index == index and self._tooltip.isVisible():
            self._position_tooltip()
            return
        self._tooltip_label.setMaximumWidth(
            max(240, min(360, self.width() - 40))
        )
        self._tooltip_label.setText(build_tooltip_html(data, bundle, index))
        self._tooltip.adjustSize()
        self._tooltip_index = index
        self._position_tooltip()
        self._tooltip.show()
        self._tooltip.raise_()

    def _position_tooltip(self) -> None:
        if self._hover_pos is None or not self._tooltip.isVisible():
            return
        x = int(self._hover_pos.x() + 14)
        y = int(self._hover_pos.y() + 14)
        x = max(4, min(x, self.width() - self._tooltip.width() - 4))
        y = max(4, min(y, self.height() - self._tooltip.height() - 4))
        self._tooltip.move(x, y)

    # ==================== ИНТЕРАКТИВНОСТЬ ====================

    def _update_hover_from_pos(
        self, pos: QPointF, *, request_update: bool = True
    ) -> None:
        data = self._data
        panels = self._panel_rects()
        if not panels or data is None or data.n <= 0:
            self._viewport.hover_index = None
            self._hover_pos = None
            self._tooltip_index = None
            self._tooltip.hide()
            return
        rect = self._panel_at(pos)
        if rect is None:
            had_hover = self._viewport.hover_index is not None
            self._viewport.hover_index = None
            self._hover_pos = None
            self._tooltip_index = None
            self._tooltip.hide()
            if request_update and had_hover:
                self.update()
            return
        left, width = self._x_bounds(panels)
        new_index = self._viewport.index_at_x(
            pos.x(), left, width, data.n
        )
        old_index = self._viewport.hover_index
        self._viewport.hover_index = new_index
        self._hover_pos = pos
        if new_index == old_index:
            if new_index is None:
                if self._tooltip.isVisible():
                    self._tooltip.hide()
                    self._tooltip_index = None
            else:
                # Индекс не изменился: только перепозиционируем тултип,
                # без пересборки HTML/adjustSize/перерисовки.
                self._position_tooltip()
            return
        self._update_tooltip()
        if request_update:
            self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:
        data = self._data
        if data is None or data.n <= 0:
            return
        panels = self._panel_rects()
        if not panels or self._panel_at(event.position()) is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 0.82 if delta > 0 else 1.22
        left, width = self._x_bounds(panels)
        fraction = (event.position().x() - left) / max(1.0, width)
        self._viewport.zoom(factor, fraction, data.n)
        self._update_hover_from_pos(event.position(), request_update=False)
        self.update()
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        data = self._data
        if (
            event.button() == Qt.MouseButton.LeftButton
            and data is not None
            and data.n > 0
            and self._panel_at(event.position()) is not None
        ):
            self._panning = True
            self._pan_start_x = event.position().x()
            self._pan_anchor = self._viewport.anchor_from_end
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._tooltip.hide()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        data = self._data
        if self._panning:
            panels = self._panel_rects()
            if panels and data is not None and data.n > 0:
                _left, width = self._x_bounds(panels)
                slot = self._viewport.slot_width(width, data.n)
                if slot > 0:
                    delta_bars = (event.position().x() - self._pan_start_x) / slot
                    self._viewport.anchor_from_end = self._pan_anchor + delta_bars
                    self._viewport.clamp(data.n)
            self._tooltip.hide()
            self.update()
            event.accept()
            return
        self._update_hover_from_pos(event.position())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._panning and event.button() == Qt.MouseButton.LeftButton:
            self._panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event) -> None:
        self._viewport.hover_index = None
        self._hover_pos = None
        self._tooltip_index = None
        self._panning = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._tooltip.hide()
        self.update()
        super().leaveEvent(event)
