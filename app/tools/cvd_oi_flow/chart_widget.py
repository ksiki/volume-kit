"""Многопанельный интерактивный график CVD & OI Flow на чистом QPainter."""

from __future__ import annotations

import bisect
import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPen,
    QPolygonF,
    QWheelEvent,
)
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from app.services.cvd_oi_flow.models import DashboardBar, DashboardBundle
from app.tools.cvd_oi_flow.labels import (
    EXCHANGE_COLORS,
    EXCHANGE_SHORT,
    FUT_CVD_COLOR,
    FUNDING_NEGATIVE,
    FUNDING_POSITIVE,
    OI_AGGREGATE_COLOR,
    PANEL_ORDER,
    PANEL_WEIGHTS,
    SPOT_CVD_COLOR,
    fmt_pct,
    fmt_rate,
    fmt_usd,
    fmt_oi,
    format_datetime,
    format_time,
    format_utc_time,
)
from app.tools.cvd_oi_flow.viewport import TimeViewport
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

_LEFT = 10.0
_RIGHT = 84.0
_TOP = 10.0
_BOTTOM = 26.0
_PANEL_GAP = 6.0
_ZERO_COLOR = "#94A3B8"
_UTC_MARK_COLOR = "#CBD5E1"


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(float(value))


def _fmt_num(value: float | None, digits: int = 2, signed: bool = True) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    pattern = f"{{:+.{digits}f}}" if signed else f"{{:,.{digits}f}}"
    text = pattern.format(value)
    if signed and abs(value) >= 1000:
        sign = "+" if value >= 0 else "-"
        text = sign + f"{abs(value):,.{digits}f}"
    return text


def _fmt_price(value: float, step: float) -> str:
    decimals = 0
    if step > 0:
        decimals = max(0, min(8, int(-math.floor(math.log10(step))) if step < 1 else 0))
    return f"{value:,.{decimals}f}"


