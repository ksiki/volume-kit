"""Многопанельный интерактивный график CVD & OI Flow на чистом QPainter.

Тонкий координатор: состояние виджета, двухслойный HiDPI-кэш (базовый
QPixmap + оверлей заголовков/crosshair), hover/tooltip (Alt-only), жесты
мыши/колеса/осей/сплиттеров, клавиатурная навигация.
"""

from __future__ import annotations

import copy
import logging
import math

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import QFrame, QLabel, QMenu, QVBoxLayout, QWidget

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.base_render import (
    draw_furniture,
    raster_enabled,
    render_base_raster,
)
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.drawing_renderer import build_scene, paint_drawings
from app.tools.cvd_oi_flow.drawing_storage import DrawingsRepository
from app.tools.cvd_oi_flow.drawings import (
    DEFAULT_DRAW_COLOR,
    MMB_DRAG_THRESHOLD_PX,
    TOOL_CURSOR,
    TOOL_HLINE,
    TOOL_MEASURE,
    TOOL_TREND,
    TOOL_VLINE,
    TOOLS,
    DrawingDrag,
    DrawingHit,
    DrawingSet,
    DrawingStore,
    HLine,
    MeasureSelection,
    PanelGeometry,
    PendingDraw,
    TrendLine,
    VLine,
    dragged_hline_value,
    dragged_trend_body,
    dragged_vline_ts,
    geom_y_to_value,
    hit_test_drawings,
    is_drawing_visible,
    new_drawing_id,
    scope_for_panel,
    snap_to_ohlc,
    snap_ts_ms,
    ts_to_bar_index,
    ts_to_x,
    x_to_ts_ms,
)
from app.tools.cvd_oi_flow.hit_test import (
    KIND_JUMP,
    KIND_PLOT,
    KIND_SPLITTER,
    KIND_X_AXIS,
    KIND_Y_AXIS,
    HitResult,
    compute_jump_rect,
    cursor_name_for,
    hit_test,
)
from app.tools.cvd_oi_flow.labels import MIN_PANEL_HEIGHT, PANEL_ORDER, PANEL_WEIGHTS
from app.tools.cvd_oi_flow.paint_cache import (
    PaintStyles,
    build_styles,
    theme_token,
)
from app.tools.cvd_oi_flow.raster import ImageBuffer
from app.tools.cvd_oi_flow.renderers import (
    RenderContext,
    compute_panel_rects,
    paint_base,
    paint_overlay,
)
from app.tools.cvd_oi_flow.scaling import PanelScale, resize_range
from app.tools.cvd_oi_flow.tooltip import build_tooltip_html
from app.tools.cvd_oi_flow.viewport import DEFAULT_VIEW_BARS, TimeViewport

_MAX_BASE_SIDE = 8192
_MAX_BASE_PIXELS = 16_000_000
_SETTLE_MS = 120
_HOVER_THROTTLE_MS = 8
_MAX_UNDO = 100

log = logging.getLogger(__name__)

_CURSOR_SHAPES: dict[str, Qt.CursorShape] = {
    "cross": Qt.CursorShape.CrossCursor,
    "size_ver": Qt.CursorShape.SizeVerCursor,
    "size_hor": Qt.CursorShape.SizeHorCursor,
    "size_all": Qt.CursorShape.SizeAllCursor,
    "pointing_hand": Qt.CursorShape.PointingHandCursor,
    "arrow": Qt.CursorShape.ArrowCursor,
}

_TOOL_KEYS: dict[int, str] = {
    Qt.Key.Key_H: TOOL_HLINE,
    Qt.Key.Key_T: TOOL_TREND,
    Qt.Key.Key_V: TOOL_VLINE,
    Qt.Key.Key_M: TOOL_MEASURE,
}


def _same_drawings_content(first: DrawingSet, second: DrawingSet) -> bool:
    """Сравнение содержимого наборов без учёта выделения."""
    return (
        first.hlines == second.hlines
        and first.trendlines == second.trendlines
        and first.vlines == second.vlines
    )


def _normalize_weights(weights: dict[str, float] | None) -> dict[str, float]:
    values: dict[str, float] = {}
    for key in PANEL_ORDER:
        raw = weights.get(key) if isinstance(weights, dict) else None
        if raw is None:
            raw = PANEL_WEIGHTS.get(key, 0.1)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float(PANEL_WEIGHTS.get(key, 0.1))
        if not math.isfinite(value) or value <= 0.0:
            value = float(PANEL_WEIGHTS.get(key, 0.1))
        values[key] = value
    total = sum(values.values()) or 1.0
    return {key: values[key] / total for key in PANEL_ORDER}


