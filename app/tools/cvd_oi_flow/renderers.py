"""Отрисовка панелей CVD & OI Flow через QPainter (функции над RenderContext)."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPolygonF

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.cvd_anchor import (
    index_for_ts,
    rebase_at_index,
    rebase_visible,
)
from app.tools.cvd_oi_flow.headers import (
    PanelHeader,
    build_panel_header,
    layout_header_tokens,
    oi_pct_bases,
)
from app.tools.cvd_oi_flow.labels import (
    ABSORPTION_BUY_COLOR,
    ABSORPTION_SELL_COLOR,
    BASIS_LINE_COLOR,
    BASIS_NEGATIVE,
    BASIS_POSITIVE,
    EXCHANGE_COLORS,
    EXCHANGE_SHORT,
    FUT_CVD_COLOR,
    MIN_PANEL_HEIGHT,
    OI_AGGREGATE_COLOR,
    PANEL_TITLES,
    PANEL_WEIGHTS,
    REGIME_COLORS,
    SPOT_CVD_COLOR,
    fmt_oi,
    fmt_pct,
    fmt_rate,
    fmt_usd,
    format_datetime,
    format_time,
)
from app.tools.cvd_oi_flow.lod import (
    decimate_candles,
    decimate_funding,
    decimate_histogram,
    decimate_line_m4,
    decimate_regime_columns,
    dedupe_absorption_columns,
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
    y_to_value,
)
from app.ui.theme import PALETTE

log = logging.getLogger(__name__)

MARGIN_LEFT = 10.0
MARGIN_RIGHT = 96.0
MARGIN_TOP = 10.0
MARGIN_BOTTOM = 26.0
PANEL_GAP = 6.0


def _distribute_heights(
    keys: list[str],
    weights: dict[str, float],
    usable: float,
    min_height: float,
) -> dict[str, float]:
    """Water-filling: пропорционально весам, но каждая панель >= min_height."""
    unfixed = list(keys)
    fixed: dict[str, float] = {}
    remaining = usable
    while unfixed:
        total_weight = sum(weights.get(key, 0.15) for key in unfixed) or 1.0
        proposed = {
            key: remaining * weights.get(key, 0.15) / total_weight
            for key in unfixed
        }
        small = [key for key, height in proposed.items() if height < min_height]
        if not small:
            fixed.update(proposed)
            break
        if len(small) == len(unfixed):
            share = remaining / len(unfixed)
            for key in unfixed:
                fixed[key] = share
            break
        for key in small:
            fixed[key] = min_height
            remaining -= min_height
        unfixed = [key for key in unfixed if key not in fixed]
    return fixed


def compute_panel_rects(
    width: float,
    height: float,
    keys: list[str],
    *,
    weights: dict[str, float] | None = None,
    min_panel_height: float | None = None,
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
    weight_map = weights if weights else PANEL_WEIGHTS
    raw_weights = {
        key: max(1e-6, float(weight_map.get(key, 0.15))) for key in keys
    }
    min_h = (
        float(min_panel_height)
        if min_panel_height is not None
        else float(MIN_PANEL_HEIGHT)
    )
    if usable <= min_h * len(keys) or min_h <= 0.0:
        heights = {key: usable / len(keys) for key in keys}
    else:
        heights = _distribute_heights(keys, raw_weights, usable, min_h)
    rects: list[tuple[str, QRectF]] = []
    cursor = top
    for index, key in enumerate(keys):
        height_i = heights.get(key, usable / len(keys))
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
    oi_unit: str = "coin"
    show_bar_delta: bool = True
    show_regime: bool = False
    show_absorption: bool = False
    cvd_anchor_ts_ms: int | None = None
    # Транзиентные поля overlay-отрисовки (заполняет chart_widget).
    readout_index: int = -1
    hover_panel: str | None = None
    hover_pos: QPointF | None = None
    jump_rect: QRectF | None = None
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


def _resolve_header(ctx: RenderContext, panel_key: str) -> PanelHeader | None:
    provider = ctx.header_provider
    if provider is not None:
        try:
            override = provider(ctx, panel_key)  # type: ignore[operator]
        except Exception:
            log.exception("Ошибка header_provider CVD & OI Flow")
            override = None
        if override is not None:
            return override
    index = ctx.readout_index
    if not (0 <= index < ctx.n):
        index = ctx.n - 1
    if index < 0:
        return None
    try:
        return build_panel_header(
            ctx.data,
            ctx.bundle,
            panel_key,
            index,
            first=ctx.first,
            last=ctx.last,
            price_mode=ctx.price_mode,
            oi_mode=ctx.oi_mode,
            oi_show_exchanges=ctx.oi_show_exchanges,
            oi_unit=ctx.oi_unit,
            show_regime=ctx.show_regime,
            show_absorption=ctx.show_absorption,
            cvd_anchor_ts_ms=ctx.cvd_anchor_ts_ms,
        )
    except Exception:
        log.exception("Ошибка сборки инлайн-заголовка CVD & OI Flow")
        return None


def format_panel_value(
    panel_key: str,
    value: float,
    *,
    low: float,
    high: float,
    oi_mode: str = "line",
    oi_show_exchanges: bool = False,
    oi_unit: str = "coin",
) -> str:
    """Формат значения Y-бейджа crosshair под конкретную панель."""
    usd = str(oi_unit).lower() == "usd"
    if panel_key == "price":
        step = nice_step(float(high) - float(low), 5)
        return fmt_price(float(value), step)
    if panel_key == "oi":
        if oi_show_exchanges and oi_mode != "delta":
            return fmt_pct(value, 2)
        if oi_mode == "delta":
            return fmt_usd(value, signed=True) if usd else fmt_oi(value, signed=True)
        return fmt_usd(value, signed=False) if usd else fmt_oi(value, signed=False)
    if panel_key in ("spot_cvd", "fut_cvd"):
        return fmt_usd(value, signed=True)
    if panel_key == "funding":
        return fmt_rate(value)
    if panel_key == "basis":
        return fmt_pct(value, 3)
    step = nice_step(float(high) - float(low), 5)
    return fmt_price(float(value), step)


def draw_placeholder(
    painter: QPainter,
    rect: QRectF,
    message: str,
    title: str = "",
    styles: PaintStyles | None = None,
) -> None:
    """Заглушка панели без данных (заголовок рисует overlay, не base)."""
    if styles is None:
        return
    painter.save()
    painter.fillRect(rect, styles.surface_color)
    painter.setPen(styles.frame_pen)
    painter.setBrush(styles.no_brush)
    painter.drawRect(rect)
    painter.setFont(styles.ui10)
    painter.setPen(styles.text_muted_color)
    body = rect.adjusted(8, 18, -8, -8)
    painter.drawText(
        body,
        Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
        message,
    )
    painter.restore()


def frame_ticks(
    low: float, high: float, target_ticks: int = 5
) -> tuple[float, list[float]]:
    """Шаг и значения Y-ticks в ``[low, high]`` (как в ``draw_frame``)."""
    step = nice_step(high - low, target_ticks)
    start = math.floor(low / step) * step
    values: list[float] = []
    value = start
    guard = 0
    while value <= high + step * 0.5 and guard < 64:
        guard += 1
        if low <= value <= high:
            values.append(value)
        value += step
    return step, values


def draw_frame(
    painter: QPainter,
    rect: QRectF,
    low: float,
    high: float,
    formatter,
    styles: PaintStyles,
    *,
    zero_line: bool = False,
    right_room: float | None = None,
) -> None:
    painter.save()
    painter.fillRect(rect, styles.surface_color)
    step, values = frame_ticks(low, high)
    label_width = float(right_room) if right_room is not None else MARGIN_RIGHT - 10.0
    painter.setFont(styles.mono8)
    for value in values:
        y = value_to_y(value, rect, low, high)
        painter.setPen(styles.grid_pen)
        painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        painter.setPen(styles.text_muted_color)
        painter.drawText(
            QRectF(
                rect.right() + 6,
                y - 8,
                max(10.0, label_width),
                16,
            ),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            formatter(value, step),
        )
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


def draw_frame_text(
    painter: QPainter,
    rect: QRectF,
    low: float,
    high: float,
    formatter,
    styles: PaintStyles,
    *,
    right_room: float | None = None,
) -> None:
    """Только подписи Y-ticks и рамка панели (сетка/фон уже в базовом растре)."""
    step, values = frame_ticks(low, high)
    label_width = float(right_room) if right_room is not None else MARGIN_RIGHT - 10.0
    painter.save()
    painter.setFont(styles.mono8)
    painter.setPen(styles.text_muted_color)
    for value in values:
        y = value_to_y(value, rect, low, high)
        painter.drawText(
            QRectF(
                rect.right() + 6,
                y - 8,
                max(10.0, label_width),
                16,
            ),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            formatter(value, step),
        )
    painter.setPen(styles.frame_pen)
    painter.setBrush(styles.no_brush)
    painter.drawRect(rect)
    painter.restore()


def _axis_room(ctx: RenderContext, rect: QRectF) -> float:
    return max(10.0, float(ctx.widget_width) - float(rect.right()) - 10.0)


def draw_inline_headers(painter: QPainter, ctx: RenderContext) -> None:
    """Инлайн-заголовки всех видимых панелей (только overlay, не base)."""
    for key, rect in ctx.panels:
        header = _resolve_header(ctx, key)
        if header is None:
            continue
        _draw_header(painter, ctx, rect, header)


def _draw_header(
    painter: QPainter, ctx: RenderContext, rect: QRectF, header: PanelHeader
) -> None:
    styles = ctx.styles
    title_fm = styles.metrics_mono8_bold
    token_fm = styles.metrics_mono7
    available = rect.width() - 12.0
    if available <= 24.0:
        return
    x0 = rect.left() + 6.0
    y0 = rect.top() + 4.0
    title_width = styles.text_width("mono8b", title_fm, header.title)
    if title_width > available:
        return
    token_texts = [token.text for token in header.tokens]
    widths = [styles.text_width("mono7", token_fm, text) for text in token_texts]
    count, remaining = layout_header_tokens(
        title_width, list(zip(token_texts, widths)), available
    )
    drawn: list[tuple[str, str, float]] = []
    cursor = x0 + title_width + 12.0
    for index in range(count):
        text = token_texts[index]
        width = widths[index]
        if index > 0:
            cursor += 10.0
        drawn.append((text, header.tokens[index].color, width))
        cursor += width
    if count < len(token_texts) and remaining >= 24.0:
        elided = token_fm.elidedText(
            token_texts[count],
            Qt.TextElideMode.ElideRight,
            int(max(16.0, remaining)),
        )
        if elided and elided != "…":
            gap = 10.0 if drawn else 0.0
            elided_w = float(token_fm.horizontalAdvance(elided))
            if cursor + gap + elided_w <= x0 + available:
                cursor += gap
                drawn.append((elided, header.tokens[count].color, elided_w))
                cursor += elided_w
    pill_w = max(title_width, cursor - x0) + 10.0
    pill_w = min(pill_w, rect.width() - 4.0)
    pill = QRectF(x0 - 4.0, y0 - 1.0, pill_w, 16.0)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(styles.header_pill_pen)
    painter.setBrush(styles.header_pill_fill)
    painter.drawRoundedRect(pill, 3.0, 3.0)
    painter.setPen(styles.text_secondary_color)
    painter.setFont(styles.mono8_bold)
    painter.drawText(
        QRectF(x0, y0, title_width + 4.0, 14.0),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        header.title,
    )
    painter.setFont(styles.mono7)
    cursor = x0 + title_width + 12.0
    for index, (text, color, width) in enumerate(drawn):
        if index > 0:
            cursor += 10.0
        painter.setPen(styles.qcolor(color))
        painter.drawText(
            QRectF(cursor, y0, width + 4.0, 14.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            text,
        )
        cursor += width
    painter.restore()


def _draw_manual_indicator(
    painter: QPainter, rect: QRectF, styles: PaintStyles
) -> None:
    """Маленький dim-индикатор «M» ручного Y-масштаба в углу панели."""
    size = 14.0
    pill = QRectF(rect.right() - size - 4.0, rect.top() + 4.0, size, 13.0)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(styles.header_pill_pen)
    painter.setBrush(styles.manual_pill_fill)
    painter.drawRoundedRect(pill, 3.0, 3.0)
    painter.setPen(styles.text_muted_color)
    painter.setFont(styles.mono7_bold)
    painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, "M")
    painter.restore()


def _draw_last_price_tag(
    painter: QPainter,
    ctx: RenderContext,
    rect: QRectF,
    low: float,
    high: float,
    value: float,
) -> None:
    """Пунктир last-price + компактный бейдж на правой оси (с указателем)."""
    if not math.isfinite(value):
        return
    styles = ctx.styles
    y = value_to_y(value, rect, low, high)
    inside = rect.top() <= y <= rect.bottom()
    edge_y = y if inside else (rect.top() if y < rect.top() else rect.bottom())
    tag_h = 15.0
    clamped_y = max(rect.top() + tag_h / 2.0, min(rect.bottom() - tag_h / 2.0, y))
    tag_x = rect.right() + 3.0
    room = max(28.0, float(ctx.widget_width) - tag_x - 2.0)
    step = nice_step(high - low, 5)
    text = fmt_price(value, step)
    fm = styles.metrics_mono7_bold
    tag_w = min(max(40.0, fm.horizontalAdvance(text) + 10.0), room)
    tag = QRectF(tag_x, clamped_y - tag_h / 2.0, tag_w, tag_h)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(styles.pen(PALETTE["accent"], 1.0, Qt.PenStyle.DashLine))
    painter.drawLine(
        QPointF(rect.left(), edge_y), QPointF(rect.right(), edge_y)
    )
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(styles.last_tag_fill)
    painter.drawRoundedRect(tag, 2.0, 2.0)
    arrow = QPolygonF()
    if not inside:
        if y < rect.top():
            arrow.append(QPointF(tag.left() + 4.0, tag.top() - 1.0))
            arrow.append(QPointF(tag.left() + 9.0, tag.center().y()))
            arrow.append(QPointF(tag.left() + 14.0, tag.top() - 1.0))
        else:
            arrow.append(QPointF(tag.left() + 4.0, tag.bottom() + 1.0))
            arrow.append(QPointF(tag.left() + 9.0, tag.center().y()))
            arrow.append(QPointF(tag.left() + 14.0, tag.bottom() + 1.0))
    else:
        arrow.append(QPointF(tag.left(), tag.center().y()))
        arrow.append(QPointF(tag.left() - 4.0, tag.top() + 3.0))
        arrow.append(QPointF(tag.left() - 4.0, tag.bottom() - 3.0))
    painter.setBrush(styles.last_tag_fill)
    painter.drawPolygon(arrow)
    painter.setPen(styles.tag_text_color)
    painter.setFont(styles.mono7_bold)
    shown = fm.elidedText(
        text, Qt.TextElideMode.ElideRight, int(max(10.0, tag_w - 8.0))
    )
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, shown)
    painter.restore()


def _draw_jump_button(painter: QPainter, ctx: RenderContext) -> None:
    rect = ctx.jump_rect
    if rect is None:
        return
    styles = ctx.styles
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(styles.jump_fill)
    radius = min(rect.width(), rect.height()) / 2.0
    painter.drawRoundedRect(rect, radius, radius)
    painter.setPen(styles.tag_text_color)
    painter.setFont(styles.mono8_bold)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "»")
    painter.restore()


def time_axis_ticks(ctx: RenderContext) -> list[tuple[int, float]]:
    """Список пар ``(индекс бара, x)`` для вертикальных линий/подписей оси времени."""
    panels = ctx.panels
    rect = panels[-1][1]
    ticks = max(3, min(8, int(rect.width() / 120)))
    first, last = ctx.first, ctx.last
    indexes = sorted(
        {
            round(first + (last - first) * i / max(1, ticks - 1))
            for i in range(ticks)
        }
    )
    out: list[tuple[int, float]] = []
    for index in indexes:
        if index < first or index > last:
            continue
        out.append((index, ctx.x_of(index)))
    return out


def draw_time_axis(
    painter: QPainter, ctx: RenderContext, *, draw_lines: bool = True
) -> None:
    panels = ctx.panels
    rect = panels[-1][1]
    axis_y = rect.bottom()
    data = ctx.data
    styles = ctx.styles
    painter.save()
    painter.setFont(styles.mono8)
    first, last, n = ctx.first, ctx.last, ctx.n
    ticks = time_axis_ticks(ctx)
    span_ms = 0
    if 0 <= first <= last < n:
        span_ms = int(data.times_ms[last]) - int(data.times_ms[first])
    tz = ctx.bundle.params.tz_offset_hours
    top = panels[0][1].top()
    grid_lines: list[QLineF] = []
    labels: list[tuple[float, str]] = []
    for index, x in ticks:
        grid_lines.append(QLineF(x, top, x, axis_y))
        text = format_time(int(data.times_ms[index]), tz, span_ms)
        label_left = max(0.0, min(x - 46.0, ctx.widget_width - 92.0))
        labels.append((label_left, text))
    if draw_lines and grid_lines:
        painter.setPen(styles.axis_grid_pen)
        painter.drawLines(grid_lines)
    if labels:
        painter.setPen(styles.text_muted_color)
        for label_left, text in labels:
            painter.drawText(
                QRectF(label_left, axis_y + 4, 92, 16),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                text,
            )
    painter.restore()


def draw_crosshair(
    painter: QPainter,
    ctx: RenderContext,
    hover_index: int | None,
    *,
    hover_pos: QPointF | None = None,
    hover_panel: str | None = None,
) -> None:
    """Полный X+Y crosshair: X-линия/дата-пилюля и Y-линия/бейдж значения.

    Y-часть рисуется даже когда hover_index is None (курсор в правом
    future-паддинге) — достаточно hover_pos и hover_panel.
    """
    panels = ctx.panels
    if not panels:
        return
    styles = ctx.styles
    top = panels[0][1].top()
    bottom = panels[-1][1].bottom()
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if (
        hover_index is not None
        and 0 <= hover_index < ctx.n
        and ctx.first <= hover_index <= ctx.last
    ):
        data = ctx.data
        x = ctx.x_of(hover_index)
        painter.setPen(styles.crosshair_pen)
        painter.drawLine(QPointF(x, top), QPointF(x, bottom))
        tz = ctx.bundle.params.tz_offset_hours
        text = format_datetime(int(data.times_ms[hover_index]), tz)
        fm = styles.metrics_mono8
        tag_w = float(fm.horizontalAdvance(text)) + 14.0
        tag = QRectF(x - tag_w / 2.0, bottom + 2.0, tag_w, 16.0)
        tag.moveLeft(
            max(float(ctx.left), min(tag.left(), float(ctx.widget_width) - tag_w - 2.0))
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(styles.tag_brush)
        painter.drawRoundedRect(tag, 3.0, 3.0)
        painter.setBrush(styles.no_brush)
        painter.setPen(styles.tag_text_color)
        painter.setFont(styles.mono8)
        painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)
    if hover_panel is not None and hover_pos is not None:
        rect = None
        for key, candidate in panels:
            if key == hover_panel:
                rect = candidate
                break
        bounds = ctx.resolved_ranges.get(hover_panel)
        if rect is not None and bounds is not None:
            low, high = bounds
            y = max(rect.top() + 1.0, min(rect.bottom() - 1.0, float(hover_pos.y())))
            painter.setPen(styles.crosshair_pen)
            painter.drawLine(
                QPointF(rect.left(), y), QPointF(rect.right(), y)
            )
            value = y_to_value(y, rect, low, high)
            text = format_panel_value(
                hover_panel,
                value,
                low=low,
                high=high,
                oi_mode=ctx.oi_mode,
                oi_show_exchanges=ctx.oi_show_exchanges,
                oi_unit=ctx.oi_unit,
            )
            fm = styles.metrics_mono7_bold
            badge_w = max(
                44.0,
                min(
                    float(ctx.widget_width) - float(rect.right()) - 4.0,
                    float(fm.horizontalAdvance(text)) + 12.0,
                ),
            )
            badge_h = 16.0
            bx = float(rect.right()) + 2.0
            by = max(
                float(rect.top()),
                min(float(rect.bottom()) - badge_h, y - badge_h / 2.0),
            )
            badge = QRectF(bx, by, badge_w, badge_h)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(styles.tag_brush)
            painter.drawRoundedRect(badge, 3.0, 3.0)
            painter.setBrush(styles.no_brush)
            painter.setPen(styles.tag_text_color)
            painter.setFont(styles.mono7_bold)
            shown = fm.elidedText(
                text,
                Qt.TextElideMode.ElideRight,
                int(max(10.0, badge_w - 8.0)),
            )
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, shown)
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
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_price(v, step),
        styles,
        right_room=_axis_room(ctx, rect),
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
    if ctx.n > 0:
        last_close = float(data.close[ctx.n - 1])
        if math.isfinite(last_close):
            _draw_last_price_tag(painter, ctx, rect, low, high, last_close)


def _oi_total_array(ctx: RenderContext) -> np.ndarray:
    return ctx.data.oi_total_for(ctx.oi_unit)


def _oi_delta_array(ctx: RenderContext) -> np.ndarray:
    return ctx.data.oi_delta_for(ctx.oi_unit)


def _oi_exchanges(ctx: RenderContext) -> list[str]:
    bundle = ctx.bundle
    if bundle is None:
        return []
    if str(ctx.oi_unit).lower() == "usd":
        return list(bundle.oi_usd_active_exchanges)
    return list(bundle.oi_active_exchanges)


def _oi_exchange_map(ctx: RenderContext) -> dict[str, np.ndarray]:
    if str(ctx.oi_unit).lower() == "usd":
        return ctx.data.oi_usd_by_exchange
    return ctx.data.oi_by_exchange


def _fmt_oi_unit(value: float, unit: str, *, signed: bool) -> str:
    if str(unit).lower() == "usd":
        return fmt_usd(value, signed=signed)
    return fmt_oi(value, signed=signed)


def _partial_label(bundle, boundary_ms: int) -> str:
    """Подпись частичного покрытия: «частично · OKX с 13.12»."""
    from_ms = getattr(bundle, "oi_exchange_from_ms", None) or {}
    if not from_ms or boundary_ms <= 0:
        return ""
    step = max(1, int(getattr(bundle, "step_ms", 1) or 1))
    late = sorted(
        (int(ms), ex)
        for ex, ms in from_ms.items()
        if int(ms) >= int(boundary_ms) - step // 2
    )
    if not late:
        return ""
    first_ms = late[0][0]
    dt = datetime.fromtimestamp(first_ms / 1000.0, tz=UTC)
    names = "+".join(EXCHANGE_SHORT.get(ex, ex) for _ms, ex in late)
    return f"частично · {names} с {dt.strftime('%d.%m')}"


def _draw_oi_partial_divider(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    """Тонкая пунктирная граница частичного покрытия OI без заливки кривой."""
    boundary = getattr(ctx.bundle, "oi_partial_before_ms", None)
    if boundary is None:
        return
    data = ctx.data
    styles = ctx.styles
    idx = int(np.searchsorted(data.times_ms, int(boundary), side="left"))
    if idx <= ctx.first or idx > ctx.last:
        return
    x = ctx.x_of(idx) - ctx.slot / 2.0
    if x <= rect.left() + 1.0 or x >= rect.right() - 1.0:
        return
    painter.save()
    painter.setClipRect(rect)
    painter.setPen(styles.partial_pen)
    painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
    label = _partial_label(ctx.bundle, int(boundary))
    if label:
        painter.setFont(styles.ui8)
        painter.setPen(styles.text_muted_color)
        fm = painter.fontMetrics()
        label_w = min(
            float(fm.horizontalAdvance(label)) + 6.0, max(20.0, rect.width() * 0.6)
        )
        lx = x + 4.0
        if lx + label_w > rect.right() - 2.0:
            lx = max(rect.left() + 2.0, x - 4.0 - label_w)
        painter.drawText(
            QRectF(lx, rect.bottom() - 15.0, label_w, 12.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            label,
        )
    painter.restore()


def _draw_oi_missing_zone(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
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


def draw_oi_zone(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    _draw_oi_missing_zone(painter, ctx, rect)
    _draw_oi_partial_divider(painter, ctx, rect)


def draw_oi(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    if ctx.bundle is None:
        return
    if ctx.oi_mode == "delta":
        draw_oi_delta(painter, ctx, rect)
    elif ctx.oi_mode == "line_delta":
        draw_oi_line_delta(painter, ctx, rect)
    elif ctx.oi_show_exchanges:
        draw_oi_pct_lines(painter, ctx, rect)
    else:
        draw_oi_absolute(painter, ctx, rect)


def draw_oi_absolute(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    values = _oi_total_array(ctx)
    window = values[first:last + 1]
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
        lambda v, step: _fmt_oi_unit(v, ctx.oi_unit, signed=False),
        styles,
        right_room=_axis_room(ctx, rect),
    )
    draw_oi_zone(painter, ctx, rect)
    draw_series_line(
        painter,
        ctx,
        rect,
        values,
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
    series = oi_pct_bases(data, ctx.bundle, first, last, oi_unit=ctx.oi_unit)
    transformed: list[tuple[str, np.ndarray, str, float]] = []
    collected: list[np.ndarray] = []
    for label, _exchange, color, width, _base, full in series:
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
        right_room=_axis_room(ctx, rect),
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
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    active = _oi_exchanges(ctx)
    exch_map = _oi_exchange_map(ctx)
    exchange_series: list[tuple[str, np.ndarray, str]] = []
    if ctx.oi_show_exchanges:
        for ex in active:
            arr = exch_map.get(ex)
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
    agg_delta = _oi_delta_array(ctx)
    agg_window = agg_delta[first:last + 1]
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
        lambda v, step: _fmt_oi_unit(v, ctx.oi_unit, signed=True),
        styles,
        zero_line=True,
        right_room=_axis_room(ctx, rect),
    )
    draw_oi_zone(painter, ctx, rect)
    zero_y = value_to_y(0.0, rect, low, high)
    top, height = rect.top(), rect.height()
    idx = np.arange(first, last + 1, dtype=np.int64)
    xs = ctx.xs_of(idx)
    vals = agg_delta[idx]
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


def _draw_delta_band(
    painter: QPainter,
    ctx: RenderContext,
    rect: QRectF,
    delta_values: np.ndarray,
    *,
    baseline_frac: float = 0.16,
    half_frac: float = 0.14,
    bar_width_frac: float = 0.62,
) -> None:
    """Полупрозрачная гистограмма Δ в нижней полосе панели (без влияния на шкалу).

    Базовая линия — ``rect.bottom() - baseline_frac * h``, амплитуда — ``±
    half_frac * h`` по собственной шкале ``q99(|Δ|)`` окна. При LOD используется
    ``decimate_histogram`` (сохраняет и положительный, и отрицательный выбросы
    одной пиксельной колонки).
    """
    if rect.height() < 48.0 or ctx.n <= 0:
        return
    first, last = ctx.first, ctx.last
    idx = np.arange(first, last + 1, dtype=np.int64)
    if idx.size == 0:
        return
    vals = np.asarray(delta_values, dtype=np.float64)
    if vals.size != ctx.n:
        return
    window = vals[idx]
    finite = window[np.isfinite(window)]
    if finite.size == 0:
        return
    abs_finite = np.abs(finite)
    scale = (
        float(np.quantile(abs_finite, 0.99))
        if abs_finite.size > 3
        else float(abs_finite.max())
    )
    if not math.isfinite(scale) or scale <= 0.0:
        scale = float(abs_finite.max())
    if not math.isfinite(scale) or scale <= 0.0:
        return
    styles = ctx.styles
    h = rect.height()
    baseline = rect.bottom() - baseline_frac * h
    half = half_frac * h
    painter.save()
    painter.setClipRect(rect)
    painter.setPen(styles.band_baseline_pen)
    painter.drawLine(QPointF(rect.left(), baseline), QPointF(rect.right(), baseline))
    xs = ctx.xs_of(idx)
    if ctx.is_decimated:
        lod = decimate_histogram(xs, window)
        for j in range(lod.cols.size):
            x0 = float(lod.cols[j])
            up_v = float(lod.up[j])
            down_v = float(lod.down[j])
            if up_v > 0.0:
                amp = min(1.0, up_v / scale) * half
                painter.fillRect(
                    QRectF(x0, baseline - amp, 1.0, max(1.0, amp)),
                    styles.hist_soft_up_fill,
                )
            if down_v < 0.0:
                amp = min(1.0, -down_v / scale) * half
                painter.fillRect(
                    QRectF(x0, baseline, 1.0, max(1.0, amp)),
                    styles.hist_soft_down_fill,
                )
    else:
        bar_w = max(1.0, min(8.0, ctx.slot * bar_width_frac))
        for j in range(window.size):
            v = float(window[j])
            if not math.isfinite(v) or v == 0.0:
                continue
            amp = min(1.0, abs(v) / scale) * half
            if v > 0.0:
                painter.fillRect(
                    QRectF(float(xs[j]) - bar_w / 2.0, baseline - amp, bar_w, max(1.0, amp)),
                    styles.hist_soft_up_fill,
                )
            else:
                painter.fillRect(
                    QRectF(float(xs[j]) - bar_w / 2.0, baseline, bar_w, max(1.0, amp)),
                    styles.hist_soft_down_fill,
                )
    painter.restore()


def draw_oi_line_delta(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    """OI-линия на основной шкале + полоса ΔOI в нижних ~32% панели."""
    if ctx.oi_show_exchanges:
        # В режиме % по биржам единицы другие — гистограмму не смешиваем.
        draw_oi_pct_lines(painter, ctx, rect)
        return
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    values = _oi_total_array(ctx)
    window = values[first:last + 1]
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
        lambda v, step: _fmt_oi_unit(v, ctx.oi_unit, signed=False),
        styles,
        right_room=_axis_room(ctx, rect),
    )
    draw_oi_zone(painter, ctx, rect)
    _draw_delta_band(
        painter,
        ctx,
        rect,
        _oi_delta_array(ctx),
        baseline_frac=0.16,
        half_frac=0.15,
    )
    draw_series_line(
        painter,
        ctx,
        rect,
        values,
        low,
        high,
        OI_AGGREGATE_COLOR,
        width=1.7,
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
        delta_arr = data.spot_delta
        breaks = data.spot_breaks
    else:
        title = "Futures CVD (USDT)"
        color = FUT_CVD_COLOR
        values_arr = data.fut_cvd
        delta_arr = data.fut_delta
        breaks = data.fut_breaks
    cvd_mode = str(
        getattr(getattr(ctx.bundle, "params", None), "cvd_mode", "window") or "window"
    ).lower()
    anchor_index = (
        index_for_ts(data.times_ms, ctx.cvd_anchor_ts_ms)
        if cvd_mode in ("window", "visible")
        else None
    )
    offset = 0.0
    if anchor_index is not None:
        offset = rebase_at_index(values_arr, delta_arr, anchor_index)
    elif cvd_mode == "visible":
        offset = rebase_visible(values_arr, delta_arr, first, last)
    display_arr = values_arr - offset if offset != 0.0 else values_arr
    window = display_arr[first:last + 1]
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
        right_room=_axis_room(ctx, rect),
    )
    if anchor_index is not None and first <= anchor_index <= last:
        x_anchor = ctx.x_of(anchor_index)
        painter.save()
        painter.setClipRect(rect)
        painter.setPen(styles.pen(PALETTE["accent"], 1.0, Qt.PenStyle.DashLine))
        painter.drawLine(
            QPointF(x_anchor, rect.top()), QPointF(x_anchor, rect.bottom())
        )
        painter.restore()
    if cvd_mode in ("utc", "week"):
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
    if ctx.show_bar_delta:
        _draw_delta_band(painter, ctx, rect, delta_arr)
    draw_series_line(
        painter,
        ctx,
        rect,
        display_arr,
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
        right_room=_axis_room(ctx, rect),
    )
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
        transitions: list[QLineF] = []
        for j in range(lod.trans_x.size):
            x = float(lod.trans_x[j])
            if x < left or x > rect.right():
                continue
            transitions.append(QLineF(x, float(y_from[j]), x, float(y_to[j])))
        if transitions:
            painter.setPen(styles.fund_transition_pen)
            painter.drawLines(transitions)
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


def draw_basis(painter: QPainter, ctx: RenderContext, rect: QRectF) -> None:
    """Basis / Premium (%): контанго/бэквордация от нуля + чёткая M4-линия."""
    data = ctx.data
    styles = ctx.styles
    title = PANEL_TITLES["basis"]
    first, last = ctx.first, ctx.last
    if not data.basis_available or data.premium_basis.size != ctx.n:
        draw_placeholder(
            painter, rect, "Basis / Premium недоступен", title, styles
        )
        return
    window = data.premium_basis[first : last + 1]
    bounds = y_bounds_np(window, include_zero=True, pad_ratio=0.12)
    if bounds is None:
        draw_placeholder(
            painter, rect, "Basis / Premium недоступен", title, styles
        )
        return
    bounds = ctx.resolve_range("basis", bounds)
    if bounds is None:
        draw_placeholder(
            painter, rect, "Basis / Premium недоступен", title, styles
        )
        return
    low, high = bounds
    draw_frame(
        painter,
        rect,
        low,
        high,
        lambda v, step: fmt_pct(v, 3),
        styles,
        zero_line=True,
        right_room=_axis_room(ctx, rect),
    )
    idx = np.arange(first, last + 1, dtype=np.int64)
    if idx.size == 0:
        return
    xs = ctx.xs_of(idx)
    vals = data.premium_basis[idx]
    y_zero = value_to_y(0.0, rect, low, high)
    top, height = rect.top(), rect.height()
    runs: list[tuple[np.ndarray, np.ndarray]] = []
    if ctx.is_decimated:
        lod = decimate_line_m4(xs, vals, None)
        runs = [(seg_x, seg_y) for seg_x, seg_y in lod.segments]
    else:
        finite = np.isfinite(vals)
        if finite.any():
            f_idx = np.flatnonzero(finite)
            splits = np.flatnonzero(np.diff(f_idx) > 1) + 1
            for chunk in np.split(f_idx, splits):
                if chunk.size:
                    runs.append((xs[chunk], vals[chunk]))
    if runs:
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        fill_pos = styles.fill(BASIS_POSITIVE, 45)
        fill_neg = styles.fill(BASIS_NEGATIVE, 45)
        upper_clip = QRectF(
            rect.left(),
            rect.top(),
            rect.width(),
            max(0.0, y_zero - rect.top()),
        )
        lower_clip = QRectF(
            rect.left(),
            y_zero,
            rect.width(),
            max(0.0, rect.bottom() - y_zero),
        )
        for seg_x, seg_y in runs:
            if seg_x.size == 0:
                continue
            y_px = values_to_y(seg_y, top, height, low, high)
            poly = QPolygonF(
                [QPointF(float(px), float(py)) for px, py in zip(seg_x, y_px)]
                + [
                    QPointF(float(seg_x[-1]), y_zero),
                    QPointF(float(seg_x[0]), y_zero),
                ]
            )
            if upper_clip.height() > 0.5:
                painter.setClipRect(upper_clip.intersected(rect))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill_pos)
                painter.drawPolygon(poly)
            if lower_clip.height() > 0.5:
                painter.setClipRect(lower_clip.intersected(rect))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill_neg)
                painter.drawPolygon(poly)
        painter.restore()
    draw_series_line(
        painter,
        ctx,
        rect,
        data.premium_basis,
        low,
        high,
        BASIS_LINE_COLOR,
        width=1.4,
    )


def draw_regime_ribbon(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    """Тонкая 5px полупрозрачная лента режима потока внизу панели Price."""
    if not ctx.show_regime or ctx.n <= 0:
        return
    data = ctx.data
    codes = data.regime_codes()
    if codes.size != ctx.n:
        return
    first, last = ctx.first, ctx.last
    if last < first:
        return
    styles = ctx.styles
    y_top = rect.bottom() - 5.0
    strip_h = 5.0
    painter.save()
    painter.setClipRect(rect)
    painter.setPen(Qt.PenStyle.NoPen)
    if ctx.slot < 1.0:
        idx = np.arange(first, last + 1, dtype=np.int64)
        xs = ctx.xs_of(idx)
        cols = np.floor(xs).astype(np.int64)
        local = codes[idx]
        # Последний ненулевой режим в каждой пиксельной колонке (векторно).
        picked_cols, picked_codes = decimate_regime_columns(local, cols)
        for col, code in zip(picked_cols, picked_codes):
            color = REGIME_COLORS.get(int(code))
            if color is None:
                continue
            painter.fillRect(
                QRectF(float(col), y_top, 1.0, strip_h),
                styles.fill(color, 165),
            )
    else:
        step = max(1.0, ctx.slot)
        for i in range(first, last + 1):
            code = int(codes[i])
            if code == 0:
                continue
            color = REGIME_COLORS.get(code)
            if color is None:
                continue
            x = ctx.x_of(i) - ctx.slot / 2.0
            painter.fillRect(
                QRectF(x, y_top, step, strip_h),
                styles.fill(color, 165),
            )
    painter.restore()


def draw_absorption_markers(
    painter: QPainter, ctx: RenderContext, rect: QRectF
) -> None:
    """Ромбы абсорбции: 5px под low (sell, зелёный) / над high (buy, красный)."""
    if not ctx.show_absorption or ctx.n <= 0:
        return
    data = ctx.data
    flags, side, strength = data.absorption()
    if flags.size != ctx.n or side.size != ctx.n:
        return
    bounds = ctx.resolved_ranges.get("price")
    if bounds is None:
        return
    low, high = bounds
    first, last = ctx.first, ctx.last
    if last < first:
        return
    styles = ctx.styles
    idx = np.arange(first, last + 1, dtype=np.int64)
    active = flags[idx] & (side[idx] != 0)
    if not active.any():
        return
    active_pos = np.flatnonzero(active)
    radius = 3.2
    y_min = rect.top() + 18.0
    y_max = rect.bottom() - 8.0
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    def _draw_marker(x: float, y: float, color: str) -> None:
        y_clamped = max(y_min, min(y_max, y))
        poly = QPolygonF(
            [
                QPointF(x, y_clamped - radius),
                QPointF(x + radius, y_clamped),
                QPointF(x, y_clamped + radius),
                QPointF(x - radius, y_clamped),
            ]
        )
        painter.setPen(styles.pen(color, 1.0))
        painter.setBrush(styles.fill(color, 235))
        painter.drawPolygon(poly)

    if ctx.slot < 1.0:
        xs = ctx.xs_of(idx)
        cols = np.floor(xs).astype(np.int64)
        # Максимальная сила на (колонка, сторона) — вектором.
        selected = dedupe_absorption_columns(
            flags[idx], side[idx], strength[idx], cols
        )
        for pos in selected:
            j = int(pos)
            i = int(idx[j])
            s = int(side[i])
            if s == 0:
                continue
            y_val = float(data.low[i]) if s < 0 else float(data.high[i])
            if not math.isfinite(y_val):
                continue
            y_px = value_to_y(y_val, rect, low, high) + (
                5.0 if s < 0 else -5.0
            )
            color = ABSORPTION_SELL_COLOR if s < 0 else ABSORPTION_BUY_COLOR
            _draw_marker(float(xs[j]), y_px, color)
    else:
        for pos in active_pos:
            i = int(idx[int(pos)])
            s = int(side[i])
            if s == 0:
                continue
            y_val = float(data.low[i]) if s < 0 else float(data.high[i])
            if not math.isfinite(y_val):
                continue
            x = ctx.x_of(i)
            y = value_to_y(y_val, rect, low, high) + (5.0 if s < 0 else -5.0)
            color = ABSORPTION_SELL_COLOR if s < 0 else ABSORPTION_BUY_COLOR
            _draw_marker(x, y, color)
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
            draw_regime_ribbon(painter, ctx, rect)
            draw_absorption_markers(painter, ctx, rect)
        elif key == "oi":
            draw_oi(painter, ctx, rect)
        elif key in ("spot_cvd", "fut_cvd"):
            draw_cvd(painter, ctx, rect, key)
        elif key == "funding":
            draw_funding(painter, ctx, rect)
        elif key == "basis":
            draw_basis(painter, ctx, rect)
        if not ctx.scale_for(key).auto:
            _draw_manual_indicator(painter, rect, ctx.styles)
    draw_time_axis(painter, ctx)
    painter.restore()


def paint_overlay(
    painter: QPainter,
    ctx: RenderContext,
    hover_index: int | None,
    overlay_painters=None,
    *,
    hover_pos: QPointF | None = None,
    hover_panel: str | None = None,
) -> None:
    """Оверлей поверх кэшированной базы: заголовки -> Stage 4 -> crosshair.

    Порядок Z: база -> инлайн-заголовки -> overlay_painters -> crosshair ->
    jump-кнопка -> дочерний tooltip (Qt).
    """
    draw_inline_headers(painter, ctx)
    for callback in overlay_painters or ():
        painter.save()
        try:
            callback(painter, ctx)
        except Exception:
            log.exception("Ошибка overlay-отрисовки CVD & OI Flow")
        finally:
            painter.restore()
    draw_crosshair(
        painter,
        ctx,
        hover_index,
        hover_pos=hover_pos,
        hover_panel=hover_panel,
    )
    _draw_jump_button(painter, ctx)
