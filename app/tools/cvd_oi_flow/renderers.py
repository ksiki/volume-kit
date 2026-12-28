"""Отрисовка панелей CVD & OI Flow через QPainter (функции над RenderContext)."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPolygonF

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.labels import (
    EXCHANGE_COLORS,
    EXCHANGE_SHORT,
    FUNDING_NEGATIVE,
    FUNDING_POSITIVE,
    FUT_CVD_COLOR,
    OI_AGGREGATE_COLOR,
    PANEL_WEIGHTS,
    SPOT_CVD_COLOR,
    fmt_oi,
    fmt_pct,
    fmt_rate,
    fmt_usd,
    format_datetime,
    format_time,
    format_utc_time,
)
from app.tools.cvd_oi_flow.lod import (
    decimate_candles,
    decimate_funding,
    decimate_histogram,
    decimate_line_m4,
    funding_step_arrays,
    funding_visible_slice,
    should_decimate,
    x_coords,
)
from app.tools.cvd_oi_flow.paint_cache import PaintStyles
from app.tools.cvd_oi_flow.scaling import (
    PanelScale,
    fmt_price,
    nice_step,
    times_to_x_float,
    value_to_y,
    values_to_y,
    y_bounds_np,
)
from app.ui.theme import PALETTE

log = logging.getLogger(__name__)

MARGIN_LEFT = 10.0
MARGIN_RIGHT = 84.0
MARGIN_TOP = 10.0
MARGIN_BOTTOM = 26.0
PANEL_GAP = 6.0


def compute_panel_rects(
    width: float, height: float, keys: list[str]
) -> list[tuple[str, QRectF]]:
    if not keys:
        return []
    left = MARGIN_LEFT
    right = max(left + 40.0, float(width) - MARGIN_RIGHT)
    rect_width = right - left
    top = MARGIN_TOP
    bottom = max(top + 20.0, float(height) - MARGIN_BOTTOM)
    available = bottom - top
    if rect_width <= 20.0 or available <= 20.0:
        return []
    total_gap = PANEL_GAP * (len(keys) - 1)
    usable = max(10.0, available - total_gap)
    total_weight = sum(PANEL_WEIGHTS.get(key, 0.15) for key in keys) or 1.0
    rects: list[tuple[str, QRectF]] = []
    cursor = top
    for index, key in enumerate(keys):
        weight = PANEL_WEIGHTS.get(key, 0.15)
        height_i = usable * weight / total_weight
        if index == len(keys) - 1:
            height_i = max(10.0, bottom - cursor)
        rects.append((key, QRectF(left, cursor, rect_width, height_i)))
        cursor += height_i + PANEL_GAP
    return rects


@dataclass
class RenderContext:
    data: ChartData
    bundle: DashboardBundle
    panels: list[tuple[str, QRectF]]
    visible_keys: list[str]
    price_mode: str
    oi_mode: str
    oi_show_exchanges: bool
    styles: PaintStyles
    scales: dict[str, PanelScale]
    first: int
    last: int
    n: int
    start: float
    slot: float
    left: float
    width: float
    edge_first: int
    edge_last: int
    visible_count: float
    widget_width: int
    widget_height: int
    header_provider: object | None = None
    resolved_ranges: dict[str, tuple[float, float]] = field(
        default_factory=dict
    )

    @property
    def is_decimated(self) -> bool:
        return should_decimate(self.visible_count, self.width)

    def x_of(self, index: int) -> float:
        return self.left + (float(index) - self.start + 0.5) * self.slot

    def xs_of(self, indices) -> np.ndarray:
        return x_coords(indices, self.start, self.slot, self.left)

    def scale_for(self, key: str) -> PanelScale:
        return self.scales.get(key) or PanelScale()

    def resolve_range(
        self, key: str, bounds: tuple[float, float] | None
    ) -> tuple[float, float] | None:
        if bounds is None:
            self.resolved_ranges.pop(key, None)
            return None
        resolved = self.scale_for(key).resolve(bounds)
        if resolved is None:
            self.resolved_ranges.pop(key, None)
            return None
        result = (float(resolved[0]), float(resolved[1]))
        self.resolved_ranges[key] = result
        return result


def _resolve_legend(ctx: RenderContext, panel_key: str, default):
    provider = ctx.header_provider
    if provider is None:
        return default
    try:
        override = provider(ctx, panel_key)  # type: ignore[operator]
    except Exception:
        log.exception("Ошибка header_provider CVD & OI Flow")
        return default
    return override if override is not None else default


def draw_placeholder(
    painter: QPainter,
    rect: QRectF,
    message: str,
    title: str,
    styles: PaintStyles,
) -> None:
    painter.save()
    painter.fillRect(rect, styles.surface_color)
    painter.setPen(styles.frame_pen)
    painter.setBrush(styles.no_brush)
    painter.drawRect(rect)
    if title:
        painter.setFont(styles.mono8_bold)
        painter.setPen(styles.text_secondary_color)
        painter.drawText(
            QRectF(rect.left() + 6, rect.top() + 3, rect.width() - 12, 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            title,
        )
    painter.setFont(styles.ui10)
    painter.setPen(styles.text_muted_color)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, message)
    painter.restore()


def draw_frame(
    painter: QPainter,
    rect: QRectF,
    low: float,
    high: float,
    formatter,
    styles: PaintStyles,
    *,
    zero_line: bool = False,
) -> None:
    painter.save()
    painter.fillRect(rect, styles.surface_color)
    step = nice_step(high - low, 5)
    start = math.floor(low / step) * step
    painter.setFont(styles.mono8)
    value = start
    guard = 0
    while value <= high + step * 0.5 and guard < 64:
        guard += 1
        if low <= value <= high:
            y = value_to_y(value, rect, low, high)
            painter.setPen(styles.grid_pen)
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.setPen(styles.text_muted_color)
            painter.drawText(
                QRectF(rect.right() + 6, y - 8, MARGIN_RIGHT - 10, 16),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                formatter(value, step),
            )
        value += step
    if zero_line and low <= 0 <= high:
        y0 = value_to_y(0.0, rect, low, high)
        painter.setPen(styles.zero_pen)
        painter.drawLine(
            QPointF(rect.left(), y0), QPointF(rect.right(), y0)
        )
    painter.setPen(styles.frame_pen)
    painter.setBrush(styles.no_brush)
    painter.drawRect(rect)
    painter.restore()


def draw_title_legend(
    painter: QPainter,
    rect: QRectF,
    title: str,
    legend: list[tuple[str, str]] | None,
    styles: PaintStyles,
) -> None:
    painter.save()
    painter.setFont(styles.mono8_bold)
    painter.setPen(styles.text_secondary_color)
    metrics = styles.metrics_mono8_bold
    x = rect.left() + 6.0
    y = rect.top() + 4.0
    title_width = metrics.horizontalAdvance(title)
    painter.drawText(
        QRectF(x, y, title_width + 4, 14),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        title,
    )
    cursor = x + title_width + 12.0
    if not legend:
        painter.restore()
        return
    painter.setFont(styles.mono7)
    small = styles.metrics_mono7
    for text, color in legend:
        text_w = small.horizontalAdvance(text)
        if cursor + 14 + text_w > rect.right() - 6:
            break
        painter.setPen(styles.pen(color, 1.5))
        painter.drawLine(
            QPointF(cursor, y + 7.0), QPointF(cursor + 9.0, y + 7.0)
        )
        cursor += 12.0
        painter.setPen(styles.text_muted_color)
        painter.drawText(
            QRectF(cursor, y, text_w + 4, 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            text,
        )
        cursor += text_w + 10.0
    painter.restore()


def draw_time_axis(painter: QPainter, ctx: RenderContext) -> None:
    panels = ctx.panels
    rect = panels[-1][1]
    axis_y = rect.bottom()
    data = ctx.data
    styles = ctx.styles
    painter.save()
    painter.setFont(styles.mono8)
    ticks = max(3, min(8, int(rect.width() / 120)))
    first, last, n = ctx.first, ctx.last, ctx.n
    indexes = sorted(
        {
            round(first + (last - first) * i / max(1, ticks - 1))
            for i in range(ticks)
        }
    )
    span_ms = 0
    if 0 <= first <= last < n:
        span_ms = int(data.times_ms[last]) - int(data.times_ms[first])
    tz = ctx.bundle.params.tz_offset_hours
    top = panels[0][1].top()
    for index in indexes:
        if index < first or index > last:
            continue
        x = ctx.x_of(index)
        painter.setPen(styles.axis_grid_pen)
        painter.drawLine(QPointF(x, top), QPointF(x, axis_y))
        text = format_time(int(data.times_ms[index]), tz, span_ms)
        painter.setPen(styles.text_muted_color)
        label_left = max(0.0, min(x - 46.0, ctx.widget_width - 92.0))
        painter.drawText(
            QRectF(label_left, axis_y + 4, 92, 16),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            text,
        )
    painter.restore()


def draw_crosshair(
    painter: QPainter, ctx: RenderContext, hover_index: int | None
) -> None:
    if hover_index is None or not (0 <= hover_index < ctx.n):
        return
    if not (ctx.first <= hover_index <= ctx.last):
        return
    data = ctx.data
    styles = ctx.styles
    panels = ctx.panels
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    x = ctx.x_of(hover_index)
    top = panels[0][1].top()
    bottom = panels[-1][1].bottom()
    painter.setPen(styles.crosshair_pen)
    painter.drawLine(QPointF(x, top), QPointF(x, bottom))
    tz = ctx.bundle.params.tz_offset_hours
    text = format_datetime(int(data.times_ms[hover_index]), tz)
    tag_w = 132.0
    tag = QRectF(x - tag_w / 2, bottom + 2, tag_w, 16)
    tag.moveLeft(
        max(ctx.left, min(tag.left(), ctx.widget_width - tag_w - 2))
    )
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(styles.tag_brush)
    painter.drawRoundedRect(tag, 3, 3)
    painter.setBrush(styles.no_brush)
    painter.setPen(styles.tag_text_color)
    painter.setFont(styles.mono8)
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)
    painter.restore()


def draw_series_line(
    painter: QPainter,
    ctx: RenderContext,
    rect: QRectF,
    values: np.ndarray,
    low: float,
    high: float,
    color: str,
    width: float = 1.5,
    breaks: np.ndarray | None = None,
) -> None:
    if ctx.n <= 0:
        return
    styles = ctx.styles
    idx = np.arange(ctx.edge_first, ctx.edge_last + 1, dtype=np.int64)
    if idx.size == 0:
        return
    xs = ctx.xs_of(idx)
    ys_vals = np.asarray(values, dtype=np.float64)[idx]
    br = None
    if breaks is not None:
        br_arr = np.asarray(breaks, dtype=bool)
        if br_arr.size == ctx.n:
            br = br_arr[idx]
    lod = decimate_line_m4(xs, ys_vals, br)
    line_color = styles.qcolor(color)
    pen = styles.pen(color, width)
    top, height = rect.top(), rect.height()
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if lod.segments:
        painter.setPen(pen)
        for seg_x, seg_y in lod.segments:
            y_px = values_to_y(seg_y, top, height, low, high)
            poly = QPolygonF(
                [
                    QPointF(float(px), float(py))
                    for px, py in zip(seg_x, y_px)
                ]
            )
            painter.drawPolyline(poly)
    if lod.single_points:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(line_color)
        for px, value in lod.single_points:
            y = value_to_y(value, rect, low, high)
            painter.drawEllipse(QPointF(float(px), y), 2.2, 2.2)
        painter.setBrush(styles.no_brush)
    painter.restore()


def _paint_candle(
    painter: QPainter,
    x: float,
    y_open: float,
    y_close: float,
    y_high: float,
    y_low: float,
    up: bool,
    body_w: float,
    styles: PaintStyles,
) -> None:
    pen = styles.candle_up_pen if up else styles.candle_down_pen
    fill = styles.candle_up_fill if up else styles.candle_down_fill
    painter.setPen(pen)
    painter.setBrush(styles.no_brush)
    painter.drawLine(QPointF(x, y_high), QPointF(x, y_low))
    top = min(y_open, y_close)
    body_h = max(1.0, abs(y_close - y_open))
    body = QRectF(x - body_w / 2.0, top, body_w, body_h)
    painter.fillRect(body, fill)
    painter.setPen(pen)
    painter.drawRect(body)


def draw_price(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    highs = data.high[first:last + 1]
    lows = data.low[first:last + 1]
    bounds = y_bounds_np(np.concatenate((highs, lows)), pad_ratio=0.07)
    if bounds is None:
        draw_placeholder(painter, rect, "Нет данных цены", "Price", styles)
        return
    bounds = ctx.resolve_range("price", bounds)
    if bounds is None:
        draw_placeholder(painter, rect, "Нет данных цены", "Price", styles)
        return
    low, high = bounds
    draw_frame(
        painter, rect, low, high, lambda v, step: fmt_price(v, step), styles
    )
    draw_title_legend(
        painter, rect, "Price", _resolve_legend(ctx, "price", None), styles
    )
    idx = np.arange(ctx.edge_first, ctx.edge_last + 1, dtype=np.int64)
    xs = ctx.xs_of(idx)
    opens = data.open[idx]
    highs_v = data.high[idx]
    lows_v = data.low[idx]
    closes = data.close[idx]
    top, height = rect.top(), rect.height()
    painter.save()
    painter.setClipRect(rect)
    if ctx.price_mode == "line":
        lod = decimate_line_m4(xs, closes, None)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(styles.price_line_pen)
        for seg_x, seg_y in lod.segments:
            y_px = values_to_y(seg_y, top, height, low, high)
            painter.drawPolyline(
                QPolygonF(
                    [
                        QPointF(float(px), float(py))
                        for px, py in zip(seg_x, y_px)
                    ]
                )
            )
    else:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if ctx.is_decimated:
            lod_c = decimate_candles(xs, opens, highs_v, lows_v, closes)
            y_open = values_to_y(lod_c.open, top, height, low, high)
            y_close = values_to_y(lod_c.close, top, height, low, high)
            y_high = values_to_y(lod_c.high, top, height, low, high)
            y_low = values_to_y(lod_c.low, top, height, low, high)
            for j in range(lod_c.cols.size):
                _paint_candle(
                    painter,
                    float(lod_c.cols[j]) + 0.5,
                    float(y_open[j]),
                    float(y_close[j]),
                    float(y_high[j]),
                    float(y_low[j]),
                    bool(lod_c.up[j]),
                    1.0,
                    styles,
                )
        else:
            body_w = max(1.0, min(12.0, ctx.slot * 0.62))
            y_open = values_to_y(opens, top, height, low, high)
            y_close = values_to_y(closes, top, height, low, high)
            y_high = values_to_y(highs_v, top, height, low, high)
            y_low = values_to_y(lows_v, top, height, low, high)
            for j in range(idx.size):
                up = bool(closes[j] >= opens[j])
                _paint_candle(
                    painter,
                    float(xs[j]),
                    float(y_open[j]),
                    float(y_close[j]),
                    float(y_high[j]),
                    float(y_low[j]),
                    up,
                    body_w,
                    styles,
                )
    painter.restore()
    if data.live_index is not None and data.live_index == last:
        progress = max(0, min(100, round(data.live_progress * 100.0)))
        painter.save()
        painter.setFont(styles.mono7_bold)
        painter.setPen(styles.text_color)
        painter.drawText(
            QRectF(rect.right() - 78, rect.top() + 3, 72, 14),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            f"LIVE {progress}%",
        )
        painter.restore()


def draw_oi_zone(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    boundary = ctx.bundle.oi_available_from_ms
    if boundary is None:
        return
    data = ctx.data
    styles = ctx.styles
    idx = int(np.searchsorted(data.times_ms, int(boundary), side="left"))
    if idx <= ctx.first:
        return
    if idx >= ctx.n:
        x_boundary = rect.right() - 1.0
    else:
        x_boundary = ctx.x_of(idx) - ctx.slot / 2.0
    x_boundary = max(rect.left() + 1.0, min(rect.right() - 1.0, x_boundary))
    zone_width = x_boundary - rect.left()
    if zone_width <= 2.0:
        return
    painter.save()
    painter.fillRect(
        QRectF(rect.left(), rect.top(), zone_width, rect.height()),
        styles.zone_fill,
    )
    painter.setPen(styles.zone_border_pen)
    painter.setBrush(styles.no_brush)
    painter.drawLine(
        QPointF(x_boundary, rect.top()), QPointF(x_boundary, rect.bottom())
    )
    if zone_width > 64.0:
        painter.setFont(styles.ui8)
        painter.setPen(styles.text_muted_color)
        painter.drawText(
            QRectF(rect.left() + 6, rect.top() + 18, zone_width - 10, 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "Нет истории OI (>30д)",
        )
    painter.restore()


def draw_oi(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    if ctx.bundle is None:
        return
    if ctx.oi_mode == "delta":
        draw_oi_delta(painter, ctx, rect)
    elif ctx.oi_show_exchanges:
        draw_oi_pct_lines(painter, ctx, rect)
    else:
        draw_oi_absolute(painter, ctx, rect)


def draw_oi_absolute(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    window = data.oi_total[first:last + 1]
    bounds = y_bounds_np(window, pad_ratio=0.07)
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_oi(v, signed=False),
        styles,
    )
    draw_title_legend(
        painter,
        rect,
        "OI",
        _resolve_legend(ctx, "oi", [("Aggregate", OI_AGGREGATE_COLOR)]),
        styles,
    )
    draw_oi_zone(painter, ctx, rect)
    draw_series_line(
        painter,
        ctx,
        rect,
        data.oi_total,
        low,
        high,
        OI_AGGREGATE_COLOR,
        width=1.7,
    )


def draw_oi_pct_lines(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    """% изменения от первого валидного бара видимого окна (база 0%)."""
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    active = list(ctx.bundle.oi_active_exchanges) if ctx.bundle else []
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
    transformed: list[tuple[str, np.ndarray, str, float]] = []
    collected: list[np.ndarray] = []
    for label, exchange, color, width in definitions:
        source = data.oi_series(exchange)
        window = source[first:last + 1]
        if window.size == 0:
            continue
        positive = np.isfinite(window) & (window > 0.0)
        if not positive.any():
            continue
        base = float(window[int(np.argmax(positive))])
        if base <= 0.0:
            continue
        full = np.full(data.n, np.nan, dtype=np.float64)
        finite_mask = np.isfinite(source)
        full[finite_mask] = (source[finite_mask] / base - 1.0) * 100.0
        series_values = full[first:last + 1]
        series_values = series_values[np.isfinite(series_values)]
        if series_values.size == 0:
            continue
        collected.append(series_values)
        transformed.append((label, full, color, width))
    if not collected:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    bounds = y_bounds_np(
        np.concatenate(collected), include_zero=True, pad_ratio=0.09
    )
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_pct(v, 2),
        styles,
        zero_line=True,
    )
    default_legend = [
        (label, color) for label, _arr, color, _w in transformed
    ]
    draw_title_legend(
        painter,
        rect,
        "OI Δ%",
        _resolve_legend(ctx, "oi", default_legend),
        styles,
    )
    draw_oi_zone(painter, ctx, rect)
    for _label, full, color, width in transformed:
        draw_series_line(
            painter, ctx, rect, full, low, high, color, width=width
        )


def _delta_array(arr: np.ndarray) -> np.ndarray:
    n = arr.size
    out = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        with np.errstate(invalid="ignore"):
            out[1:] = arr[1:] - arr[:-1]
    return out


def draw_oi_delta(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    active = list(ctx.bundle.oi_active_exchanges) if ctx.bundle else []
    exchange_series: list[tuple[str, np.ndarray, str]] = []
    if ctx.oi_show_exchanges:
        for ex in active:
            arr = data.oi_by_exchange.get(ex)
            if arr is None:
                continue
            exchange_series.append(
                (
                    EXCHANGE_SHORT.get(ex, ex),
                    _delta_array(arr),
                    EXCHANGE_COLORS.get(ex, PALETTE["text_muted"]),
                )
            )
    collected: list[np.ndarray] = []
    agg_window = data.oi_delta[first:last + 1]
    agg_finite = agg_window[np.isfinite(agg_window)]
    if agg_finite.size:
        collected.append(agg_finite)
    for _label, delta, _color in exchange_series:
        part = delta[first:last + 1]
        part = part[np.isfinite(part)]
        if part.size:
            collected.append(part)
    values = (
        np.concatenate(collected)
        if collected
        else np.empty(0, dtype=np.float64)
    )
    bounds = y_bounds_np(values, include_zero=True, pad_ratio=0.10)
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        draw_placeholder(painter, rect, "OI недоступен", "OI", styles)
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_oi(v, signed=True),
        styles,
        zero_line=True,
    )
    legend = [("ΔOI", OI_AGGREGATE_COLOR)]
    legend.extend((label, color) for label, _d, color in exchange_series)
    draw_title_legend(
        painter, rect, "OI Δ", _resolve_legend(ctx, "oi", legend), styles
    )
    draw_oi_zone(painter, ctx, rect)
    zero_y = value_to_y(0.0, rect, low, high)
    top, height = rect.top(), rect.height()
    idx = np.arange(first, last + 1, dtype=np.int64)
    xs = ctx.xs_of(idx)
    vals = data.oi_delta[idx]
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    if ctx.is_decimated:
        lod = decimate_histogram(xs, vals)
        if lod.cols.size:
            y_up = values_to_y(lod.up, top, height, low, high)
            y_down = values_to_y(lod.down, top, height, low, high)
            for j in range(lod.cols.size):
                x0 = float(lod.cols[j])
                if lod.up[j] > 0.0:
                    bar_h = max(1.0, zero_y - float(y_up[j]))
                    painter.fillRect(
                        QRectF(x0, zero_y - bar_h, 1.0, bar_h),
                        styles.hist_up_fill,
                    )
                if lod.down[j] < 0.0:
                    bar_h = max(1.0, float(y_down[j]) - zero_y)
                    painter.fillRect(
                        QRectF(x0, zero_y, 1.0, bar_h),
                        styles.hist_down_fill,
                    )
    else:
        bar_w = max(2.0, min(10.0, ctx.slot * 0.62))
        finite = np.isfinite(vals)
        if finite.any():
            xs_f = xs[finite]
            vals_f = vals[finite]
            y_px = values_to_y(vals_f, top, height, low, high)
            for j in range(xs_f.size):
                x = float(xs_f[j])
                y = float(y_px[j])
                bar_rect = QRectF(
                    x - bar_w / 2.0,
                    min(y, zero_y),
                    bar_w,
                    max(1.0, abs(y - zero_y)),
                )
                fill = (
                    styles.hist_up_fill
                    if vals_f[j] >= 0
                    else styles.hist_down_fill
                )
                painter.fillRect(bar_rect, fill)
    painter.restore()
    for _label, delta, color in exchange_series:
        draw_series_line(
            painter, ctx, rect, delta, low, high, color, width=1.1
        )


def draw_cvd(
    painter: QPainter, ctx: RenderContext, rect: QRectF, key: str
) -> None:
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    if key == "spot_cvd":
        title = "Spot CVD (USDT)"
        color = SPOT_CVD_COLOR
        values_arr = data.spot_cvd
        breaks = data.spot_breaks
    else:
        title = "Futures CVD (USDT)"
        color = FUT_CVD_COLOR
        values_arr = data.fut_cvd
        breaks = data.fut_breaks
    window = values_arr[first:last + 1]
    bounds = y_bounds_np(window, pad_ratio=0.07)
    if bounds is None:
        if key == "spot_cvd" and not ctx.bundle.spot_available:
            message = "Binance Spot: спот-пара не найдена"
        else:
            message = f"Нет данных {title.split(' (')[0]}"
        draw_placeholder(painter, rect, message, title, styles)
        return
    bounds = ctx.resolve_range(key, bounds)
    if bounds is None:
        draw_placeholder(painter, rect, f"Нет данных {title.split(' (')[0]}", title, styles)
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_usd(v, signed=True),
        styles,
        zero_line=True,
    )
    draw_title_legend(
        painter, rect, title, _resolve_legend(ctx, key, None), styles
    )
    if str(ctx.bundle.params.cvd_mode).lower() == "utc":
        start_i = max(1, first)
        end_i = min(last, ctx.n - 1)
        if end_i >= start_i:
            idxs = np.arange(start_i, end_i + 1, dtype=np.int64)
            sel = idxs[breaks[idxs]]
            if sel.size:
                xs = ctx.xs_of(sel)
                painter.save()
                painter.setClipRect(rect)
                painter.setPen(styles.utc_pen)
                painter.drawLines(
                    [
                        QLineF(float(x), rect.top(), float(x), rect.bottom())
                        for x in xs
                    ]
                )
                painter.restore()
    draw_series_line(
        painter,
        ctx,
        rect,
        values_arr,
        low,
        high,
        color,
        width=1.65,
        breaks=breaks,
    )


def draw_funding(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    data = ctx.data
    bundle = ctx.bundle
    styles = ctx.styles
    if data.funding_times.size == 0:
        message = (
            "История фандинга пуста"
            if bundle.live_funding_rate_pct is not None
            else "Funding недоступен"
        )
        draw_placeholder(painter, rect, message, "Funding Rate", styles)
        return
    step_ms = int(bundle.step_ms) if bundle is not None else 1
    t_start = int(data.times_ms[ctx.first])
    t_end = int(data.times_ms[ctx.last]) + step_ms
    window = funding_visible_slice(data.funding_times, t_start, t_end)
    step = funding_step_arrays(
        data.funding_times, data.funding_rates, window, t_start, t_end
    )
    if step.seg_starts.size == 0 and step.marker_times.size == 0:
        draw_placeholder(
            painter, rect, "Нет событий funding в окне", "Funding Rate", styles
        )
        return
    values = np.concatenate(
        (
            np.array([0.0], dtype=np.float64),
            step.seg_rates,
            step.marker_rates,
            step.trans_to,
        )
    )
    bounds = y_bounds_np(
        values, include_zero=True, pad_ratio=0.16, min_span=0.002
    )
    if bounds is None:
        draw_placeholder(painter, rect, "Funding недоступен", "Funding Rate", styles)
        return
    bounds = ctx.resolve_range("funding", bounds)
    if bounds is None:
        draw_placeholder(painter, rect, "Funding недоступен", "Funding Rate", styles)
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step_: fmt_pct(v, 4, signed=False),
        styles,
        zero_line=True,
    )
    legend: list[tuple[str, str]] = []
    if bundle.live_funding_rate_pct is not None:
        live = float(bundle.live_funding_rate_pct)
        legend.append(
            (
                "Live " + fmt_rate(live),
                FUNDING_POSITIVE if live >= 0 else FUNDING_NEGATIVE,
            )
        )
    if bundle.next_funding_time_ms:
        legend.append(
            (
                "next " + format_utc_time(bundle.next_funding_time_ms),
                PALETTE["text_muted"],
            )
        )
    draw_title_legend(
        painter, rect, "Funding Rate", _resolve_legend(ctx, "funding", legend), styles
    )
    zero_y = value_to_y(0.0, rect, low, high)
    painter.save()
    painter.setFont(styles.mono7)
    painter.setPen(styles.text_muted_color)
    painter.drawText(
        QRectF(rect.right() - 58, zero_y - 14, 54, 12),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        "0.000%",
    )
    painter.restore()
    left = rect.left()
    seg_x1 = times_to_x_float(
        step.seg_starts, data.times_ms, step_ms, ctx.start, ctx.slot, left
    )
    seg_x2 = times_to_x_float(
        step.seg_ends, data.times_ms, step_ms, ctx.start, ctx.slot, left
    )
    trans_x = times_to_x_float(
        step.trans_times, data.times_ms, step_ms, ctx.start, ctx.slot, left
    )
    marker_x = times_to_x_float(
        step.marker_times, data.times_ms, step_ms, ctx.start, ctx.slot, left
    )
    lod = decimate_funding(
        step,
        seg_x1,
        seg_x2,
        trans_x,
        marker_x,
        decimate=ctx.is_decimated,
        left=left,
        right=rect.right(),
        first_edge_left=(window.prev_idx >= 0),
        last_edge_right=True,
    )
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    top, height = rect.top(), rect.height()
    if lod.seg_x1.size:
        ys = values_to_y(lod.seg_rates, top, height, low, high)
        pos_lines: list[QLineF] = []
        neg_lines: list[QLineF] = []
        for j in range(lod.seg_x1.size):
            x1 = float(lod.seg_x1[j])
            x2 = float(lod.seg_x2[j])
            if x2 < left or x1 > rect.right():
                continue
            x1c = max(left, min(rect.right(), x1))
            x2c = max(left, min(rect.right(), x2))
            if x2c <= x1c:
                continue
            line = QLineF(x1c, float(ys[j]), x2c, float(ys[j]))
            if lod.seg_rates[j] >= 0:
                pos_lines.append(line)
            else:
                neg_lines.append(line)
        if pos_lines:
            painter.setPen(styles.fund_pos_pen)
            painter.drawLines(pos_lines)
        if neg_lines:
            painter.setPen(styles.fund_neg_pen)
            painter.drawLines(neg_lines)
    if lod.trans_x.size:
        y_from = values_to_y(lod.trans_from, top, height, low, high)
        y_to = values_to_y(lod.trans_to, top, height, low, high)
        t_pos: list[QLineF] = []
        t_neg: list[QLineF] = []
        for j in range(lod.trans_x.size):
            x = float(lod.trans_x[j])
            if x < left or x > rect.right():
                continue
            line = QLineF(x, float(y_from[j]), x, float(y_to[j]))
            if lod.trans_to[j] >= 0:
                t_pos.append(line)
            else:
                t_neg.append(line)
        if t_pos:
            painter.setPen(styles.fund_pos_transition_pen)
            painter.drawLines(t_pos)
        if t_neg:
            painter.setPen(styles.fund_neg_transition_pen)
            painter.drawLines(t_neg)
    if lod.marker_x.size:
        y_m = values_to_y(lod.marker_rates, top, height, low, high)
        painter.setPen(Qt.PenStyle.NoPen)
        for j in range(lod.marker_x.size):
            x = float(lod.marker_x[j])
            if x < left or x > rect.right():
                continue
            painter.setBrush(
                styles.fund_pos_brush
                if lod.marker_rates[j] >= 0
                else styles.fund_neg_brush
            )
            painter.drawEllipse(QPointF(x, float(y_m[j])), 2.3, 2.3)
        painter.setBrush(styles.no_brush)
    painter.restore()


def paint_base(painter: QPainter, ctx: RenderContext) -> None:
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.fillRect(
        QRectF(0.0, 0.0, float(ctx.widget_width), float(ctx.widget_height)),
        ctx.styles.surface_color,
    )
    ctx.resolved_ranges.clear()
    for key, rect in ctx.panels:
        if key == "price":
            draw_price(painter, ctx, rect)
        elif key == "oi":
            draw_oi(painter, ctx, rect)
        elif key in ("spot_cvd", "fut_cvd"):
            draw_cvd(painter, ctx, rect, key)
        elif key == "funding":
            draw_funding(painter, ctx, rect)
    draw_time_axis(painter, ctx)
    painter.restore()


def paint_overlay(
    painter: QPainter,
    ctx: RenderContext,
    hover_index: int | None,
    overlay_painters=None,
) -> None:
    """Оверлей поверх кэшированной базы: Stage 4 хуки -> crosshair.

    Порядок Z: база -> overlay_painters -> crosshair -> дочерний tooltip.
    """
    for callback in overlay_painters or ():
        painter.save()
        try:
            callback(painter, ctx)
        except Exception:
            log.exception("Ошибка overlay-отрисовки CVD & OI Flow")
        finally:
            painter.restore()
    draw_crosshair(painter, ctx, hover_index)