class CvdOiFlowChart(QWidget):
    """5 синхронизированных панелей с одним TimeViewport и crosshair."""

    panel_weights_changed = Signal(object)
    tool_mode_changed = Signal(str)
    drawings_changed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        drawing_storage: DrawingsRepository | None = None,
    ) -> None:
        super().__init__(parent)
        self._bundle: DashboardBundle | None = None
        self._data: ChartData | None = None
        self._bundle_key: tuple[str, str] | None = None
        self._bundle_rev = 0
        self._viewport = TimeViewport()
        self._visible_panels: dict[str, bool] = {key: True for key in PANEL_ORDER}
        self._panel_scales: dict[str, PanelScale] = {
            key: PanelScale() for key in PANEL_ORDER
        }
        self._panel_weights: dict[str, float] = dict(PANEL_WEIGHTS)
        self._price_mode = "candles"
        self._oi_mode = "line"
        self._oi_show_exchanges = False
        self._oi_unit = "coin"
        self._show_bar_delta = True
        self._show_regime = False
        self._show_absorption = False
        self._cvd_anchor_ts_ms: int | None = None
        self._hover_pos: QPointF | None = None
        self._hover_panel: str | None = None
        self._alt_down = False
        self._panning = False
        self._pan_start_x = 0.0
        self._pan_anchor = 0.0
        self._drag = "none"
        self._drag_panel: str | None = None
        self._drag_splitter: int | None = None
        self._drag_keys: tuple[str, str] | None = None
        self._drag_start_pos: QPointF | None = None
        self._drag_start_range: tuple[float, float] | None = None
        self._drag_start_visible = 0.0
        self._drag_start_weights: tuple[float, float] = (0.0, 0.0)
        self._drag_start_heights: tuple[float, float] = (0.0, 0.0)
        self._jump_rect: QRectF | None = None
        self._tooltip_index: int | None = None
        # Stage 4: инструменты рисования и линейка (per-symbol).
        self._drawing_store = DrawingStore()
        self._drawing_storage: DrawingsRepository | None = drawing_storage
        self._drawings: DrawingSet | None = None
        self._drawings_symbol: str = ""
        self._drawings_loaded_symbols: set[str] = set()
        self._undo_stack: list[DrawingSet] = []
        self._redo_stack: list[DrawingSet] = []
        self._drag_snapshot: DrawingSet | None = None
        self._tool_mode = TOOL_CURSOR
        self._pending: PendingDraw | None = None
        self._pending_pos: QPointF | None = None
        self._measure: MeasureSelection | None = None
        self._measure_live = False
        self._measure_dragging = False
        self._drawing_drag: DrawingDrag | None = None
        self._hover_hit: DrawingHit | None = None
        # Stage 5A: СКМ-линейка (drag > порога либо click-to-click).
        self._mmb_start: QPointF | None = None
        self._mmb_panel: str | None = None
        self._mmb_armed_click = False

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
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
        self._base_pixmap_spec: tuple[int, int, float] | None = None
        self._base_pixmap_allocs = 0
        self._base_build_count = 0
        self._overlay_paint_count = 0
        # Stage 6: переиспользуемый NumPy-растр (быстрый базовый слой).
        self._image_buffer = ImageBuffer(
            max_pixels=_MAX_BASE_PIXELS, max_side=_MAX_BASE_SIDE
        )
        self._interactive = False
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.setInterval(_SETTLE_MS)
        self._settle_timer.timeout.connect(self._on_settle_timeout)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(_HOVER_THROTTLE_MS)
        self._hover_timer.timeout.connect(self._on_hover_timer)
        # Кэш геометрии панелей.
        self._panel_rects_cache: list[tuple[str, QRectF]] | None = None
        self._panel_rects_key: tuple | None = None
        # Диапазоны шкал последнего базового слоя (Y-бейдж crosshair).
        self._resolved_ranges: dict[str, tuple[float, float]] = {}
        # Хуки Stage 3/4.
        self._overlay_painters: list = []
        self._header_provider: object | None = None
        self._test_dpr: float | None = None
        # Stage 4: рисунки и линейка рисуются через существующий overlay-хук.
        self.set_overlay_painters([self._paint_drawings])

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
        key_changed = old_key != new_key
        self._cancel_interactive()
        if reset_view or key_changed or self._viewport.visible_count <= 0:
            self._viewport.reset(n)
        else:
            self._viewport.clamp(n)
        if reset_view or key_changed:
            self._panel_scales = {key: PanelScale() for key in PANEL_ORDER}
        self._viewport.hover_index = None
        self._hover_pos = None
        self._hover_panel = None
        self._alt_down = False
        self._tooltip_index = None
        self._drag = "none"
        self._drag_panel = None
        self._drag_splitter = None
        self._drag_keys = None
        self._jump_rect = None
        self._tooltip.hide()
        # Stage 4: переключаем набор рисунков по символу; временные состояния сбрасываем.
        symbol_changed = old_key is None or old_key[0] != new_key[0]
        if symbol_changed:
            # Stage 5B: ручной якорь CVD живёт в пределах символа.
            self._cvd_anchor_ts_ms = None
            # Undo/Redo не смешиваем между тикерами.
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._drag_snapshot = None
        self._drawings_symbol = str(bundle.symbol)
        self._drawings = self._load_drawings_for_symbol(bundle.symbol)
        self._pending = None
        self._pending_pos = None
        self._measure = None
        self._measure_live = False
        self._measure_dragging = False
        self._drawing_drag = None
        self._hover_hit = None
        self._mmb_start = None
        self._mmb_panel = None
        self._mmb_armed_click = False
        if symbol_changed and self._drawings is not None:
            self._drawings.selected_id = None
        self.drawings_changed.emit()
        self.update()

    def set_panel_visibility(self, visible: dict[str, bool]) -> None:
        self._cancel_interactive()
        self._visible_panels = {
            key: bool(visible.get(key, True)) for key in PANEL_ORDER
        }
        if (
            self._pending is not None
            and not self._visible_panels.get(self._pending.panel_key, True)
        ):
            self._cancel_pending()
        if self._hover_panel is not None and not self._visible_panels.get(
            self._hover_panel, True
        ):
            self._hover_panel = None
            self._viewport.hover_index = None
            self._hover_pos = None
        if not any(self._visible_panels.values()):
            self._viewport.hover_index = None
            self._hover_pos = None
            self._hover_panel = None
            self._tooltip_index = None
            self._tooltip.hide()
        self.update()

    def set_display_modes(
        self,
        *,
        price_mode: str,
        oi_mode: str,
        oi_show_exchanges: bool,
        oi_unit: str = "coin",
        show_bar_delta: bool = True,
        show_regime: bool = False,
        show_absorption: bool = False,
    ) -> None:
        self._cancel_interactive()
        new_price = str(price_mode).strip().lower()
        new_oi = str(oi_mode).strip().lower()
        new_exchanges = bool(oi_show_exchanges)
        new_unit = str(oi_unit).strip().lower()
        if new_unit not in ("coin", "usd"):
            new_unit = "coin"
        new_bar_delta = bool(show_bar_delta)
        oi_changed = (
            new_oi != self._oi_mode
            or new_exchanges != self._oi_show_exchanges
            or new_unit != self._oi_unit
        )
        self._price_mode = new_price
        self._oi_mode = new_oi
        self._oi_show_exchanges = new_exchanges
        self._oi_unit = new_unit
        self._show_bar_delta = new_bar_delta
        self._show_regime = bool(show_regime)
        self._show_absorption = bool(show_absorption)
        if oi_changed:
            # Единицы OI меняются (absolute / % / delta / USD) — сброс ручной шкалы.
            self._panel_scales["oi"] = PanelScale()
        # Рисунок мог стать невидимым по scope (режим панели) — снимаем выделение.
        ds = self._drawings
        if ds is not None and ds.selected_id is not None:
            selected = ds.find(ds.selected_id)
            if selected is not None and not is_drawing_visible(
                selected, **self._visibility_kwargs()
            ):
                ds.selected_id = None
        self.update()

    def reset_view(self, *, reset_scales: bool = True) -> None:
        self._cancel_interactive()
        n = self._data.n if self._data is not None else 0
        self._viewport.reset(n)
        if reset_scales:
            self._panel_scales = {key: PanelScale() for key in PANEL_ORDER}
        self._cvd_anchor_ts_ms = None
        self._viewport.hover_index = None
        self._hover_pos = None
        self._hover_panel = None
        self._tooltip_index = None
        self._tooltip.hide()
        self.update()

    def jump_to_latest(self) -> None:
        self._cancel_interactive()
        n = self._data.n if self._data is not None else 0
        self._viewport.jump_to_latest(n)
        self._jump_rect = None
        self.update()

    def set_panel_weights(self, weights: dict[str, float] | None) -> None:
        clean = _normalize_weights(weights)
        if clean == self._panel_weights:
            return
        self._panel_weights = clean
        self._panel_rects_key = None
        self.update()

    @property
    def panel_weights(self) -> dict[str, float]:
        return dict(self._panel_weights)

    @property
    def viewport(self) -> TimeViewport:
        return self._viewport

    @property
    def cvd_anchor_ts_ms(self) -> int | None:
        return self._cvd_anchor_ts_ms

    def set_cvd_anchor_ts(self, ts_ms: int | None) -> None:
        """Stage 5B: ручной якорь CVD на баре с ``open_time_ms == ts_ms``."""
        value = None if ts_ms is None else int(ts_ms)
        if value == self._cvd_anchor_ts_ms:
            return
        self._cancel_interactive()
        self._cvd_anchor_ts_ms = value
        self.update()

    def clear_cvd_anchor(self) -> None:
        """Снять ручной якорь CVD (вернуть авто-якорь режима)."""
        if self._cvd_anchor_ts_ms is None:
            return
        self._cancel_interactive()
        self._cvd_anchor_ts_ms = None
        self.update()

    # ==================== ХУКИ STAGE 3/4 ====================

    def invalidate_render_cache(self) -> None:
        """Сбросить кэш базового слоя (переиспользуемые буферы сохраняются)."""
        self._base_key = None
        self._cancel_interactive()
        self.update()

    def set_overlay_painters(self, painters: list | None) -> None:
        """Хук Stage 4: колбэки ``fn(QPainter, RenderContext)`` над базой, под crosshair."""
        self._overlay_painters = list(painters or [])
        self.update()

    def set_header_provider(self, provider) -> None:
        """Хук Stage 3: ``provider(RenderContext, panel_key) -> PanelHeader | None``.

        Заголовки рисуются в overlay, инвалидация базы не требуется.
        """
        self._header_provider = provider
        self.update()

    # ==================== STAGE 4: РИСУНКИ И ЛИНЕЙКА ====================

    @property
    def tool_mode(self) -> str:
        return self._tool_mode

    @property
    def drawing_count(self) -> int:
        return self._drawings.count() if self._drawings is not None else 0

    @property
    def has_measure(self) -> bool:
        return self._measure is not None

    def set_tool_mode(self, mode: str) -> None:
        clean = mode if mode in TOOLS else TOOL_CURSOR
        if clean == self._tool_mode:
            return
        self._cancel_pending()
        self._drawing_drag = None
        self._mmb_start = None
        self._mmb_panel = None
        self._mmb_armed_click = False
        if clean in (TOOL_HLINE, TOOL_TREND, TOOL_VLINE):
            self._measure = None
            self._measure_live = False
            self._measure_dragging = False
            self.drawings_changed.emit()
        self._tool_mode = clean
        self._hover_hit = None
        self._apply_tool_cursor()
        self.tool_mode_changed.emit(clean)
        self.update()

    def clear_drawings(self) -> None:
        """Очистить все рисунки текущего символа, незавершённое рисование и линейку."""
        if self._drawings is not None:
            self._push_undo_snapshot()
            self._drawings.clear()
        self._pending = None
        self._pending_pos = None
        self._measure = None
        self._measure_live = False
        self._measure_dragging = False
        self._drawing_drag = None
        self._drag_snapshot = None
        self._hover_hit = None
        self._mmb_start = None
        self._mmb_panel = None
        self._mmb_armed_click = False
        # «Очистить» удаляет сохранённые фигуры только текущего тикера.
        self._persist_drawings()
        self.drawings_changed.emit()
        self.update()

    def _visibility_kwargs(self) -> dict:
        bundle = self._bundle
        params = getattr(bundle, "params", None)
        return {
            "timeframe": str(getattr(bundle, "timeframe", "") or "")
            if bundle is not None
            else "",
            "oi_mode": self._oi_mode,
            "oi_show_exchanges": self._oi_show_exchanges,
            "cvd_mode": str(getattr(params, "cvd_mode", "window") or "window"),
        }

    def _load_drawings_for_symbol(self, symbol: str) -> DrawingSet:
        """Возвращает набор символа, один раз подгружая его из персистентного хранилища."""
        key = str(symbol).strip().upper()
        drawing_set = self._drawing_store.for_symbol(str(symbol))
        storage = self._drawing_storage
        if storage is None or not key or key in self._drawings_loaded_symbols:
            return drawing_set
        self._drawings_loaded_symbols.add(key)
        try:
            loaded = storage.load_symbol(key)
        except Exception:
            log.warning(
                "Не удалось загрузить сохранённые рисунки для %s", key, exc_info=True
            )
            loaded = None
        if loaded is not None:
            drawing_set.clear()
            drawing_set.hlines.extend(loaded.hlines)
            drawing_set.trendlines.extend(loaded.trendlines)
            drawing_set.vlines.extend(loaded.vlines)
        return drawing_set

    def _persist_drawings(self) -> None:
        """Синхронизирует текущий набор символа с хранилищем (ошибки не роняют UI)."""
        storage = self._drawing_storage
        drawing_set = self._drawings
        symbol = self._drawings_symbol
        if storage is None or drawing_set is None or not symbol:
            return
        try:
            if drawing_set.count() == 0:
                storage.delete_symbol(symbol)
            else:
                storage.save_symbol(symbol, drawing_set)
        except Exception:
            log.warning(
                "Не удалось сохранить рисунки для %s", symbol, exc_info=True
            )

    def _snapshot_current(self) -> DrawingSet | None:
        if self._drawings is None:
            return None
        return copy.deepcopy(self._drawings)

    def _push_undo_snapshot(self, snapshot: DrawingSet | None = None) -> None:
        snap = snapshot if snapshot is not None else self._snapshot_current()
        if snap is None:
            return
        snap.selected_id = None
        self._undo_stack.append(snap)
        if len(self._undo_stack) > _MAX_UNDO:
            del self._undo_stack[0]
        self._redo_stack.clear()

    def _restore_snapshot(self, snapshot: DrawingSet) -> None:
        drawing_set = self._ensure_drawings()
        drawing_set.clear()
        drawing_set.hlines.extend(copy.deepcopy(snapshot.hlines))
        drawing_set.trendlines.extend(copy.deepcopy(snapshot.trendlines))
        drawing_set.vlines.extend(copy.deepcopy(snapshot.vlines))

    def _reset_transient_drawing_state(self) -> None:
        self._pending = None
        self._pending_pos = None
        self._measure = None
        self._measure_live = False
        self._measure_dragging = False
        self._drawing_drag = None
        self._drag_snapshot = None
        self._hover_hit = None
        self._mmb_start = None
        self._mmb_panel = None
        self._mmb_armed_click = False

    @property
    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    def undo_drawings(self) -> bool:
        """Отменить последнее изменение рисунков текущего символа."""
        if not self._undo_stack:
            return False
        current = self._snapshot_current()
        target = self._undo_stack.pop()
        if current is not None:
            current.selected_id = None
            self._redo_stack.append(current)
        self._reset_transient_drawing_state()
        self._restore_snapshot(target)
        self._persist_drawings()
        self.drawings_changed.emit()
        self.update()
        return True

    def redo_drawings(self) -> bool:
        """Повторить отменённое изменение рисунков текущего символа."""
        if not self._redo_stack:
            return False
        current = self._snapshot_current()
        target = self._redo_stack.pop()
        if current is not None:
            current.selected_id = None
            self._undo_stack.append(current)
        self._reset_transient_drawing_state()
        self._restore_snapshot(target)
        self._persist_drawings()
        self.drawings_changed.emit()
        self.update()
        return True

    def _ensure_drawings(self) -> DrawingSet:
        if self._drawings is None:
            symbol = self._bundle.symbol if self._bundle is not None else ""
            self._drawings_symbol = str(symbol)
            self._drawings = self._load_drawings_for_symbol(symbol)
        return self._drawings

    def _cancel_pending(self) -> None:
        self._pending = None
        self._pending_pos = None

    def _apply_tool_cursor(self) -> None:
        if self._panning or self._drag != "none":
            return
        if self._drawing_drag is not None or self._measure_dragging:
            return
        shape = (
            Qt.CursorShape.CrossCursor
            if self._tool_mode != TOOL_CURSOR
            else Qt.CursorShape.ArrowCursor
        )
        if self.cursor().shape() != shape:
            self.setCursor(shape)

    def _paint_drawings(self, painter: QPainter, ctx: RenderContext) -> None:
        ds = self._drawings
        visibility = self._visibility_kwargs()
        scene = build_scene(
            ctx,
            ds,
            timeframe=visibility["timeframe"],
            oi_mode=visibility["oi_mode"],
            oi_show_exchanges=visibility["oi_show_exchanges"],
            cvd_mode=visibility["cvd_mode"],
            selected_id=ds.selected_id if ds is not None else None,
            hover_hit=self._hover_hit,
            pending=self._pending,
            pending_pos=self._pending_pos,
            measure=self._measure,
            measure_live=self._measure_live or self._measure_dragging,
            tool_mode=self._tool_mode,
        )
        paint_drawings(painter, ctx, scene)

    # ==================== ГЕОМЕТРИЯ ====================

    def _visible_panel_keys(self) -> list[str]:
        return [key for key in PANEL_ORDER if self._visible_panels.get(key, True)]

    def _panel_rects(self) -> list[tuple[str, QRectF]]:
        keys = self._visible_panel_keys()
        weights_key = tuple(
            round(self._panel_weights.get(key, 0.0), 4) for key in keys
        )
        cache_key = (self.width(), self.height(), tuple(keys), weights_key)
        if (
            self._panel_rects_cache is not None
            and self._panel_rects_key == cache_key
        ):
            return self._panel_rects_cache
        rects = compute_panel_rects(
            self.width(), self.height(), keys, weights=self._panel_weights
        )
        self._panel_rects_key = cache_key
        self._panel_rects_cache = rects
        return rects

    def _panel_rect_for(self, key: str | None) -> QRectF | None:
        if key is None:
            return None
        for panel_key, rect in self._panel_rects():
            if panel_key == key:
                return rect
        return None

    def _hit(self, pos: QPointF) -> HitResult:
        return hit_test(
            float(pos.x()),
            float(pos.y()),
            self._panel_rects(),
            float(self.width()),
            float(self.height()),
            jump_rect=self._jump_rect,
        )

    def _time_map(
        self, panels: list[tuple[str, QRectF]]
    ) -> tuple[float, float, float]:
        """(start, slot, left) текущего viewport для перевода время <-> X."""
        data = self._data
        n = data.n if data is not None else 0
        if not panels:
            return 0.0, 0.0, 0.0
        left = float(panels[0][1].left())
        width = float(panels[0][1].width())
        if n <= 0 or width <= 0.0:
            return 0.0, 0.0, left
        start, _end = self._viewport.view_start_end(n)
        slot = self._viewport.slot_width(width, n)
        return start, slot, left

    def _panel_geoms(self) -> dict[str, PanelGeometry]:
        """Плоские геометрии панелей по последнему базовому слою."""
        geoms: dict[str, PanelGeometry] = {}
        for key, rect in self._panel_rects():
            bounds = self._resolved_ranges.get(key)
            if bounds is None:
                continue
            low = float(bounds[0])
            high = float(bounds[1])
            if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
                continue
            geoms[key] = PanelGeometry(
                left=float(rect.left()),
                top=float(rect.top()),
                right=float(rect.right()),
                bottom=float(rect.bottom()),
                low=low,
                high=high,
            )
        return geoms

    def _pointer_to_data(
        self, pos: QPointF, panel_key: str, *, magnet: bool = False
    ) -> tuple[int, float] | None:
        """Пиксельная позиция -> (timestamp_ms, value) в координатах панели."""
        data = self._data
        panels = self._panel_rects()
        if data is None or data.n <= 0 or not panels:
            return None
        geom = self._panel_geoms().get(panel_key)
        if geom is None:
            return None
        start, slot, left = self._time_map(panels)
        if slot <= 0.0:
            return None
        t_ms = x_to_ts_ms(
            float(pos.x()), data.times_ms, data.step_ms, start, slot, left
        )
        value = geom_y_to_value(geom, float(pos.y()))
        if magnet and panel_key == "price":
            idx = ts_to_bar_index(data.times_ms, data.step_ms, t_ms)
            value = snap_to_ohlc(data, idx, value, geom)
        return int(t_ms), float(value)

    def _visible_drawings(self):
        ds = self._drawings
        if ds is None:
            return [], [], []
        visibility = self._visibility_kwargs()
        hlines = [
            hl for hl in ds.hlines if is_drawing_visible(hl, **visibility)
        ]
        trendlines = [
            tl for tl in ds.trendlines if is_drawing_visible(tl, **visibility)
        ]
        return hlines, trendlines, list(ds.vlines)

    def _hit_drawing(self, pos: QPointF) -> DrawingHit | None:
        data = self._data
        panels = self._panel_rects()
        if data is None or data.n <= 0 or not panels:
            return None
        geoms = self._panel_geoms()
        if not geoms:
            return None
        hlines, trendlines, vlines = self._visible_drawings()
        if not (hlines or trendlines or vlines):
            return None
        start, slot, left = self._time_map(panels)
        if slot <= 0.0:
            return None
        times = data.times_ms
        step = int(data.step_ms)

        def ts_x(ts_ms: int) -> float:
            return ts_to_x(ts_ms, times, step, start, slot, left)

        ds = self._drawings
        return hit_test_drawings(
            float(pos.x()),
            float(pos.y()),
            geoms=geoms,
            hlines=hlines,
            trendlines=trendlines,
            vlines=vlines,
            ts_to_x=ts_x,
            selected_id=ds.selected_id if ds is not None else None,
            pile_top=float(panels[0][1].top()),
            pile_bottom=float(panels[-1][1].bottom()),
        )

    def _refresh_jump_rect(self, panels: list[tuple[str, QRectF]]) -> None:
        show = (
            self._viewport.anchor_from_end > 3.0
            and self._drag == "none"
            and not self._panning
        )
        price_rect = None
        for key, rect in panels:
            if key == "price":
                price_rect = rect
                break
        if not show or price_rect is None:
            self._jump_rect = None
            return
        x, y, width, height = compute_jump_rect(price_rect)
        self._jump_rect = QRectF(x, y, width, height)

    def _apply_cursor(self, cursor_name: str) -> None:
        if self._panning:
            shape = Qt.CursorShape.ClosedHandCursor
        elif self._drag != "none":
            return
        else:
            shape = _CURSOR_SHAPES.get(cursor_name, Qt.CursorShape.ArrowCursor)
        if self.cursor().shape() != shape:
            self.setCursor(shape)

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
        width = panels[0][1].width()
        start, slot, left = self._time_map(panels)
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
            oi_unit=self._oi_unit,
            show_bar_delta=self._show_bar_delta,
            show_regime=self._show_regime,
            show_absorption=self._show_absorption,
            cvd_anchor_ts_ms=self._cvd_anchor_ts_ms,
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
        weight_key = tuple(
            round(self._panel_weights.get(key, 0.0), 4) for key in PANEL_ORDER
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
            weight_key,
            self._price_mode,
            self._oi_mode,
            self._oi_show_exchanges,
            self._oi_unit,
            self._show_bar_delta,
            self._show_regime,
            self._show_absorption,
            self._cvd_anchor_ts_ms,
            ctx.widget_width,
            ctx.widget_height,
            dpr_key,
            scale_state,
            self._theme_token,
        )

    def _settled_base_pixmap(self, ctx: RenderContext) -> QPixmap | None:
        """Переиспользуемый ``QPixmap`` базового слоя (переаллокация только по размеру/DPR)."""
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
        spec = (px_w, px_h, round(dpr, 4))
        pixmap = self._base_pixmap
        if pixmap is None or self._base_pixmap_spec != spec:
            pixmap = QPixmap(px_w, px_h)
            pixmap.setDevicePixelRatio(dpr)
            self._base_pixmap = pixmap
            self._base_pixmap_spec = spec
            self._base_pixmap_allocs += 1
        return pixmap

    def _render_base_pixmap(self, ctx: RenderContext) -> QPixmap | None:
        pixmap = self._settled_base_pixmap(ctx)
        if pixmap is None:
            return None
        w, h = float(ctx.widget_width), float(ctx.widget_height)
        dpr = self._effective_dpr()
        target = QRectF(0.0, 0.0, w, h)
        jobs = None
        if raster_enabled(ctx):
            jobs = render_base_raster(ctx, self._image_buffer, dpr)
        if jobs is not None:
            painter = QPainter(pixmap)
            try:
                painter.setClipRect(target)
                painter.drawImage(target, self._image_buffer.qimage())
                draw_furniture(painter, ctx, jobs)
            finally:
                painter.end()
            return pixmap
        pixmap.fill(self._styles.surface_color)
        painter = QPainter(pixmap)
        try:
            painter.setClipRect(target)
            paint_base(painter, ctx)
        finally:
            painter.end()
        return pixmap

    def _paint_fast_direct(
        self, painter: QPainter, ctx: RenderContext, hover_index: int | None
    ) -> bool:
        """Интерактивный кадр: растр + blit + обвязка + overlay без кэш-базы."""
        if not raster_enabled(ctx):
            return False
        dpr = self._effective_dpr()
        jobs = render_base_raster(ctx, self._image_buffer, dpr)
        if jobs is None:
            return False
        target = QRectF(
            0.0, 0.0, float(ctx.widget_width), float(ctx.widget_height)
        )
        painter.drawImage(target, self._image_buffer.qimage())
        draw_furniture(painter, ctx, jobs)
        paint_overlay(
            painter,
            ctx,
            hover_index,
            self._overlay_painters,
            hover_pos=self._hover_pos,
            hover_panel=self._hover_panel,
        )
        self._overlay_paint_count += 1
        return True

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
        self._refresh_jump_rect(panels)
        ctx = self._build_context(panels, first, last, data)
        hover_index = self._viewport.hover_index
        if hover_index is not None and 0 <= hover_index < data.n:
            ctx.readout_index = hover_index
        else:
            ctx.readout_index = data.n - 1
        ctx.hover_panel = self._hover_panel
        ctx.hover_pos = self._hover_pos
        ctx.jump_rect = self._jump_rect
        # Интерактивный кадр (pan/zoom/осевой драг): рисуем напрямую из NumPy-растра
        # без промежуточной копии QImage -> _base_pixmap. После 120 мс покоя
        # _settle_timer возвращает обычный режим с кэш-базой.
        if self._interactive and self._paint_fast_direct(painter, ctx, hover_index):
            return
        key = self._base_cache_key(ctx)
        if key != self._base_key:
            self._base_pixmap = self._render_base_pixmap(ctx)
            self._base_key = key
            self._base_build_count += 1
        # Z-order: 1) кэшированная база, 2) инлайн-заголовки + Stage 4 оверлеи +
        # crosshair + jump-кнопка, 3) дочерний QFrame-тултип (рисует Qt поверх).
        if self._base_pixmap is not None:
            painter.drawPixmap(QPointF(0.0, 0.0), self._base_pixmap)
        else:
            paint_base(painter, ctx)
        paint_overlay(
            painter,
            ctx,
            hover_index,
            self._overlay_painters,
            hover_pos=self._hover_pos,
            hover_panel=self._hover_panel,
        )
        self._overlay_paint_count += 1

    # ==================== РИТМ КАДРОВ (STAGE 6) ====================

    def _set_interactive(self) -> None:
        """Включить интерактивный режим и перезапустить таймер покоя."""
        self._interactive = True
        self._settle_timer.start()

    def _cancel_interactive(self) -> None:
        self._interactive = False
        if self._settle_timer.isActive():
            self._settle_timer.stop()

    def _on_settle_timeout(self) -> None:
        if not self._interactive:
            return
        self._interactive = False
        self.update()

    def _schedule_hover_update(self) -> None:
        """Троттлинг только планирования repaint'а (математика hover синхронна)."""
        if self._interactive or not self.isVisible():
            self.update()
            return
        if self._hover_timer.isActive():
            return
        self._hover_timer.start()

    def _on_hover_timer(self) -> None:
        self.update()

    # ==================== СОБЫТИЯ ТЕМЫ / DPR ====================

    def event(self, event: QEvent) -> bool:
        dpr_change = getattr(QEvent.Type, "DevicePixelRatioChange", None)
        if dpr_change is not None and event.type() == dpr_change:
            self._base_key = None
            self._base_pixmap_spec = None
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
            self.update()
        super().changeEvent(event)

    # ==================== ТУЛТИП (Alt-only) ====================

    def _update_tooltip(self) -> None:
        data = self._data
        bundle = self._bundle
        index = self._viewport.hover_index
        if (
            self._tool_mode != TOOL_CURSOR
            or self._drawing_drag is not None
            or self._measure_dragging
            or self._mmb_start is not None
        ):
            self._tooltip.hide()
            self._tooltip_index = None
            return
        if (
            not self._alt_down
            or data is None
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

    def _hide_tooltip(self) -> None:
        self._tooltip_index = None
        if not self._tooltip.isHidden():
            self._tooltip.hide()

    # ==================== STAGE 4: ДЕЙСТВИЯ ИНСТРУМЕНТОВ ====================

    def _mod_magnet(self, modifiers) -> bool:
        return bool(modifiers & Qt.KeyboardModifier.ControlModifier)

    def _place_hline(self, pos: QPointF, panel_key: str, modifiers) -> None:
        point = self._pointer_to_data(
            pos, panel_key, magnet=self._mod_magnet(modifiers)
        )
        if point is None:
            return
        _t_ms, value = point
        visibility = self._visibility_kwargs()
        line = HLine(
            id=new_drawing_id(),
            panel_key=panel_key,
            value=float(value),
            color=DEFAULT_DRAW_COLOR,
            scope=scope_for_panel(
                panel_key,
                timeframe=visibility["timeframe"],
                oi_mode=visibility["oi_mode"],
                oi_show_exchanges=visibility["oi_show_exchanges"],
                cvd_mode=visibility["cvd_mode"],
            ),
        )
        self._push_undo_snapshot()
        self._ensure_drawings().hlines.append(line)
        self._persist_drawings()
        self.set_tool_mode(TOOL_CURSOR)
        self.drawings_changed.emit()
        self.update()

    def _place_vline(self, pos: QPointF, modifiers) -> None:
        data = self._data
        panels = self._panel_rects()
        if data is None or data.n <= 0 or not panels:
            return
        start, slot, left = self._time_map(panels)
        if slot <= 0.0:
            return
        raw_ts = x_to_ts_ms(
            float(pos.x()), data.times_ms, data.step_ms, start, slot, left
        )
        t_ms = snap_ts_ms(data.times_ms, data.step_ms, raw_ts)
        line = VLine(id=new_drawing_id(), t_ms=int(t_ms), color=DEFAULT_DRAW_COLOR)
        self._push_undo_snapshot()
        self._ensure_drawings().vlines.append(line)
        self._persist_drawings()
        self.set_tool_mode(TOOL_CURSOR)
        self.drawings_changed.emit()
        self.update()

    def _handle_trend_click(self, pos: QPointF, panel_key: str, modifiers) -> None:
        point = self._pointer_to_data(
            pos, panel_key, magnet=self._mod_magnet(modifiers)
        )
        if point is None:
            return
        t_ms, value = point
        if (
            self._pending is not None
            and self._pending.tool == TOOL_TREND
            and self._pending.panel_key == panel_key
        ):
            visibility = self._visibility_kwargs()
            line = TrendLine(
                id=new_drawing_id(),
                panel_key=panel_key,
                t1_ms=int(self._pending.t1_ms),
                v1=float(self._pending.v1),
                t2_ms=int(t_ms),
                v2=float(value),
                color=DEFAULT_DRAW_COLOR,
                scope=scope_for_panel(
                    panel_key,
                    timeframe=visibility["timeframe"],
                    oi_mode=visibility["oi_mode"],
                    oi_show_exchanges=visibility["oi_show_exchanges"],
                    cvd_mode=visibility["cvd_mode"],
                ),
            )
            self._push_undo_snapshot()
            self._ensure_drawings().trendlines.append(line)
            self._persist_drawings()
            self._cancel_pending()
            self.set_tool_mode(TOOL_CURSOR)
            self.drawings_changed.emit()
            self.update()
            return
        self._pending = PendingDraw(
            tool=TOOL_TREND,
            panel_key=panel_key,
            t1_ms=int(t_ms),
            v1=float(value),
        )
        self._pending_pos = QPointF(pos)
        self.update()

    def _start_measure(self, pos: QPointF, panel_key: str, modifiers) -> bool:
        point = self._pointer_to_data(
            pos, panel_key, magnet=self._mod_magnet(modifiers)
        )
        if point is None:
            return False
        t_ms, value = point
        is_price = panel_key == "price"
        self._measure = MeasureSelection(
            panel_key=panel_key,
            t1_ms=int(t_ms),
            t2_ms=int(t_ms),
            v1=float(value) if is_price else None,
            v2=float(value) if is_price else None,
        )
        self._measure_live = True
        self.drawings_changed.emit()
        self.update()
        return True

    def _update_measure_end(self, pos: QPointF, modifiers) -> None:
        measure = self._measure
        if measure is None:
            return
        point = self._pointer_to_data(
            pos,
            measure.panel_key,
            magnet=self._mod_magnet(modifiers) and measure.panel_key == "price",
        )
        if point is None:
            return
        t_ms, value = point
        measure.t2_ms = int(t_ms)
        if measure.panel_key == "price":
            measure.v2 = float(value)

    def _handle_measure_click(self, pos: QPointF, panel_key: str, modifiers) -> None:
        if self._measure is None or not self._measure_live:
            self._start_measure(pos, panel_key, modifiers)
            return
        self._update_measure_end(pos, modifiers)
        self._measure_live = False
        self.drawings_changed.emit()
        self.update()

    # ==================== STAGE 5A: СКМ-ЛИНЕЙКА ====================

    def _freeze_measure(self) -> None:
        """Зафиксировать линейку и сбросить СКМ-состояние."""
        self._measure_live = False
        self._measure_dragging = False
        self._mmb_start = None
        self._mmb_panel = None
        self._mmb_armed_click = False
        self.drawings_changed.emit()
        self._apply_tool_cursor()
        self.update()

    def _handle_mmb_press(self, pos: QPointF) -> None:
        data = self._data
        if data is None or data.n <= 0:
            return
        hit = self._hit(pos)
        if hit.kind != KIND_PLOT or hit.panel_key is None:
            return
        if self._mmb_armed_click and self._measure is not None:
            # Второе нажатие СКМ при click-to-click линейке — фиксация.
            self._update_measure_end(pos, Qt.KeyboardModifier.NoModifier)
            self._freeze_measure()
            return
        self._measure = None
        self._measure_live = False
        self._measure_dragging = False
        self._mmb_armed_click = False
        self._mmb_start = QPointF(pos)
        self._mmb_panel = hit.panel_key
        self._hover_hit = None
        self._panning = False
        self._drag = "none"
        self.drawings_changed.emit()
        self.update()

    def _handle_mmb_release(self, pos: QPointF, modifiers) -> None:
        if self._measure_dragging:
            self._update_measure_end(pos, modifiers)
            self._freeze_measure()
            return
        if self._mmb_start is None or self._mmb_panel is None:
            return
        start = QPointF(self._mmb_start)
        panel = self._mmb_panel
        self._mmb_start = None
        self._mmb_panel = None
        if not self._start_measure(start, panel, modifiers):
            return
        # Короткий клик СКМ -> click-to-click: фиксирует следующий ЛКМ/СКМ.
        self._measure_dragging = False
        self._measure_live = True
        self._mmb_armed_click = True
        self._update_measure_end(pos, modifiers)
        self._hover_pos = QPointF(pos)
        self.drawings_changed.emit()
        self.update()

    def _begin_drawing_drag(
        self, dhit: DrawingHit, pos: QPointF, panel_key: str
    ) -> bool:
        ds = self._ensure_drawings()
        drawing = ds.find(dhit.drawing_id)
        if drawing is None:
            return False
        ds.selected_id = dhit.drawing_id
        if isinstance(drawing, HLine):
            origin: tuple = (float(drawing.value),)
            drag_panel = drawing.panel_key
        elif isinstance(drawing, VLine):
            origin = (int(drawing.t_ms),)
            drag_panel = panel_key
        else:
            origin = (
                int(drawing.t1_ms),
                float(drawing.v1),
                int(drawing.t2_ms),
                float(drawing.v2),
            )
            drag_panel = drawing.panel_key
        self._drawing_drag = DrawingDrag(
            drawing_id=dhit.drawing_id,
            kind=dhit.kind,
            handle=dhit.handle,
            start_x=float(pos.x()),
            start_y=float(pos.y()),
            panel_key=drag_panel,
            origin=origin,
        )
        self._hover_hit = dhit
        self._panning = False
        self._drag = "none"
        # Снимок «до перетаскивания»: попадёт в undo-стек только если рисунок сдвинулся.
        self._drag_snapshot = self._snapshot_current()
        self.update()
        return True

    def _handle_drawing_drag_move(self, pos: QPointF, modifiers) -> bool:
        """Драг рисунка: координаты ВСЕГДА считаются от drag.origin + (dt, dv)."""
        drag = self._drawing_drag
        if drag is None:
            return False
        data = self._data
        ds = self._drawings
        if data is None or data.n <= 0 or ds is None:
            return True
        drawing = ds.find(drag.drawing_id)
        if drawing is None:
            self._drawing_drag = None
            return True
        panels = self._panel_rects()
        geom = self._panel_geoms().get(drag.panel_key)
        if geom is None or not panels:
            return True
        start, slot, left = self._time_map(panels)
        if slot <= 0.0:
            return True
        times = data.times_ms
        step = int(data.step_ms)
        if isinstance(drawing, HLine):
            dv = geom_y_to_value(geom, float(pos.y())) - geom_y_to_value(
                geom, drag.start_y
            )
            drawing.value = dragged_hline_value(float(drag.origin[0]), dv)
        elif isinstance(drawing, VLine):
            t_now = x_to_ts_ms(float(pos.x()), times, step, start, slot, left)
            t_start = x_to_ts_ms(drag.start_x, times, step, start, slot, left)
            drawing.t_ms = dragged_vline_ts(
                int(drag.origin[0]), float(t_now - t_start), times, step
            )
        else:
            if drag.kind == "handle" and drag.handle in (1, 2):
                point = self._pointer_to_data(
                    pos,
                    drawing.panel_key,
                    magnet=self._mod_magnet(modifiers)
                    and drawing.panel_key == "price",
                )
                if point is None:
                    return True
                t_ms, value = point
                if drag.handle == 1:
                    drawing.t1_ms = int(t_ms)
                    drawing.v1 = float(value)
                else:
                    drawing.t2_ms = int(t_ms)
                    drawing.v2 = float(value)
            else:
                t_now = x_to_ts_ms(float(pos.x()), times, step, start, slot, left)
                t_start = x_to_ts_ms(drag.start_x, times, step, start, slot, left)
                dv = geom_y_to_value(geom, float(pos.y())) - geom_y_to_value(
                    geom, drag.start_y
                )
                t1, v1, t2, v2 = dragged_trend_body(
                    drag.origin, float(t_now - t_start), dv
                )
                drawing.t1_ms = int(t1)
                drawing.v1 = float(v1)
                drawing.t2_ms = int(t2)
                drawing.v2 = float(v2)
        self.update()
        return True

    # ==================== ИНТЕРАКТИВНОСТЬ ====================

    def _clear_hover(self, *, request_update: bool = True) -> None:
        had = (
            self._viewport.hover_index is not None
            or self._hover_panel is not None
            or self._hover_pos is not None
        )
        self._viewport.hover_index = None
        self._hover_pos = None
        self._hover_panel = None
        self._hide_tooltip()
        if request_update and had:
            self.update()

    def _update_hover_from_pos(
        self, pos: QPointF, *, request_update: bool = True
    ) -> None:
        data = self._data
        panels = self._panel_rects()
        if not panels or data is None or data.n <= 0:
            self._clear_hover(request_update=request_update)
            return
        hit = self._hit(pos)
        if hit.kind != KIND_PLOT:
            self._clear_hover(request_update=request_update)
            return
        left, width = self._x_bounds(panels)
        new_index = self._viewport.index_at_x(pos.x(), left, width, data.n)
        old_index = self._viewport.hover_index
        old_panel = self._hover_panel
        old_pos = self._hover_pos
        self._viewport.hover_index = new_index
        self._hover_panel = hit.panel_key
        self._hover_pos = pos
        moved = old_pos is None or (
            abs(old_pos.x() - pos.x()) > 0.01 or abs(old_pos.y() - pos.y()) > 0.01
        )
        if new_index == old_index and hit.panel_key == old_panel:
            if new_index is None:
                self._hide_tooltip()
            elif self._alt_down:
                self._position_tooltip()
            # Индекс не изменился, но Y-crosshair движется — overlay-only update,
            # без пересборки HTML/adjustSize/базового QPixmap.
            if request_update and moved:
                self._schedule_hover_update()
            return
        if new_index is not None and self._alt_down:
            self._update_tooltip()
        else:
            self._hide_tooltip()
        if request_update:
            self._schedule_hover_update()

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
        self._set_interactive()
        self.update()
        event.accept()

    def _begin_y_drag(self, key: str, pos: QPointF) -> None:
        bounds = self._resolved_ranges.get(key)
        rect = self._panel_rect_for(key)
        if bounds is None or rect is None:
            return
        self._drag = KIND_Y_AXIS
        self._drag_panel = key
        self._drag_start_pos = QPointF(pos)
        self._drag_start_range = bounds
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self._clear_hover(request_update=False)
        self._set_interactive()

    def _begin_x_drag(self, pos: QPointF) -> None:
        self._drag = KIND_X_AXIS
        self._drag_start_pos = QPointF(pos)
        self._drag_start_visible = float(self._viewport.visible_count)
        self._drag_panel = None
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self._clear_hover(request_update=False)
        self._set_interactive()

    def _begin_splitter_drag(self, index: int, pos: QPointF) -> None:
        panels = self._panel_rects()
        if index < 0 or index + 1 >= len(panels):
            return
        key_a, rect_a = panels[index]
        key_b, rect_b = panels[index + 1]
        self._drag = KIND_SPLITTER
        self._drag_splitter = index
        self._drag_panel = None
        self._drag_keys = (key_a, key_b)
        self._drag_start_pos = QPointF(pos)
        self._drag_start_weights = (
            float(self._panel_weights.get(key_a, PANEL_WEIGHTS.get(key_a, 0.15))),
            float(self._panel_weights.get(key_b, PANEL_WEIGHTS.get(key_b, 0.15))),
        )
        self._drag_start_heights = (float(rect_a.height()), float(rect_b.height()))
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self._clear_hover(request_update=False)
        self._set_interactive()

    def contextMenuEvent(self, event) -> None:
        """Stage 5B: контекстное меню якорения CVD на панелях Spot/Futures CVD."""
        data = self._data
        panels = self._panel_rects()
        if data is None or data.n <= 0 or not panels:
            event.ignore()
            return
        pos = QPointF(event.pos())
        panel_key = None
        for key, rect in panels:
            if rect.contains(pos):
                panel_key = key
                break
        if panel_key not in ("spot_cvd", "fut_cvd"):
            event.ignore()
            return
        params = getattr(self._bundle, "params", None)
        mode = str(getattr(params, "cvd_mode", "window") or "window").lower()
        menu = QMenu(self)
        if mode in ("window", "visible"):
            _start, slot, left = self._time_map(panels)
            if slot > 0.0:
                width = float(panels[0][1].width())
                idx = self._viewport.index_at_x(
                    float(pos.x()), left, width, data.n
                )
                if idx is not None and 0 <= idx < data.n:
                    action = menu.addAction(
                        "Закрепить CVD = 0 на этом баре"
                    )
                    ts = int(data.times_ms[idx])
                    action.triggered.connect(
                        lambda _checked=False, value=ts: self.set_cvd_anchor_ts(
                            value
                        )
                    )
            if self._cvd_anchor_ts_ms is not None:
                reset = menu.addAction("Сбросить якорь CVD")
                reset.triggered.connect(
                    lambda _checked=False: self.clear_cvd_anchor()
                )
        else:
            info = menu.addAction(
                "Якорь CVD доступен в режиме Окно / Видимое"
            )
            info.setEnabled(False)
            if self._cvd_anchor_ts_ms is not None:
                reset = menu.addAction("Сбросить якорь CVD")
                reset.triggered.connect(
                    lambda _checked=False: self.clear_cvd_anchor()
                )
        if menu.isEmpty():
            event.ignore()
            return
        menu.exec(event.globalPos())
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if event.button() == Qt.MouseButton.MiddleButton:
            self._handle_mmb_press(pos)
            event.accept()
            return
        data = self._data
        if (
            event.button() != Qt.MouseButton.LeftButton
            or data is None
            or data.n <= 0
        ):
            super().mousePressEvent(event)
            return
        hit = self._hit(pos)
        if hit.kind == KIND_JUMP:
            self.jump_to_latest()
            event.accept()
            return
        if hit.kind == KIND_SPLITTER and hit.splitter_index is not None:
            self._begin_splitter_drag(hit.splitter_index, pos)
            event.accept()
            return
        if hit.kind == KIND_Y_AXIS and hit.panel_key is not None:
            self._begin_y_drag(hit.panel_key, pos)
            event.accept()
            return
        if hit.kind == KIND_X_AXIS:
            self._begin_x_drag(pos)
            event.accept()
            return
        if hit.kind == KIND_PLOT:
            self._alt_down = False
            self._hide_tooltip()
            hit_panel = hit.panel_key
            # Armed click-to-click линейка (после короткого СКМ): ЛКМ фиксирует
            # её ДО диспетча инструментов и pan.
            if self._mmb_armed_click and self._measure is not None:
                self._update_measure_end(pos, event.modifiers())
                self._freeze_measure()
                event.accept()
                return
            if self._tool_mode == TOOL_HLINE and hit_panel is not None:
                self._place_hline(pos, hit_panel, event.modifiers())
                event.accept()
                return
            if self._tool_mode == TOOL_VLINE:
                self._place_vline(pos, event.modifiers())
                event.accept()
                return
            if self._tool_mode == TOOL_TREND and hit_panel is not None:
                self._handle_trend_click(pos, hit_panel, event.modifiers())
                event.accept()
                return
            if self._tool_mode == TOOL_MEASURE and hit_panel is not None:
                self._handle_measure_click(pos, hit_panel, event.modifiers())
                event.accept()
                return
            shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if shift and hit_panel is not None:
                # Быстрая линейка: Shift+ЛКМ-драг в режиме курсора.
                if self._start_measure(pos, hit_panel, event.modifiers()):
                    self._measure_dragging = True
                    self._hover_pos = pos
                    self._hover_panel = hit_panel
                    self.setCursor(Qt.CursorShape.CrossCursor)
                self.update()
                event.accept()
                return
            # Обычный клик в cursor-режиме сбрасывает замороженную линейку.
            if self._measure is not None:
                self._measure = None
                self._measure_live = False
                self.drawings_changed.emit()
            dhit = self._hit_drawing(pos)
            if dhit is not None and self._begin_drawing_drag(
                dhit, pos, hit_panel or ""
            ):
                event.accept()
                return
            if self._drawings is not None and self._drawings.selected_id is not None:
                self._drawings.selected_id = None
                self.update()
            self._panning = True
            self._pan_start_x = pos.x()
            self._pan_anchor = self._viewport.anchor_from_end
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._clear_hover(request_update=False)
            self._set_interactive()
            event.accept()
            return
        super().mousePressEvent(event)

    def _handle_drag_move(self, pos: QPointF) -> bool:
        if self._drag == "none":
            return False
        if self._drag == KIND_SPLITTER:
            keys = self._drag_keys
            if keys and self._drag_start_pos is not None:
                dy = pos.y() - self._drag_start_pos.y()
                h1, h2 = self._drag_start_heights
                total_h = h1 + h2
                if total_h > 0.0:
                    if total_h <= MIN_PANEL_HEIGHT * 2.0:
                        new_h1 = total_h / 2.0
                    else:
                        new_h1 = max(
                            MIN_PANEL_HEIGHT,
                            min(h1 + dy, total_h - MIN_PANEL_HEIGHT),
                        )
                    w1, w2 = self._drag_start_weights
                    weight_sum = w1 + w2
                    if weight_sum > 0.0:
                        new_w1 = weight_sum * new_h1 / total_h
                        new_w2 = weight_sum - new_w1
                        weights = dict(self._panel_weights)
                        weights[keys[0]] = max(1e-4, new_w1)
                        weights[keys[1]] = max(1e-4, new_w2)
                        updated = _normalize_weights(weights)
                        if updated != self._panel_weights:
                            self._panel_weights = updated
                            self._panel_rects_key = None
                            self._set_interactive()
                            self.update()
            return True
        if self._drag == KIND_Y_AXIS:
            key = self._drag_panel
            rect = self._panel_rect_for(key)
            if (
                key is not None
                and rect is not None
                and self._drag_start_pos is not None
                and self._drag_start_range is not None
            ):
                dy = pos.y() - self._drag_start_pos.y()
                if abs(dy) > 0.0:
                    low, high = self._drag_start_range
                    new_low, new_high = resize_range(
                        low, high, dy, float(rect.height()), 0.5
                    )
                    current = self._panel_scales.get(key)
                    if (
                        current is None
                        or current.auto
                        or current.min_val != new_low
                        or current.max_val != new_high
                    ):
                        scale = PanelScale()
                        scale.set_manual((new_low, new_high))
                        self._panel_scales[key] = scale
                        self._set_interactive()
                        self.update()
            return True
        if self._drag == KIND_X_AXIS:
            data = self._data
            panels = self._panel_rects()
            if (
                data is not None
                and data.n > 0
                and panels
                and self._drag_start_pos is not None
            ):
                _left, width = self._x_bounds(panels)
                dx = pos.x() - self._drag_start_pos.x()
                # TradingView: drag вправо (dx>0) растягивает бары / zoom-in,
                # drag влево (dx<0) сжимает / zoom-out.
                exponent = -dx / max(120.0, width * 0.5)
                exponent = max(-5.0, min(5.0, exponent))
                factor = math.exp(exponent)
                factor = max(0.15, min(6.0, factor))
                self._viewport.set_visible_right_anchored(
                    self._drag_start_visible * factor, data.n
                )
                self._set_interactive()
                self.update()
            return True
        return False

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        alt_held = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
        suppress_alt = (
            self._tool_mode != TOOL_CURSOR
            or self._drawing_drag is not None
            or self._measure_dragging
        )
        if suppress_alt and alt_held:
            if self._alt_down:
                self._alt_down = False
                self._hide_tooltip()
        elif not suppress_alt and alt_held != self._alt_down:
            self._alt_down = alt_held
            if alt_held:
                if self._viewport.hover_index is not None:
                    self._update_tooltip()
            else:
                self._hide_tooltip()
        data = self._data
        if self._mmb_start is not None and not self._measure_dragging:
            dx = pos.x() - self._mmb_start.x()
            dy = pos.y() - self._mmb_start.y()
            if (
                self._mmb_panel is not None
                and math.hypot(dx, dy) > MMB_DRAG_THRESHOLD_PX
            ):
                start = QPointF(self._mmb_start)
                if self._start_measure(start, self._mmb_panel, event.modifiers()):
                    self._measure_dragging = True
                    self._measure_live = True
                    self._update_measure_end(pos, event.modifiers())
                    self._hover_pos = pos
                    self.setCursor(Qt.CursorShape.CrossCursor)
                    self.update()
                event.accept()
                return
            # Порог ещё не превышен — глотаем движение до release.
            event.accept()
            return
        if self._measure_dragging:
            self._update_measure_end(pos, event.modifiers())
            self._hover_pos = pos
            self.update()
            event.accept()
            return
        if self._handle_drawing_drag_move(pos, event.modifiers()):
            event.accept()
            return
        if self._panning:
            panels = self._panel_rects()
            if panels and data is not None and data.n > 0:
                _left, width = self._x_bounds(panels)
                slot = self._viewport.slot_width(width, data.n)
                if slot > 0:
                    delta_bars = (pos.x() - self._pan_start_x) / slot
                    self._viewport.anchor_from_end = self._pan_anchor + delta_bars
                    self._viewport.clamp(data.n)
            self._hide_tooltip()
            self.update()
            event.accept()
            return
        if self._handle_drag_move(pos):
            event.accept()
            return
        if self._pending is not None and self._pending.tool == TOOL_TREND:
            self._pending_pos = QPointF(pos)
            self.update()
            event.accept()
            return
        if (
            self._measure is not None
            and self._measure_live
            and (self._tool_mode == TOOL_MEASURE or self._mmb_armed_click)
        ):
            self._update_measure_end(pos, event.modifiers())
            self._hover_pos = pos
            self.update()
            event.accept()
            return
        self._update_hover_from_pos(pos)
        if self._tool_mode != TOOL_CURSOR:
            self._hover_hit = None
            if self.cursor().shape() != Qt.CursorShape.CrossCursor:
                self.setCursor(Qt.CursorShape.CrossCursor)
            event.accept()
            return
        hit = self._hit(pos)
        if hit.kind == KIND_PLOT:
            dhit = self._hit_drawing(pos)
            self._hover_hit = dhit
            if dhit is not None:
                if self.cursor().shape() != Qt.CursorShape.SizeAllCursor:
                    self.setCursor(Qt.CursorShape.SizeAllCursor)
                self.update()
                event.accept()
                return
        else:
            self._hover_hit = None
        self._apply_cursor(cursor_name_for(hit.kind))
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._handle_mmb_release(event.position(), event.modifiers())
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        finished = False
        if self._measure_dragging:
            # Завершение быстрой линейки: фиксируем readout до следующего клика/Esc.
            self._measure_dragging = False
            self._update_measure_end(event.position(), event.modifiers())
            self._measure_live = False
            self.drawings_changed.emit()
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
            event.accept()
            return
        if self._drawing_drag is not None:
            self._handle_drawing_drag_move(event.position(), event.modifiers())
            self._drawing_drag = None
            snapshot = self._drag_snapshot
            self._drag_snapshot = None
            current = self._drawings
            if (
                snapshot is not None
                and current is not None
                and not _same_drawings_content(snapshot, current)
            ):
                self._push_undo_snapshot(snapshot)
                self._persist_drawings()
                self.drawings_changed.emit()
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
            event.accept()
            return
        if self._panning:
            self._panning = False
            finished = True
        if self._drag == KIND_SPLITTER:
            self.panel_weights_changed.emit(dict(self._panel_weights))
        if self._drag != "none":
            self._drag = "none"
            self._drag_panel = None
            self._drag_splitter = None
            self._drag_keys = None
            self._drag_start_pos = None
            self._drag_start_range = None
            finished = True
        if finished:
            if self._interactive:
                self._settle_timer.start()
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self._update_hover_from_pos(event.position(), request_update=False)
            self._apply_cursor(cursor_name_for(self._hit(event.position()).kind))
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        pos = event.position()
        hit = self._hit(pos)
        # Двойной клик по рисунку или при активном инструменте НЕ сбрасывает вид.
        if (
            self._tool_mode != TOOL_CURSOR
            or self._pending is not None
            or self._measure is not None
            or self._hit_drawing(pos) is not None
        ):
            event.accept()
            return
        self._drag = "none"
        self._drag_panel = None
        self._drag_splitter = None
        self._drag_keys = None
        if hit.kind == KIND_Y_AXIS and hit.panel_key is not None:
            self._panel_scales[hit.panel_key] = PanelScale()
            self.update()
            event.accept()
            return
        if hit.kind == KIND_X_AXIS:
            n = self._data.n if self._data is not None else 0
            if n > 0:
                self._viewport.visible_count = float(min(DEFAULT_VIEW_BARS, n))
                self._viewport.anchor_from_end = (
                    -self._viewport.default_right_padding(n)
                )
                self._viewport.clamp(n)
            self.update()
            event.accept()
            return
        if hit.kind == KIND_PLOT:
            self.reset_view(reset_scales=True)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    # ==================== КЛАВИАТУРА ====================

    def _handle_escape(self) -> None:
        if self._pending is not None:
            self._cancel_pending()
            self.update()
            return
        if self._measure is not None:
            self._measure = None
            self._measure_live = False
            self._measure_dragging = False
            self._mmb_start = None
            self._mmb_panel = None
            self._mmb_armed_click = False
            self.drawings_changed.emit()
            self.update()
            return
        if self._mmb_start is not None or self._mmb_armed_click:
            self._mmb_start = None
            self._mmb_panel = None
            self._mmb_armed_click = False
            self._apply_tool_cursor()
            self.update()
            return
        ds = self._drawings
        if ds is not None and ds.selected_id is not None:
            ds.selected_id = None
            self.update()
            return
        if self._tool_mode != TOOL_CURSOR:
            self.set_tool_mode(TOOL_CURSOR)

    def _delete_selected_drawing(self) -> bool:
        ds = self._drawings
        if ds is None or ds.selected_id is None:
            return False
        self._push_undo_snapshot()
        if not ds.remove(ds.selected_id):
            self._undo_stack.pop()
            return False
        self._persist_drawings()
        self._drawing_drag = None
        self._hover_hit = None
        self.drawings_changed.emit()
        self.update()
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key == Qt.Key.Key_Alt:
            if not self._alt_down:
                self._alt_down = True
                if self._viewport.hover_index is not None:
                    self._update_tooltip()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self._handle_escape()
            event.accept()
            return
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        if ctrl and key == Qt.Key.Key_Z:
            redo = bool(mods & Qt.KeyboardModifier.ShiftModifier)
            if (self.redo_drawings() if redo else self.undo_drawings()):
                event.accept()
                return
        if ctrl and key == Qt.Key.Key_Y and self.redo_drawings():
            event.accept()
            return
        if key in (
            Qt.Key.Key_Delete,
            Qt.Key.Key_Backspace,
        ) and self._delete_selected_drawing():
            event.accept()
            return
        if (
            event.modifiers() == Qt.KeyboardModifier.NoModifier
            and key in _TOOL_KEYS
        ):
            self.set_tool_mode(_TOOL_KEYS[key])
            event.accept()
            return
        data = self._data
        if data is None or data.n <= 0:
            super().keyPressEvent(event)
            return
        n = data.n
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        step = 0.25 if shift else 0.05
        handled = True
        if key == Qt.Key.Key_Left:
            # К более старым барам (+anchor_from_end).
            self._viewport.pan_bars(step * self._viewport.visible_count, n)
        elif key == Qt.Key.Key_Right:
            self._viewport.pan_bars(-step * self._viewport.visible_count, n)
        elif key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self._viewport.zoom(0.82, 0.5, n)
        elif key == Qt.Key.Key_Minus:
            self._viewport.zoom(1.22, 0.5, n)
        elif key == Qt.Key.Key_Home:
            self._viewport.anchor_from_end = max(
                0.0, float(n) - float(self._viewport.visible_count)
            )
            self._viewport.clamp(n)
        elif key == Qt.Key.Key_End:
            self._viewport.jump_to_latest(n)
        elif key == Qt.Key.Key_R:
            self.reset_view(reset_scales=True)
            event.accept()
            return
        else:
            handled = False
        if handled:
            if self._hover_pos is not None:
                self._update_hover_from_pos(
                    self._hover_pos, request_update=False
                )
            self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Alt:
            self._alt_down = False
            self._hide_tooltip()
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event) -> None:
        self._alt_down = False
        self._hide_tooltip()
        super().focusOutEvent(event)

    def leaveEvent(self, event) -> None:
        self._cancel_interactive()
        self._viewport.hover_index = None
        self._hover_pos = None
        self._hover_panel = None
        self._hover_hit = None
        self._alt_down = False
        self._panning = False
        self._drag = "none"
        self._drag_panel = None
        self._drag_splitter = None
        self._drag_keys = None
        self._jump_rect = None
        self._mmb_start = None
        self._mmb_panel = None
        if self._measure_dragging:
            self._measure_dragging = False
            self._measure_live = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._hide_tooltip()
        self.update()
        super().leaveEvent(event)
