"""Виджет графика OI & Delta Regime, делегирующий отрисовку модулям пакета."""

from __future__ import annotations

import bisect
import math
from datetime import datetime, timedelta, timezone

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from app.services.oi_regime.models import (
    SPOT_STATUS_DIV,
    SPOT_STATUS_SYNC,
    CandleBar,
    MultiBarZone,
    RegimeBundle,
    RegimeParams,
)
from app.tools.oi_regime.chart import geometry, interactions
from app.tools.oi_regime.chart import markers as chart_markers
from app.tools.oi_regime.chart import render_price as chart_price
from app.tools.oi_regime.chart import render_z as chart_z
from app.tools.oi_regime.chart import tooltip as chart_tooltip
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

DEFAULT_VIEW_BARS = geometry.DEFAULT_VIEW_BARS
MIN_VIEW_BARS = geometry.MIN_VIEW_BARS


class OIRegimeChart(QWidget):
    """Свечи, подсветка аномалий, маркеры режимов и подграфик Z-score."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bundle: RegimeBundle | None = None
        self._bars: list[CandleBar] = []
        self._params: RegimeParams | None = None
        self._show_zscore = True
        self._threshold_oi = 2.0
        self._threshold_delta = 1.5
        self._only_absorption = False
        self._hide_weak_spot = False
        self._hide_closes = False
        self._anomaly_bg = "medium"
        self._zones_sorted: list[MultiBarZone] = []
        self._zone_starts: list[int] = []
        self._show_multi_bar = False
        self._show_trap_levels = False
        self._show_spot_z = False
        self._show_standalone_absorption = False
        self._spot_track_available = False
        self._visible_count = float(DEFAULT_VIEW_BARS)
        self._anchor_from_end = 0.0
        self._hover_index: int | None = None
        self._hover_pos: QPointF | None = None
        self._panning = False
        self._pan_start_x = 0.0
        self._pan_anchor = 0.0
        self._flash_index: int | None = None
        self._selected_index: int | None = None
        self._selected_ts: int | None = None
        self._ribbon_rect: QRectF | None = None
        self._hover_zone: MultiBarZone | None = None
        self._measuring = False
        self._measure_start: QPointF | None = None
        self._measure_end: QPointF | None = None
        # Двухслойный кэш: тяжёлая статика в QPixmap, поверх — только оверлей.
        self._cache_pixmap: QPixmap | None = None
        self._cache_key: tuple | None = None
        self._cache_build_count = 0
        self._cache_hit_count = 0
        self._data_version = 0
        self._tooltip_key: tuple | None = None
        self._right_axis_width: float | None = None
        self._lod_series: dict[str, list] = {}
        self._lod_np: dict[str, object] = {}
        self._frame_view_key: tuple | None = None
        self._frame_cache: tuple | None = None

        self.setMouseTracking(True)
        self.setMinimumHeight(280)

        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._clear_flash)

        self._tooltip = QFrame(self)
        self._tooltip.setObjectName("OiChartTooltip")
        self._tooltip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        tooltip_lay = QVBoxLayout(self._tooltip)
        tooltip_lay.setContentsMargins(10, 8, 10, 8)
        self._tooltip_label = QLabel("")
        self._tooltip_label.setTextFormat(Qt.TextFormat.RichText)
        self._tooltip_label.setWordWrap(True)
        self._tooltip_label.setMaximumWidth(360)
        self._tooltip_label.setStyleSheet(
            "color: #F8FAFC; font-size: 12px; background: transparent;"
        )
        tooltip_lay.addWidget(self._tooltip_label)
        self._tooltip.hide()

    # ==================== ПУБЛИЧНЫЙ API ====================

    def set_bundle(self, bundle: RegimeBundle, *, reset_view: bool = False) -> None:
        old_key = (
            (self._bundle.symbol, self._bundle.timeframe) if self._bundle is not None else None
        )
        new_key = (bundle.symbol, bundle.timeframe)
        self._bundle = bundle
        self._bars = list(bundle.bars)
        self._build_lod_series()
        # Зоны заранее сортируем по start_index: _zone_for_index ищет через bisect,
        # без линейного прохода по всем зонам на каждое движение мыши.
        self._zones_sorted = sorted(
            bundle.multi_zones, key=lambda zone: (zone.start_index, zone.end_index)
        )
        self._zone_starts = [zone.start_index for zone in self._zones_sorted]
        self._params = bundle.params
        self._threshold_oi = bundle.params.threshold_oi
        self._threshold_delta = bundle.params.threshold_delta
        self._spot_track_available = bool(bundle.spot_available) and any(
            bar.z_spot_delta is not None for bar in self._bars
        )
        if old_key != new_key:
            self._selected_index = None
            self._selected_ts = None
        elif self._selected_ts is not None and self._bars:
            self._selected_index = min(
                range(len(self._bars)),
                key=lambda i: abs(self._bars[i].open_time_ms - int(self._selected_ts)),
            )
            self._selected_ts = self._bars[self._selected_index].open_time_ms
        if reset_view or old_key != new_key or self._visible_count <= 0:
            self.reset_view()
        else:
            self._visible_count = min(self._visible_count, float(max(1, len(self._bars))))
            self._clamp_view()
        self._hover_index = None
        self._hover_zone = None
        self._tooltip.hide()
        self._data_version += 1
        self._tooltip_key = None
        self._frame_view_key = None
        self._frame_cache = None
        self.invalidate_cache()

    def clear(self) -> None:
        """Полностью очищает данные графика (например, при смене тикера)."""
        self._bundle = None
        self._bars = []
        self._lod_series = {}
        self._lod_np = {}
        self._frame_view_key = None
        self._frame_cache = None
        self._params = None
        self._zones_sorted = []
        self._zone_starts = []
        self._spot_track_available = False
        self._hover_index = None
        self._hover_pos = None
        self._hover_zone = None
        self._selected_index = None
        self._selected_ts = None
        self._flash_index = None
        self._measuring = False
        self._panning = False
        self._tooltip.hide()
        self._data_version += 1
        self._tooltip_key = None
        self.invalidate_cache()

    # ==================== КЭШ СТАТИЧЕСКОГО КАДРА ====================

    @property
    def cache_build_count(self) -> int:
        return self._cache_build_count

    @property
    def cache_hit_count(self) -> int:
        return self._cache_hit_count

    def invalidate_cache(self) -> None:
        """Сбрасывает QPixmap-кэш статического слоя и планирует перерисовку.

        Сам буфер ``QPixmap`` переиспользуется при том же размере, чтобы не
        аллоцировать мегабайты памяти на каждый pan/zoom.
        """
        self._cache_key = None
        self.update()

    def _build_lod_series(self) -> None:
        """Плоские числовые серии баров для быстрого LOD-бакетирования."""
        bars = self._bars
        if not bars:
            self._lod_series = {}
            self._lod_np = {}
            return
        nan = float("nan")

        def _z(value) -> float:
            return nan if value is None else float(value)

        self._lod_series = {
            "open": [float(bar.open) for bar in bars],
            "high": [float(bar.high) for bar in bars],
            "low": [float(bar.low) for bar in bars],
            "close": [float(bar.close) for bar in bars],
            "z_doi": [_z(bar.z_doi) for bar in bars],
            "z_fut": [_z(bar.z_fut_delta) for bar in bars],
            "z_spot": [_z(bar.z_spot_delta) for bar in bars],
            "strength": [
                max(abs(bar.z_doi or 0.0), abs(bar.z_fut_delta or 0.0))
                for bar in bars
            ],
            "anomaly": [bool(bar.is_anomaly) for bar in bars],
            "absorption": [bool(bar.is_absorption) for bar in bars],
            "spot_good": [
                bar.spot_status in (SPOT_STATUS_SYNC, SPOT_STATUS_DIV)
                for bar in bars
            ],
            "is_close": [
                bar.regime_key in ("LONG_CLOSE", "SHORT_CLOSE") for bar in bars
            ],
        }
        try:
            import numpy as np

            series = self._lod_series
            self._lod_np = {
                "open": np.asarray(series["open"], dtype=np.float64),
                "high": np.asarray(series["high"], dtype=np.float64),
                "low": np.asarray(series["low"], dtype=np.float64),
                "close": np.asarray(series["close"], dtype=np.float64),
                "z_doi": np.asarray(series["z_doi"], dtype=np.float64),
                "z_fut": np.asarray(series["z_fut"], dtype=np.float64),
                "z_spot": np.asarray(series["z_spot"], dtype=np.float64),
            }
        except Exception:  # noqa: BLE001 - numpy опционален для LOD
            self._lod_np = {}

    def _lod_marked_mask(self) -> list[bool]:
        """Булев массив баров, проходящих текущие фильтры маркеров/фона."""
        series = self._lod_series
        if not series:
            return []
        mask = list(series["anomaly"])
        if self._only_absorption:
            absorption = series["absorption"]
            mask = [flag and absorption[i] for i, flag in enumerate(mask)]
        if self._hide_weak_spot:
            spot_good = series["spot_good"]
            mask = [flag and spot_good[i] for i, flag in enumerate(mask)]
        if self._hide_closes:
            is_close = series["is_close"]
            mask = [flag and not is_close[i] for i, flag in enumerate(mask)]
        return mask

    def _right_axis_px(self) -> float:
        """Ширина правой оси цены по QFontMetrics с запасом под LIVE/Погл. теги."""
        if self._right_axis_width is None:
            font = QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold)
            metrics = QFontMetrics(font)
            samples = (
                "LIVE 999,999.99",
                "Погл. 999,999",
                "Набор 999,999",
                "99,999,999.99",
            )
            width = max(metrics.horizontalAdvance(text) for text in samples) + 18.0
            self._right_axis_width = max(70.0, float(width))
        return self._right_axis_width

    def _frame_view_key_tuple(self) -> tuple:
        """Ключ геометрии кадра: данные, viewport, размеры (без фильтров/выбора)."""
        return (
            self._data_version,
            round(self._visible_count, 6),
            round(self._anchor_from_end, 6),
            self.width(),
            self.height(),
            round(self.devicePixelRatioF(), 3),
            self._show_zscore,
            self._show_multi_bar,
        )

    def _cache_tuple(
        self,
        first: int,
        last: int,
        low: float,
        high: float,
    ) -> tuple:
        return (
            self._data_version,
            round(self._visible_count, 6),
            round(self._anchor_from_end, 6),
            first,
            last,
            round(low, 10),
            round(high, 10),
            self.width(),
            self.height(),
            round(self.devicePixelRatioF(), 3),
            self._show_zscore,
            self._threshold_oi,
            self._threshold_delta,
            self._only_absorption,
            self._hide_weak_spot,
            self._hide_closes,
            self._anomaly_bg,
            self._show_multi_bar,
            self._show_trap_levels,
            self._show_spot_z,
            self._show_standalone_absorption,
            self._spot_track_available,
            self._selected_index,
            self._flash_index,
        )

    def _draw_static(
        self,
        painter: QPainter,
        price_rect: QRectF,
        z_rect: QRectF | None,
        first: int,
        last: int,
        low: float,
        high: float,
        span: float,
    ) -> None:
        chart_price.draw_price_grid(self, painter, price_rect, low, high)
        chart_price.draw_time_axis(self, painter, price_rect, z_rect, first, last)
        chart_price.draw_oi_unavailable_zone(self, painter, price_rect, first)
        chart_price.draw_anomaly_bands(
            self, painter, price_rect, z_rect, first, last, low, high
        )
        chart_price.draw_trap_levels(self, painter, price_rect, first, last, low, high)
        chart_price.draw_candles(
            self, painter, price_rect, first, last, low, high, span
        )
        chart_price.draw_multi_zones_price(
            self,
            painter,
            price_rect,
            first,
            last,
            low,
            high,
            apply_hover=False,
        )
        chart_markers.draw_markers(
            self, painter, price_rect, first, last, low, high, span
        )
        if self._ribbon_rect is not None:
            chart_price.draw_multi_bar_ribbon(
                self,
                painter,
                self._ribbon_rect,
                first,
                last,
                apply_hover=False,
            )
        if z_rect is not None:
            chart_z.draw_zscore(self, painter, z_rect, first, last)
        chart_price.draw_selection(self, painter, price_rect, z_rect, first, last)
        chart_price.draw_flash(self, painter, price_rect, z_rect)

    def _rebuild_cache(
        self,
        price_rect: QRectF,
        z_rect: QRectF | None,
        first: int,
        last: int,
        low: float,
        high: float,
        span: float,
        key: tuple,
    ) -> None:
        width = max(1, int(self.width()))
        height = max(1, int(self.height()))
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pix_w = max(1, int(math.ceil(width * dpr)))
        pix_h = max(1, int(math.ceil(height * dpr)))
        pixmap = self._cache_pixmap
        if (
            pixmap is None
            or pixmap.width() != pix_w
            or pixmap.height() != pix_h
            or abs(pixmap.devicePixelRatio() - dpr) > 1e-6
        ):
            pixmap = QPixmap(pix_w, pix_h)
            pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(QColor(PALETTE["surface"]))
        cache_painter = QPainter(pixmap)
        cache_painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        try:
            self._draw_static(
                cache_painter, price_rect, z_rect, first, last, low, high, span
            )
        finally:
            cache_painter.end()
        self._cache_pixmap = pixmap
        self._cache_key = key
        self._cache_build_count += 1

    def set_show_zscore(self, enabled: bool) -> None:
        self._show_zscore = bool(enabled)
        self._tooltip_key = None
        self.update()

    def set_thresholds(self, threshold_oi: float, threshold_delta: float) -> None:
        self._threshold_oi = float(threshold_oi)
        self._threshold_delta = float(threshold_delta)
        self._tooltip_key = None
        self.update()

    def set_filters(
        self,
        only_absorption: bool,
        hide_weak_spot: bool,
        hide_closes: bool = False,
    ) -> None:
        self._only_absorption = bool(only_absorption)
        self._hide_weak_spot = bool(hide_weak_spot)
        self._hide_closes = bool(hide_closes)
        self._tooltip_key = None
        self.update()

    def set_overlays(
        self,
        *,
        show_multi_bar: bool,
        show_trap_levels: bool,
        show_spot_z: bool,
        show_standalone_absorption: bool,
    ) -> None:
        """Включает/выключает ненавязчивые оверлеи графика."""
        self._show_multi_bar = bool(show_multi_bar)
        self._show_trap_levels = bool(show_trap_levels)
        self._show_spot_z = bool(show_spot_z)
        self._show_standalone_absorption = bool(show_standalone_absorption)
        if not self._show_multi_bar:
            self._hover_zone = None
        self._tooltip_key = None
        self.update()

    def set_anomaly_background(self, mode: str) -> None:
        """Интенсивность мягких фоновых полос аномалий: weak / medium / off."""
        clean = str(mode or "medium").strip().lower()
        if clean not in chart_price.ANOMALY_BG_SCALE:
            clean = "medium"
        self._anomaly_bg = clean
        self.update()

    @property
    def anomaly_background(self) -> str:
        return self._anomaly_bg

    def clear_selection(self) -> None:
        self._selected_index = None
        self._selected_ts = None
        self.update()

    @property
    def selected_index(self) -> int | None:
        return self._selected_index

    def center_on_timestamp(self, ts_ms: object) -> None:
        """Мягко центрирует вид на свече с ближайшим open_time_ms и подсвечивает её."""
        if not self._bars:
            return
        try:
            target_ms = int(ts_ms)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        index = min(
            range(len(self._bars)),
            key=lambda i: abs(self._bars[i].open_time_ms - target_ms),
        )
        count = max(float(MIN_VIEW_BARS), min(self._visible_count, float(len(self._bars))))
        self._visible_count = count
        self._anchor_from_end = (len(self._bars) - 1 - index) - count / 2.0
        self._clamp_view()
        self._flash_index = index
        self._selected_index = index
        self._selected_ts = self._bars[index].open_time_ms
        self._flash_timer.start(1400)
        self.update()

    def reset_view(self) -> None:
        count = min(float(DEFAULT_VIEW_BARS), float(max(1, len(self._bars))))
        self._visible_count = max(float(MIN_VIEW_BARS), count)
        self._visible_count = min(self._visible_count, float(max(1, len(self._bars))))
        self._anchor_from_end = 0.0
        self._clamp_view()
        self.update()

    # ==================== ГЕОМЕТРИЯ (делегирует geometry.py) ====================

    def _clamp_view(self) -> None:
        self._visible_count, self._anchor_from_end = geometry.clamp_view(
            self._visible_count, self._anchor_from_end, len(self._bars)
        )

    def _view_start_end(self) -> tuple[float, float]:
        return geometry.view_start_end(
            len(self._bars), self._visible_count, self._anchor_from_end
        )

    def _rects(self) -> tuple[QRectF, QRectF | None]:
        price, z_rect, ribbon = geometry.layout_rects(
            float(self.width()),
            float(self.height()),
            show_zscore=self._show_zscore,
            show_multi_bar=self._show_multi_bar,
            ribbon_height=chart_price.MULTI_RIBBON_HEIGHT,
            right_axis_width=self._right_axis_px(),
        )
        price_rect = QRectF(price.x, price.y, price.width, price.height)
        self._ribbon_rect = (
            QRectF(ribbon.x, ribbon.y, ribbon.width, ribbon.height)
            if ribbon is not None
            else None
        )
        z_qrect = (
            QRectF(z_rect.x, z_rect.y, z_rect.width, z_rect.height)
            if z_rect is not None
            else None
        )
        return price_rect, z_qrect

    def _is_bar_marked(self, bar: CandleBar) -> bool:
        if not bar.is_anomaly:
            return False
        if self._only_absorption and not bar.is_absorption:
            return False
        if self._hide_weak_spot and bar.spot_status not in (
            SPOT_STATUS_SYNC,
            SPOT_STATUS_DIV,
        ):
            return False
        if self._hide_closes and bar.regime_key in ("LONG_CLOSE", "SHORT_CLOSE"):
            return False
        return True

    def _visible_indices(self) -> tuple[int, int]:
        return geometry.visible_indices(
            len(self._bars), self._visible_count, self._anchor_from_end
        )

    def _index_at_x(self, x: float, rect: QRectF) -> int | None:
        return geometry.index_at_x(
            x, rect, len(self._bars), self._visible_count, self._anchor_from_end
        )

    def _x_for_index(self, index: int, rect: QRectF) -> float:
        return geometry.x_for_index(
            index, rect, len(self._bars), self._visible_count, self._anchor_from_end
        )

    def _slot_width(self, rect: QRectF) -> float:
        return geometry.slot_width(rect, self._visible_count)

    def _price_range(self, first: int, last: int) -> tuple[float, float, float]:
        np_series = self._lod_np
        if (
            np_series
            and self._bars
            and 0 <= first <= last < len(self._bars)
        ):
            highs = np_series["high"][first : last + 1]
            lows = np_series["low"][first : last + 1]
            high = float(highs.max())
            low = float(lows.min())
            if not (math.isfinite(high) and math.isfinite(low)):
                return geometry.price_range(self._bars, first, last)
            if high <= low:
                high = low + max(1e-8, abs(low) * 0.01)
            span = high - low
            pad = span * geometry.PRICE_PAD_FRAC
            return low - pad, high + pad, span
        return geometry.price_range(self._bars, first, last)

    @staticmethod
    def _nice_step(span: float, target_ticks: int = 5) -> float:
        return geometry.nice_step(span, target_ticks)

    def _price_to_y(self, price: float, rect: QRectF, low: float, high: float) -> float:
        return geometry.price_to_y(price, rect, low, high)

    def _y_to_price(self, y: float, rect: QRectF, low: float, high: float) -> float:
        return geometry.y_to_price(y, rect, low, high)

    def _format_time(self, ts_ms: int) -> str:
        tz = self._params.tz_offset_hours if self._params is not None else 0
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc) + timedelta(hours=tz)
        first, last = self._visible_indices()
        span_ms = 0
        if 0 <= first <= last < len(self._bars):
            span_ms = self._bars[last].open_time_ms - self._bars[first].open_time_ms
        if span_ms > 24 * 3600 * 1000:
            return dt.strftime("%d.%m %H:%M")
        return dt.strftime("%H:%M")

    def _format_datetime(self, ts_ms: int) -> str:
        tz = self._params.tz_offset_hours if self._params is not None else 0
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc) + timedelta(hours=tz)
        return dt.strftime("%d.%m.%Y %H:%M")

    # ==================== ЗОНЫ ====================

    def _zone_visible(self, zone: MultiBarZone) -> bool:
        """Зона проходит фильтр «Скрыть закрытия (−)»."""
        return not (
            self._hide_closes and zone.regime_key in ("LONG_CLOSE", "SHORT_CLOSE")
        )

    def _visible_zones(self, first: int, last: int) -> list[MultiBarZone]:
        """Зоны мульти-бар режимов, пересекающиеся с видимым окном."""
        if not self._show_multi_bar or self._bundle is None:
            return []
        return [
            zone
            for zone in self._zones_sorted
            if zone.end_index >= first
            and zone.start_index <= last
            and self._zone_visible(zone)
        ]

    def _zone_span(
        self, zone: MultiBarZone, rect: QRectF, first: int, last: int
    ) -> tuple[float, float] | None:
        """Пиксельный диапазон зоны с обрезкой по видимому окну."""
        start = max(zone.start_index, first)
        end = min(zone.end_index, last)
        if start > end:
            return None
        slot = self._slot_width(rect)
        x1 = max(rect.left(), self._x_for_index(start, rect) - slot / 2.0)
        x2 = min(rect.right(), self._x_for_index(end, rect) + slot / 2.0)
        if x2 - x1 < 1.0:
            return None
        return x1, x2

    def _zone_for_index(self, index: int | None) -> MultiBarZone | None:
        """Зона, покрывающая бар (hover-подсветка и тултип): поиск через bisect."""
        if index is None or not self._show_multi_bar or not self._zones_sorted:
            return None
        pos = bisect.bisect_right(self._zone_starts, index) - 1
        if pos < 0:
            return None
        zone = self._zones_sorted[pos]
        if zone.start_index <= index <= zone.end_index and self._zone_visible(zone):
            return zone
        return None

    # ==================== ОТРИСОВКА ====================

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            if not self._bars:
                painter.fillRect(self.rect(), QColor(PALETTE["surface"]))
                painter.setPen(QColor(PALETTE["text_muted"]))
                painter.setFont(QFont(FONT_FAMILY_UI, 11))
                painter.drawText(
                    self.rect(),
                    Qt.AlignmentFlag.AlignCenter,
                    "Нет данных для отображения",
                )
                return

            view_key = self._frame_view_key_tuple()
            frame = self._frame_cache if self._frame_view_key == view_key else None
            if frame is not None:
                first, last, low, high, span, price_rect, z_rect, ribbon_rect = frame
                self._ribbon_rect = ribbon_rect
            else:
                price_rect, z_rect = self._rects()
                if price_rect.width() <= 10 or price_rect.height() <= 10:
                    return
                first, last = self._visible_indices()
                if last < first:
                    return
                low, high, span = self._price_range(first, last)
                self._frame_cache = (
                    first,
                    last,
                    low,
                    high,
                    span,
                    price_rect,
                    z_rect,
                    self._ribbon_rect,
                )
                self._frame_view_key = view_key
            key = self._cache_tuple(first, last, low, high)
            if self._cache_pixmap is None or self._cache_key != key:
                self._rebuild_cache(
                    price_rect, z_rect, first, last, low, high, span, key
                )
            else:
                self._cache_hit_count += 1
            if self._cache_pixmap is not None:
                painter.drawPixmap(0, 0, self._cache_pixmap)

            # ---- Динамический оверлей (не перестраивает кэш статики) ----
            chart_price.draw_hover_overlay(
                self, painter, price_rect, self._ribbon_rect, first, last, low, high
            )
            chart_price.draw_measure(self, painter, price_rect, z_rect, low, high)
            chart_price.draw_crosshair(self, painter, price_rect, z_rect, low, high)
        finally:
            painter.end()

    # ==================== TOOLTIP (делегирует tooltip.py) ====================

    def _tooltip_html(self, bar: CandleBar) -> str:
        return chart_tooltip.tooltip_html(self, bar)

    def _multi_zone_tooltip_html(self, zone: MultiBarZone) -> str:
        return chart_tooltip.multi_zone_tooltip_html(self, zone)

    def _update_tooltip(self) -> None:
        chart_tooltip.update_tooltip(self)

    def _position_tooltip(self) -> None:
        chart_tooltip.position_tooltip(self)

    # ==================== ИНТЕРАКТИВНОСТЬ ====================

    def _clear_flash(self) -> None:
        interactions.clear_flash(self)

    def _update_hover_from_pos(self, pos: QPointF) -> None:
        interactions.update_hover_from_pos(self, pos)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt API
        if not interactions.wheel_event(self, event):
            super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if not interactions.mouse_press_event(self, event):
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if not interactions.mouse_move_event(self, event):
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if not interactions.mouse_release_event(self, event):
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if not interactions.mouse_double_click_event(self, event):
            super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        interactions.leave_event(self, event)
        super().leaveEvent(event)