class CvdOiFlowChart(QWidget):
    """5 синхронизированных панелей с одним TimeViewport и crosshair."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bundle: DashboardBundle | None = None
        self._bars: list[DashboardBar] = []
        self._times: list[int] = []
        self._bundle_key: tuple[str, str] | None = None
        self._viewport = TimeViewport()
        self._visible_panels: dict[str, bool] = {key: True for key in PANEL_ORDER}
        self._price_mode = "candles"
        self._oi_mode = "line"
        self._oi_show_exchanges = False
        self._hover_pos: QPointF | None = None
        self._panning = False
        self._pan_start_x = 0.0
        self._pan_anchor = 0.0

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

    # ==================== ПУБЛИЧНЫЙ API ====================

    def set_bundle(self, bundle: DashboardBundle, *, reset_view: bool = False) -> None:
        new_key = (bundle.symbol, bundle.timeframe)
        old_key = self._bundle_key
        self._bundle = bundle
        self._bars = list(bundle.bars)
        self._times = [bar.open_time_ms for bar in self._bars]
        self._bundle_key = new_key
        if reset_view or old_key != new_key or self._viewport.visible_count <= 0:
            self._viewport.reset(len(self._bars))
        else:
            self._viewport.clamp(len(self._bars))
        self._viewport.hover_index = None
        self._hover_pos = None
        self._tooltip.hide()
        self.update()

    def set_panel_visibility(self, visible: dict[str, bool]) -> None:
        self._visible_panels = {
            key: bool(visible.get(key, True)) for key in PANEL_ORDER
        }
        if not any(self._visible_panels.values()):
            self._viewport.hover_index = None
            self._hover_pos = None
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
        self._viewport.reset(len(self._bars))
        self.update()

    @property
    def viewport(self) -> TimeViewport:
        return self._viewport

    # ==================== ГЕОМЕТРИЯ ====================

    def _visible_panel_keys(self) -> list[str]:
        return [key for key in PANEL_ORDER if self._visible_panels.get(key, True)]

    def _panel_rects(self) -> list[tuple[str, QRectF]]:
        keys = self._visible_panel_keys()
        if not keys:
            return []
        left = _LEFT
        right = max(left + 40.0, self.width() - _RIGHT)
        width = right - left
        top = _TOP
        bottom = max(top + 20.0, self.height() - _BOTTOM)
        available = bottom - top
        if width <= 20.0 or available <= 20.0:
            return []
        total_gap = _PANEL_GAP * (len(keys) - 1)
        usable = max(10.0, available - total_gap)
        total_weight = sum(PANEL_WEIGHTS.get(key, 0.15) for key in keys) or 1.0
        rects: list[tuple[str, QRectF]] = []
        cursor = top
        for index, key in enumerate(keys):
            weight = PANEL_WEIGHTS.get(key, 0.15)
            height = usable * weight / total_weight
            if index == len(keys) - 1:
                height = max(10.0, bottom - cursor)
            rects.append((key, QRectF(left, cursor, width, height)))
            cursor += height + _PANEL_GAP
        return rects

    @staticmethod
    def _x_bounds(panels: list[tuple[str, QRectF]]) -> tuple[float, float]:
        if not panels:
            return 0.0, 0.0
        rect = panels[0][1]
        return rect.left(), rect.width()

    def _visible_indices(self) -> tuple[int, int]:
        n = len(self._bars)
        if n <= 0:
            return 0, -1
        start, end = self._viewport.view_start_end(n)
        first = max(0, int(math.floor(start)))
        last = min(n - 1, int(math.ceil(end)))
        if last < first:
            return 0, -1
        return first, last

    def _index_pos_for_time(self, ts_ms: int) -> float:
        times = self._times
        n = len(times)
        if n == 0:
            return 0.0
        step = self._bundle.step_ms if self._bundle is not None else 1
        pos = bisect.bisect_right(times, ts_ms) - 1
        if pos < 0:
            return float(pos + 1) + (ts_ms - times[0]) / max(1, step)
        if pos >= n - 1:
            return float(pos) + (ts_ms - times[pos]) / max(1, step)
        span = times[pos + 1] - times[pos]
        frac = (ts_ms - times[pos]) / span if span > 0 else 0.0
        return float(pos) + frac

    def _x_for_time(self, ts_ms: int, left: float, width: float) -> float:
        n = len(self._bars)
        if n <= 0:
            return left
        index_pos = self._index_pos_for_time(ts_ms)
        start, _ = self._viewport.view_start_end(n)
        slot = self._viewport.slot_width(width, n)
        return left + (index_pos - start + 0.5) * slot

    @staticmethod
    def _nice_step(span: float, target_ticks: int = 5) -> float:
        if not math.isfinite(span) or span <= 0:
            return 1.0
        raw = span / max(1, target_ticks)
        exponent = math.floor(math.log10(raw))
        fraction = raw / (10**exponent)
        if fraction <= 1:
            nice = 1.0
        elif fraction <= 2:
            nice = 2.0
        elif fraction <= 5:
            nice = 5.0
        else:
            nice = 10.0
        return nice * (10**exponent)

    @staticmethod
    def _y_bounds(
        values: list[float],
        *,
        include_zero: bool = False,
        pad_ratio: float = 0.07,
        min_span: float = 0.0,
    ) -> tuple[float, float] | None:
        clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
        if not clean and not include_zero:
            return None
        if include_zero:
            clean.append(0.0)
        low = min(clean)
        high = max(clean)
        if high - low < min_span and min_span > 0:
            mid = (high + low) / 2.0
            low = mid - min_span / 2.0
            high = mid + min_span / 2.0
        if high <= low:
            delta = max(abs(low) * 0.01, 1e-6)
            low -= delta
            high += delta
        pad = (high - low) * pad_ratio
        return low - pad, high + pad

    @staticmethod
    def _value_to_y(value: float, rect: QRectF, low: float, high: float) -> float:
        if high <= low:
            return rect.center().y()
        ratio = (value - low) / (high - low)
        return rect.bottom() - ratio * rect.height()

    def _draw_placeholder(
        self, painter: QPainter, rect: QRectF, message: str, title: str = ""
    ) -> None:
        painter.fillRect(rect, QColor(PALETTE["surface"]))
        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1))
        painter.drawRect(rect)
        if title:
            painter.setFont(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
            painter.setPen(QColor(PALETTE["text_secondary"]))
            painter.drawText(
                QRectF(rect.left() + 6, rect.top() + 3, rect.width() - 12, 14),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title,
            )
        painter.setFont(QFont(FONT_FAMILY_UI, 10))
        painter.setPen(QColor(PALETTE["text_muted"]))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, message)


    # ==================== ОТРИСОВКА: КАРКАС ====================

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor(PALETTE["surface"]))

        if not self._bars:
            painter.setPen(QColor(PALETTE["text_muted"]))
            painter.setFont(QFont(FONT_FAMILY_UI, 11))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Нет данных для отображения",
            )
            return

        panels = self._panel_rects()
        if not panels:
            painter.setPen(QColor(PALETTE["text_muted"]))
            painter.setFont(QFont(FONT_FAMILY_UI, 11))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Все панели скрыты — включите хотя бы одну на тулбаре",
            )
            return

        first, last = self._visible_indices()
        if last < first:
            return

        for key, rect in panels:
            if key == "price":
                self._draw_price(painter, rect, first, last)
            elif key == "oi":
                self._draw_oi(painter, rect, first, last)
            elif key in ("spot_cvd", "fut_cvd"):
                self._draw_cvd(painter, rect, first, last, key)
            elif key == "funding":
                self._draw_funding(painter, rect, first, last)

        self._draw_time_axis(painter, panels, first, last)
        self._draw_crosshair(painter, panels, first, last)

    def _draw_frame(
        self,
        painter: QPainter,
        rect: QRectF,
        low: float,
        high: float,
        formatter,
        *,
        zero_line: bool = False,
    ) -> None:
        painter.fillRect(rect, QColor(PALETTE["surface"]))
        step = self._nice_step(high - low, 5)
        start = math.floor(low / step) * step
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        value = start
        guard = 0
        while value <= high + step * 0.5 and guard < 64:
            guard += 1
            if low <= value <= high:
                y = self._value_to_y(value, rect, low, high)
                painter.setPen(QPen(QColor(PALETTE["border"]), 1))
                painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
                painter.setPen(QColor(PALETTE["text_muted"]))
                painter.drawText(
                    QRectF(rect.right() + 6, y - 8, _RIGHT - 10, 16),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    formatter(value, step),
                )
            value += step
        if zero_line and low <= 0 <= high:
            y0 = self._value_to_y(0.0, rect, low, high)
            painter.setPen(QPen(QColor(_ZERO_COLOR), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(rect.left(), y0), QPointF(rect.right(), y0))
        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)

    def _draw_title_legend(
        self,
        painter: QPainter,
        rect: QRectF,
        title: str,
        legend: list[tuple[str, str]] | None = None,
    ) -> None:
        painter.setFont(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
        painter.setPen(QColor(PALETTE["text_secondary"]))
        font_metrics = QFontMetrics(painter.font())
        x = rect.left() + 6.0
        y = rect.top() + 4.0
        title_width = font_metrics.horizontalAdvance(title)
        painter.drawText(
            QRectF(x, y, title_width + 4, 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            title,
        )
        cursor = x + title_width + 12.0
        if not legend:
            return
        painter.setFont(QFont(FONT_FAMILY_MONO, 7))
        small_metrics = QFontMetrics(painter.font())
        for text, color in legend:
            if cursor + 14 + small_metrics.horizontalAdvance(text) > rect.right() - 6:
                break
            painter.setPen(QPen(QColor(color), 1.5))
            painter.drawLine(
                QPointF(cursor, y + 7.0), QPointF(cursor + 9.0, y + 7.0)
            )
            cursor += 12.0
            painter.setPen(QColor(PALETTE["text_muted"]))
            painter.drawText(
                QRectF(cursor, y, small_metrics.horizontalAdvance(text) + 4, 14),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                text,
            )
            cursor += small_metrics.horizontalAdvance(text) + 10.0


    def _draw_time_axis(
        self,
        painter: QPainter,
        panels: list[tuple[str, QRectF]],
        first: int,
        last: int,
    ) -> None:
        rect = panels[-1][1]
        axis_y = rect.bottom()
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        ticks = max(3, min(8, int(rect.width() / 120)))
        indexes = sorted(
            {
                int(round(first + (last - first) * i / max(1, ticks - 1)))
                for i in range(ticks)
            }
        )
        n = len(self._bars)
        left, width = self._x_bounds(panels)
        span_ms = 0
        if 0 <= first <= last < n:
            span_ms = self._bars[last].open_time_ms - self._bars[first].open_time_ms
        tz = self._bundle.params.tz_offset_hours if self._bundle is not None else 0
        for index in indexes:
            if index < first or index > last:
                continue
            x = self._viewport.x_for_index(index, left, width, n)
            painter.setPen(QPen(QColor(PALETTE["border"]), 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, panels[0][1].top()), QPointF(x, axis_y))
            text = format_time(self._bars[index].open_time_ms, tz, span_ms)
            painter.setPen(QColor(PALETTE["text_muted"]))
            label_left = max(0.0, min(x - 46.0, self.width() - 92.0))
            painter.drawText(
                QRectF(label_left, axis_y + 4, 92, 16),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                text,
            )

    def _draw_crosshair(
        self,
        painter: QPainter,
        panels: list[tuple[str, QRectF]],
        first: int,
        last: int,
    ) -> None:
        index = self._viewport.hover_index
        if index is None or not (0 <= index < len(self._bars)):
            return
        if not (first <= index <= last):
            return
        n = len(self._bars)
        left, width = self._x_bounds(panels)
        x = self._viewport.x_for_index(index, left, width, n)
        top = panels[0][1].top()
        bottom = panels[-1][1].bottom()
        painter.setPen(QPen(QColor(_ZERO_COLOR), 1, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(x, top), QPointF(x, bottom))
        tz = self._bundle.params.tz_offset_hours if self._bundle is not None else 0
        text = format_datetime(self._bars[index].open_time_ms, tz)
        tag_w = 132.0
        tag = QRectF(x - tag_w / 2, bottom + 2, tag_w, 16)
        tag.moveLeft(max(left, min(tag.left(), self.width() - tag_w - 2)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PALETTE["text"]))
        painter.drawRoundedRect(tag, 3, 3)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor("#F8FAFC"))
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)



    # ==================== ПАНЕЛЬ PRICE ====================

    def _draw_price(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        highs = [self._bars[i].high for i in range(first, last + 1)]
        lows = [self._bars[i].low for i in range(first, last + 1)]
        bounds = self._y_bounds(highs + lows, pad_ratio=0.07)
        if bounds is None:
            self._draw_placeholder(painter, rect, "Нет данных цены", "Price")
            return
        low, high = bounds
        self._draw_frame(
            painter,
            rect,
            low,
            high,
            lambda v, step: _fmt_price(v, step),
        )
        self._draw_title_legend(painter, rect, "Price")
        n = len(self._bars)
        left, width = rect.left(), rect.width()
        painter.save()
        painter.setClipRect(rect)
        edge_first = max(0, first - 1)
        edge_last = min(n - 1, last + 1)
        if self._price_mode == "line":
            points: list[QPointF] = []
            for i in range(edge_first, edge_last + 1):
                bar = self._bars[i]
                x = self._viewport.x_for_index(i, left, width, n)
                y = self._value_to_y(bar.close, rect, low, high)
                points.append(QPointF(x, y))
            if len(points) >= 2:
                painter.setPen(QPen(QColor(PALETTE["accent"]), 1.6))
                painter.drawPolyline(QPolygonF(points))
        else:
            slot = self._viewport.slot_width(width, n)
            body_w = max(1.0, min(12.0, slot * 0.62))
            for i in range(edge_first, edge_last + 1):
                bar = self._bars[i]
                x = self._viewport.x_for_index(i, left, width, n)
                y_open = self._value_to_y(bar.open, rect, low, high)
                y_close = self._value_to_y(bar.close, rect, low, high)
                y_high = self._value_to_y(bar.high, rect, low, high)
                y_low = self._value_to_y(bar.low, rect, low, high)
                up = bar.close >= bar.open
                color = QColor(PALETTE["ok"] if up else PALETTE["err"])
                painter.setPen(QPen(color, 1))
                painter.drawLine(QPointF(x, y_high), QPointF(x, y_low))
                top = min(y_open, y_close)
                height = max(1.0, abs(y_close - y_open))
                body = QRectF(x - body_w / 2, top, body_w, height)
                fill = QColor(color)
                fill.setAlpha(230)
                painter.fillRect(body, fill)
                painter.setPen(QPen(color, 1))
                painter.drawRect(body)
        painter.restore()
        if first <= last and self._bars[last].is_live:
            bar = self._bars[last]
            progress = max(0, min(100, int(round(bar.live_progress * 100.0))))
            painter.setFont(QFont(FONT_FAMILY_MONO, 7, QFont.Weight.Bold))
            painter.setPen(QColor(PALETTE["text"]))
            painter.drawText(
                QRectF(rect.right() - 78, rect.top() + 3, 72, 14),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"LIVE {progress}%",
            )

    # ==================== ПАНЕЛЬ OI ====================

    def _draw_series_line(
        self,
        painter: QPainter,
        rect: QRectF,
        first: int,
        last: int,
        getter,
        low: float,
        high: float,
        color: str,
        width: float = 1.5,
        break_getter=None,
    ) -> None:
        n = len(self._bars)
        if n <= 0:
            return
        painter.save()
        painter.setClipRect(rect)
        points: list[QPointF] = []
        line_color = QColor(color)

        def flush() -> None:
            if len(points) >= 2:
                painter.setPen(QPen(line_color, width))
                painter.drawPolyline(QPolygonF(points))
            elif len(points) == 1:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(line_color)
                painter.drawEllipse(points[0], 2.2, 2.2)
                painter.setBrush(Qt.BrushStyle.NoBrush)
            points.clear()

        edge_first = max(0, first - 1)
        edge_last = min(n - 1, last + 1)
        for i in range(edge_first, edge_last + 1):
            if break_getter is not None and break_getter(i):
                flush()
            value = getter(i)
            if value is None or not _finite(value):
                flush()
                continue
            x = self._viewport.x_for_index(i, rect.left(), rect.width(), n)
            y = self._value_to_y(float(value), rect, low, high)
            points.append(QPointF(x, y))
        flush()
        painter.restore()

    def _draw_oi_zone(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        boundary = (
            self._bundle.oi_available_from_ms if self._bundle is not None else None
        )
        if boundary is None:
            return
        n = len(self._bars)
        idx = bisect.bisect_left(self._times, int(boundary))
        if idx <= first:
            return
        if idx >= n:
            x_boundary = rect.right() - 1.0
        else:
            slot = self._viewport.slot_width(rect.width(), n)
            x_boundary = (
                self._viewport.x_for_index(idx, rect.left(), rect.width(), n)
                - slot / 2.0
            )
        x_boundary = max(rect.left() + 1.0, min(rect.right() - 1.0, x_boundary))
        zone_width = x_boundary - rect.left()
        if zone_width <= 2.0:
            return
        fill = QColor(PALETTE["text_muted"])
        fill.setAlpha(16)
        painter.fillRect(
            QRectF(rect.left(), rect.top(), zone_width, rect.height()), fill
        )
        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1, Qt.PenStyle.DashLine))
        painter.drawLine(
            QPointF(x_boundary, rect.top()), QPointF(x_boundary, rect.bottom())
        )
        if zone_width > 64.0:
            painter.setFont(QFont(FONT_FAMILY_UI, 8))
            painter.setPen(QColor(PALETTE["text_muted"]))
            painter.drawText(
                QRectF(rect.left() + 6, rect.top() + 18, zone_width - 10, 14),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                "Нет истории OI (>30д)",
            )

    def _oi_value_getter(self, exchange: str | None):
        if exchange is None:
            return lambda i: self._bars[i].oi_total
        return lambda i: self._bars[i].oi_by_exchange.get(exchange)

    def _draw_oi(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        if self._bundle is None:
            return
        if self._oi_mode == "delta":
            self._draw_oi_delta(painter, rect, first, last)
        elif self._oi_show_exchanges:
            self._draw_oi_pct_lines(painter, rect, first, last)
        else:
            self._draw_oi_absolute(painter, rect, first, last)

    def _draw_oi_absolute(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        values = [
            float(self._bars[i].oi_total)
            for i in range(first, last + 1)
            if self._bars[i].oi_total is not None
        ]
        bounds = self._y_bounds(values, pad_ratio=0.07)
        if bounds is None:
            self._draw_placeholder(painter, rect, "OI недоступен", "OI")
            return
        low, high = bounds
        self._draw_frame(
            painter, rect, low, high, lambda v, step: fmt_oi(v, signed=False)
        )
        self._draw_title_legend(
            painter, rect, "OI", [("Aggregate", OI_AGGREGATE_COLOR)]
        )
        self._draw_oi_zone(painter, rect, first, last)
        self._draw_series_line(
            painter,
            rect,
            first,
            last,
            self._oi_value_getter(None),
            low,
            high,
            OI_AGGREGATE_COLOR,
            width=1.7,
        )


    def _draw_oi_pct_lines(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        """% изменения от первого валидного бара видимого окна (база 0%)."""
        active = list(self._bundle.oi_active_exchanges) if self._bundle else []
        definitions: list[tuple[str, str | None, str, float]] = [
            ("Aggregate", None, OI_AGGREGATE_COLOR, 2.0)
        ]
        for ex in active:
            definitions.append(
                (
                    EXCHANGE_SHORT.get(ex, ex),
                    ex,
                    EXCHANGE_COLORS.get(ex, PALETTE["text_muted"]),
                    1.25,
                )
            )

        transformed: list[tuple[str, object, str, float]] = []
        all_values: list[float] = []
        for label, exchange, color, width in definitions:
            source = self._oi_value_getter(exchange)
            base: float | None = None
            for i in range(first, last + 1):
                value = source(i)
                if value is not None and _finite(value) and float(value) > 0:
                    base = float(value)
                    break
            if base is None or base <= 0:
                continue

            def make_getter(src=source, base_value=base):
                def getter(i: int) -> float | None:
                    value = src(i)
                    if value is None or not _finite(value):
                        return None
                    return (float(value) / base_value - 1.0) * 100.0

                return getter

            getter = make_getter()
            series_values = [
                float(v)
                for i in range(first, last + 1)
                for v in (getter(i),)
                if v is not None
            ]
            if not series_values:
                continue
            all_values.extend(series_values)
            transformed.append((label, getter, color, width))

        bounds = self._y_bounds(all_values, include_zero=True, pad_ratio=0.09)
        if bounds is None or not transformed:
            self._draw_placeholder(painter, rect, "OI недоступен", "OI")
            return
        low, high = bounds
        self._draw_frame(
            painter,
            rect,
            low,
            high,
            lambda v, step: fmt_pct(v, 2),
            zero_line=True,
        )
        self._draw_title_legend(
            painter,
            rect,
            "OI Δ%",
            [(label, color) for label, _getter, color, _width in transformed],
        )
        self._draw_oi_zone(painter, rect, first, last)
        for _label, getter, color, width in transformed:
            self._draw_series_line(
                painter, rect, first, last, getter, low, high, color, width=width
            )


    def _draw_oi_delta(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        n = len(self._bars)

        def aggregate_delta(i: int) -> float | None:
            if i <= 0:
                return None
            cur = self._bars[i].oi_total
            prev = self._bars[i - 1].oi_total
            if cur is None or prev is None:
                return None
            return float(cur) - float(prev)

        def exchange_delta(exchange: str):
            def getter(i: int) -> float | None:
                if i <= 0:
                    return None
                cur = self._bars[i].oi_by_exchange.get(exchange)
                prev = self._bars[i - 1].oi_by_exchange.get(exchange)
                if cur is None or prev is None:
                    return None
                return float(cur) - float(prev)

            return getter

        active = list(self._bundle.oi_active_exchanges) if self._bundle else []
        exchange_getters: list[tuple[str, object, str]] = []
        if self._oi_show_exchanges:
            for ex in active:
                exchange_getters.append(
                    (
                        EXCHANGE_SHORT.get(ex, ex),
                        exchange_delta(ex),
                        EXCHANGE_COLORS.get(ex, PALETTE["text_muted"]),
                    )
                )

        values: list[float] = []
        for i in range(first, last + 1):
            value = aggregate_delta(i)
            if value is not None:
                values.append(value)
            for _label, getter, _color in exchange_getters:
                ex_value = getter(i)
                if ex_value is not None:
                    values.append(float(ex_value))

        bounds = self._y_bounds(values, include_zero=True, pad_ratio=0.10)
        if bounds is None:
            self._draw_placeholder(painter, rect, "OI недоступен", "OI")
            return
        low, high = bounds
        self._draw_frame(
            painter,
            rect,
            low,
            high,
            lambda v, step: fmt_oi(v, signed=True),
            zero_line=True,
        )
        legend = [("ΔOI", OI_AGGREGATE_COLOR)]
        legend.extend((label, color) for label, _get, color in exchange_getters)
        self._draw_title_legend(painter, rect, "OI Δ", legend)
        self._draw_oi_zone(painter, rect, first, last)

        slot = self._viewport.slot_width(rect.width(), n)
        bar_w = max(2.0, min(10.0, slot * 0.62))
        zero_y = self._value_to_y(0.0, rect, low, high)
        painter.save()
        painter.setClipRect(rect)
        for i in range(first, last + 1):
            value = aggregate_delta(i)
            if value is None:
                continue
            x = self._viewport.x_for_index(i, rect.left(), rect.width(), n)
            y = self._value_to_y(value, rect, low, high)
            color = QColor(PALETTE["ok"] if value >= 0 else PALETTE["err"])
            color.setAlpha(205)
            painter.fillRect(
                QRectF(
                    x - bar_w / 2,
                    min(y, zero_y),
                    bar_w,
                    max(1.0, abs(y - zero_y)),
                ),
                color,
            )
        painter.restore()

        for _label, getter, color in exchange_getters:
            self._draw_series_line(
                painter, rect, first, last, getter, low, high, color, width=1.1
            )


    # ==================== ПАНЕЛИ CVD ====================

    def _draw_cvd(
        self,
        painter: QPainter,
        rect: QRectF,
        first: int,
        last: int,
        key: str,
    ) -> None:
        if key == "spot_cvd":
            title = "Spot CVD (USDT)"
            color = SPOT_CVD_COLOR

            def getter(i: int) -> float | None:
                return self._bars[i].spot_cvd_usd

            def break_getter(i: int) -> bool:
                return bool(self._bars[i].spot_cvd_break_before)

        else:
            title = "Futures CVD (USDT)"
            color = FUT_CVD_COLOR

            def getter(i: int) -> float | None:
                return self._bars[i].fut_cvd_usd

            def break_getter(i: int) -> bool:
                return bool(self._bars[i].fut_cvd_break_before)

        values = [
            float(value)
            for i in range(first, last + 1)
            for value in (getter(i),)
            if value is not None
        ]
        bounds = self._y_bounds(values, pad_ratio=0.07)
        if bounds is None:
            if key == "spot_cvd" and (
                self._bundle is None or not self._bundle.spot_available
            ):
                message = "Binance Spot: спот-пара не найдена"
            else:
                message = f"Нет данных {title.split(' (')[0]}"
            self._draw_placeholder(painter, rect, message, title)
            return
        low, high = bounds
        self._draw_frame(
            painter,
            rect,
            low,
            high,
            lambda v, step: fmt_usd(v, signed=True),
            zero_line=True,
        )
        self._draw_title_legend(painter, rect, title)

        if (
            self._bundle is not None
            and str(self._bundle.params.cvd_mode).lower() == "utc"
        ):
            painter.save()
            painter.setClipRect(rect)
            painter.setPen(
                QPen(QColor(_UTC_MARK_COLOR), 1, Qt.PenStyle.DashLine)
            )
            n = len(self._bars)
            for i in range(max(1, first), min(last, n - 1) + 1):
                if break_getter(i):
                    x = self._viewport.x_for_index(
                        i, rect.left(), rect.width(), n
                    )
                    painter.drawLine(
                        QPointF(x, rect.top()), QPointF(x, rect.bottom())
                    )
            painter.restore()

        self._draw_series_line(
            painter,
            rect,
            first,
            last,
            getter,
            low,
            high,
            color,
            width=1.65,
            break_getter=break_getter,
        )


    # ==================== ПАНЕЛЬ FUNDING ====================

    def _draw_funding(
        self, painter: QPainter, rect: QRectF, first: int, last: int
    ) -> None:
        bundle = self._bundle
        events = list(bundle.funding_events) if bundle is not None else []
        if not events:
            message = (
                "История фандинга пуста"
                if bundle is not None and bundle.live_funding_rate_pct is not None
                else "Funding недоступен"
            )
            self._draw_placeholder(painter, rect, message, "Funding Rate")
            return

        step_ms = bundle.step_ms if bundle is not None else 1
        t_start = self._bars[first].open_time_ms
        t_end = self._bars[last].open_time_ms + step_ms
        event_times = [event.funding_time_ms for event in events]
        prev_idx = bisect.bisect_right(event_times, t_start) - 1
        prev_event = events[prev_idx] if prev_idx >= 0 else None
        vis_start = bisect.bisect_right(event_times, t_start)
        vis_end = bisect.bisect_right(event_times, t_end)
        visible_events = events[vis_start:vis_end]

        segments: list[tuple[int, int, float]] = []
        transitions: list[tuple[int, float, float]] = []
        markers: list[tuple[int, float]] = []
        if prev_event is not None:
            cur_ts = t_start
            cur_val = prev_event.rate_pct
            for event in visible_events:
                segments.append((cur_ts, event.funding_time_ms, cur_val))
                transitions.append(
                    (event.funding_time_ms, cur_val, event.rate_pct)
                )
                markers.append((event.funding_time_ms, event.rate_pct))
                cur_ts = event.funding_time_ms
                cur_val = event.rate_pct
            segments.append((cur_ts, t_end, cur_val))
        else:
            if not visible_events:
                self._draw_placeholder(
                    painter, rect, "Нет событий funding в окне", "Funding Rate"
                )
                return
            first_event = visible_events[0]
            cur_ts = first_event.funding_time_ms
            cur_val = first_event.rate_pct
            markers.append((cur_ts, cur_val))
            for event in visible_events[1:]:
                segments.append((cur_ts, event.funding_time_ms, cur_val))
                transitions.append(
                    (event.funding_time_ms, cur_val, event.rate_pct)
                )
                markers.append((event.funding_time_ms, event.rate_pct))
                cur_ts = event.funding_time_ms
                cur_val = event.rate_pct
            segments.append((cur_ts, t_end, cur_val))

        values = [0.0]
        values.extend(segment[2] for segment in segments)
        values.extend(point[1] for point in markers)
        values.extend(item[2] for item in transitions)
        bounds = self._y_bounds(
            values, include_zero=True, pad_ratio=0.16, min_span=0.002
        )
        if bounds is None:
            self._draw_placeholder(painter, rect, "Funding недоступен", "Funding Rate")
            return
        low, high = bounds
        self._draw_frame(
            painter,
            rect,
            low,
            high,
            lambda v, step: fmt_pct(v, 4, signed=False),
            zero_line=True,
        )
        legend: list[tuple[str, str]] = []
        if bundle is not None and bundle.live_funding_rate_pct is not None:
            live = float(bundle.live_funding_rate_pct)
            legend.append(
                (
                    "Live " + fmt_rate(live),
                    FUNDING_POSITIVE if live >= 0 else FUNDING_NEGATIVE,
                )
            )
        if bundle is not None and bundle.next_funding_time_ms:
            legend.append(
                (
                    "next " + format_utc_time(bundle.next_funding_time_ms),
                    PALETTE["text_muted"],
                )
            )
        self._draw_title_legend(painter, rect, "Funding Rate", legend)


        zero_y = self._value_to_y(0.0, rect, low, high)
        painter.setFont(QFont(FONT_FAMILY_MONO, 7))
        painter.setPen(QColor(PALETTE["text_muted"]))
        painter.drawText(
            QRectF(rect.right() - 58, zero_y - 14, 54, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            "0.000%",
        )

        left, width = rect.left(), rect.width()
        painter.save()
        painter.setClipRect(rect)
        last_segment_index = len(segments) - 1
        for index, (t1, t2, value) in enumerate(segments):
            if prev_event is not None and index == 0:
                x1 = left
            else:
                x1 = self._x_for_time(t1, left, width)
            if index == last_segment_index:
                x2 = rect.right()
            else:
                x2 = self._x_for_time(t2, left, width)
            if x2 < left or x1 > rect.right():
                continue
            x1c = max(left, min(rect.right(), x1))
            x2c = max(left, min(rect.right(), x2))
            if x2c <= x1c:
                continue
            y = self._value_to_y(value, rect, low, high)
            color = QColor(FUNDING_POSITIVE if value >= 0 else FUNDING_NEGATIVE)
            painter.setPen(QPen(color, 1.6))
            painter.drawLine(QPointF(x1c, y), QPointF(x2c, y))
        for ts, value_from, value_to in transitions:
            x = self._x_for_time(ts, left, width)
            if x < left or x > rect.right():
                continue
            y1 = self._value_to_y(value_from, rect, low, high)
            y2 = self._value_to_y(value_to, rect, low, high)
            color = QColor(FUNDING_POSITIVE if value_to >= 0 else FUNDING_NEGATIVE)
            painter.setPen(QPen(color, 1.2))
            painter.drawLine(QPointF(x, y1), QPointF(x, y2))
        painter.setPen(Qt.PenStyle.NoPen)
        for ts, rate in markers:
            x = self._x_for_time(ts, left, width)
            if x < left or x > rect.right():
                continue
            y = self._value_to_y(rate, rect, low, high)
            painter.setBrush(
                QColor(FUNDING_POSITIVE if rate >= 0 else FUNDING_NEGATIVE)
            )
            painter.drawEllipse(QPointF(x, y), 2.3, 2.3)
        painter.restore()
        painter.setBrush(Qt.BrushStyle.NoBrush)


    # ==================== ТУЛТИП ====================

    def _funding_rate_asof(self, ts_ms: int) -> float | None:
        if self._bundle is None or not self._bundle.funding_events:
            return None
        events = self._bundle.funding_events
        times = [event.funding_time_ms for event in events]
        idx = bisect.bisect_right(times, ts_ms) - 1
        if idx < 0:
            return None
        return events[idx].rate_pct

    def _tooltip_html(self, bar: DashboardBar) -> str:
        bundle = self._bundle
        base = bundle.base_asset if bundle is not None else ""
        tz = bundle.params.tz_offset_hours if bundle is not None else 0
        tf = bundle.timeframe if bundle is not None else ""
        header = (
            f'<b style="color:#F8FAFC;">'
            f"{format_datetime(bar.open_time_ms, tz)}</b> "
            f'<span style="color:#94A3B8;">{tf}</span>'
        )
        if bar.is_live:
            progress = max(0, min(100, int(round(bar.live_progress * 100.0))))
            header += f' <span style="color:#FBBF24;">LIVE {progress}%</span>'
        rows = [header]
        rows.append(
            "O: "
            + _fmt_num(bar.open, 4, signed=False)
            + " · H: "
            + _fmt_num(bar.high, 4, signed=False)
            + " · L: "
            + _fmt_num(bar.low, 4, signed=False)
            + " · C: "
            + _fmt_num(bar.close, 4, signed=False)
        )
        rows.append(
            f'<span style="color:#94A3B8;">Объём: '
            f"{fmt_usd(bar.quote_volume, signed=False)}</span>"
        )
        rows.append(
            f"Futures delta: <b>{fmt_usd(bar.fut_delta_usd)}</b>"
        )
        if bar.spot_delta_usd is not None:
            rows.append(f"Spot delta: <b>{fmt_usd(bar.spot_delta_usd)}</b>")
        else:
            rows.append('<span style="color:#94A3B8;">Spot: недоступен</span>')
        rows.append(
            f"Futures CVD: <b>{fmt_usd(bar.fut_cvd_usd)}</b> · "
            f"Spot CVD: <b>{fmt_usd(bar.spot_cvd_usd)}</b>"
        )
        if bar.oi_total is not None:
            rows.append(f"OI: <b>{fmt_oi(bar.oi_total)} {base}</b>".strip())
            parts: list[str] = []
            for ex, value in bar.oi_by_exchange.items():
                if value is None:
                    continue
                short = EXCHANGE_SHORT.get(ex, ex)
                parts.append(f"{short} {fmt_oi(value)}")
            if parts:
                rows.append(
                    f'<span style="color:#94A3B8;">{" · ".join(parts)}</span>'
                )
        else:
            boundary = (
                bundle.oi_available_from_ms if bundle is not None else None
            )
            if boundary is not None and bar.open_time_ms < boundary:
                rows.append(
                    '<span style="color:#94A3B8;">OI: нет истории (>30д)</span>'
                )
            else:
                rows.append('<span style="color:#94A3B8;">OI: —</span>')
        funding = self._funding_rate_asof(bar.open_time_ms)
        rows.append(
            f'<span style="color:#94A3B8;">Фандинг: '
            f"{fmt_rate(funding) if funding is not None else '—'}</span>"
        )
        return "<br>".join(rows)

    def _update_tooltip(self) -> None:
        index = self._viewport.hover_index
        if index is None or not (0 <= index < len(self._bars)):
            self._tooltip.hide()
            return
        bar = self._bars[index]
        self._tooltip_label.setMaximumWidth(max(240, min(360, self.width() - 40)))
        self._tooltip_label.setText(self._tooltip_html(bar))
        self._tooltip.adjustSize()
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

    def _panel_at(self, pos: QPointF):
        for _key, rect in self._panel_rects():
            if rect.contains(pos):
                return rect
        return None

    def _update_hover_from_pos(self, pos: QPointF) -> None:
        panels = self._panel_rects()
        if not panels or not self._bars:
            self._viewport.hover_index = None
            self._hover_pos = None
            self._tooltip.hide()
            return
        rect = self._panel_at(pos)
        if rect is None:
            self._viewport.hover_index = None
            self._hover_pos = None
            self._tooltip.hide()
            self.update()
            return
        left, width = self._x_bounds(panels)
        index = self._viewport.index_at_x(
            pos.x(), left, width, len(self._bars)
        )
        self._viewport.hover_index = index
        self._hover_pos = pos
        self._update_tooltip()
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt API
        if not self._bars:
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
        self._viewport.zoom(factor, fraction, len(self._bars))
        self._update_hover_from_pos(event.position())
        self.update()
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._bars:
            if self._panel_at(event.position()) is not None:
                self._panning = True
                self._pan_start_x = event.position().x()
                self._pan_anchor = self._viewport.anchor_from_end
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self._tooltip.hide()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if self._panning:
            panels = self._panel_rects()
            if panels:
                left, width = self._x_bounds(panels)
                slot = self._viewport.slot_width(width, len(self._bars))
                if slot > 0:
                    delta_bars = (event.position().x() - self._pan_start_x) / slot
                    self._viewport.anchor_from_end = self._pan_anchor + delta_bars
                    self._viewport.clamp(len(self._bars))
            self._tooltip.hide()
            self.update()
            event.accept()
            return
        self._update_hover_from_pos(event.position())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if self._panning and event.button() == Qt.MouseButton.LeftButton:
            self._panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._viewport.hover_index = None
        self._hover_pos = None
        self._panning = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._tooltip.hide()
        self.update()
        super().leaveEvent(event)

