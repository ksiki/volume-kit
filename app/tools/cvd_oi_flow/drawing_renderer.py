"""Отрисовка интерактивных рисунков и линейки поверх кэшированной базы (Stage 4).

Рендер подключается через ``CvdOiFlowChart.set_overlay_painters`` (хук
``chart_widget`` / ``renderers.paint_overlay``), поэтому:
Z-order: база -> заголовки -> рисунки и линейка -> crosshair -> jump -> tooltip.
Ни один элемент здесь не влияет на ключ кэша базового QPixmap.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter

from app.tools.cvd_oi_flow.drawings import (
    DEFAULT_DRAW_COLOR,
    MEASURE_COLOR,
    DrawingHit,
    MeasureSelection,
    MeasureStats,
    PanelGeometry,
    PendingDraw,
    compute_measure_stats,
    format_duration,
    geom_value_to_y,
    is_drawing_visible,
    ts_to_bar_index,
    ts_to_x,
)
from app.tools.cvd_oi_flow.labels import (
    fmt_oi,
    fmt_pct,
    fmt_price_readout,
    fmt_usd,
    format_time,
)
from app.tools.cvd_oi_flow.renderers import RenderContext, format_panel_value
from app.ui.theme import PALETTE

HUD_TOP_MARGIN = 24.0  # не перекрывать инлайн-заголовок панели
HUD_MARGIN = 6.0
HUD_PAD = 8.0
HUD_ROW_H = 14.0
HUD_ROW_COUNT = 5
HUD_WIDTH = 208.0
HUD_HEIGHT = HUD_PAD * 2.0 + HUD_ROW_H * HUD_ROW_COUNT

TONE_POS = "pos"
TONE_NEG = "neg"
TONE_NEUTRAL = "neutral"


def _tone(value: float | None) -> str:
    if value is None or not math.isfinite(float(value)):
        return TONE_NEUTRAL
    if value > 0:
        return TONE_POS
    if value < 0:
        return TONE_NEG
    return TONE_NEUTRAL


def _fmt_signed_price(value: float | None) -> str:
    if value is None or not math.isfinite(float(value)):
        return "—"
    number = float(value)
    sign = "+" if number > 0 else ("-" if number < 0 else "")
    return f"{sign}{fmt_price_readout(abs(number))}"


def _fmt_abs_pct(
    abs_value: float | None,
    pct_value: float | None,
    *,
    price: bool,
    oi_unit: str = "coin",
) -> str:
    if abs_value is None or not math.isfinite(float(abs_value)):
        return "—"
    if price:
        main = _fmt_signed_price(abs_value)
    elif str(oi_unit).lower() == "usd":
        main = fmt_usd(abs_value, signed=True)
    else:
        main = fmt_oi(abs_value, signed=True)
    pct_text = (
        fmt_pct(pct_value)
        if pct_value is not None and math.isfinite(float(pct_value))
        else "—"
    )
    return f"{main} ({pct_text})"


def measure_hud_rows(
    stats: MeasureStats, *, oi_unit: str = "coin"
) -> list[tuple[str, str, str]]:
    """Строки HUD-карточки: (подпись, значение, тон)."""
    unit = "usd" if str(oi_unit).lower() == "usd" else "coin"
    return [
        (
            "Цена Δ",
            _fmt_abs_pct(stats.price_delta_abs, stats.price_delta_pct, price=True),
            _tone(stats.price_delta_abs),
        ),
        (
            "OI Δ",
            _fmt_abs_pct(
                stats.oi_delta_abs,
                stats.oi_delta_pct,
                price=False,
                oi_unit=unit,
            ),
            _tone(stats.oi_delta_abs),
        ),
        (
            "Spot CVD",
            fmt_usd(stats.spot_cvd_delta_usd),
            _tone(stats.spot_cvd_delta_usd),
        ),
        (
            "Fut CVD",
            fmt_usd(stats.fut_cvd_delta_usd),
            _tone(stats.fut_cvd_delta_usd),
        ),
    ]


def measure_hud_summary(stats: MeasureStats) -> str:
    return f"{stats.bars_count} бар · {format_duration(stats.duration_ms)}"


def compute_hud_rect(
    geom: PanelGeometry,
    *,
    width: float = HUD_WIDTH,
    height: float = HUD_HEIGHT,
    band_x: tuple[float, float] | None = None,
) -> tuple[float, float, float, float]:
    """Позиция HUD-карточки внутри панели Price: x, y, w, h.

    Верхний отступ >= ``HUD_TOP_MARGIN`` (не наезжать на инлайн-заголовок);
    карточка клампится в горизонтальные границы панели и уходит влево, если
    накрывает полосу линейки.
    """
    avail_w = max(60.0, geom.width - 2.0 * HUD_MARGIN)
    card_w = min(float(width), avail_w)
    avail_h = max(40.0, geom.height - HUD_TOP_MARGIN - HUD_MARGIN)
    card_h = min(float(height), avail_h)
    min_x = geom.left + HUD_MARGIN
    max_x = max(min_x, geom.right - HUD_MARGIN - card_w)
    x = max_x
    if band_x is not None:
        bx1, bx2 = min(band_x), max(band_x)
        if bx2 >= x - 4.0 and bx1 <= x + card_w + 4.0:
            x = min_x
    x = max(min_x, min(x, max_x))
    y = geom.top + HUD_TOP_MARGIN
    return x, y, card_w, card_h


def panel_geoms_from_ctx(ctx: RenderContext) -> dict[str, PanelGeometry]:
    geoms: dict[str, PanelGeometry] = {}
    resolved = ctx.resolved_ranges or {}
    for key, rect in ctx.panels:
        bounds = resolved.get(key)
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


@dataclass
class DrawingScene:
    geoms: dict[str, PanelGeometry]
    hlines: list
    trendlines: list
    vlines: list
    selected_id: str | None
    hover_hit: DrawingHit | None
    pending: PendingDraw | None
    pending_pos: QPointF | None
    measure: MeasureSelection | None
    measure_live: bool
    measure_stats: MeasureStats | None
    tool_mode: str


def build_scene(
    ctx: RenderContext,
    drawings,
    *,
    timeframe: str,
    oi_mode: str,
    oi_show_exchanges: bool,
    cvd_mode: str,
    selected_id: str | None,
    hover_hit: DrawingHit | None,
    pending: PendingDraw | None,
    pending_pos: QPointF | None,
    measure: MeasureSelection | None,
    measure_live: bool,
    tool_mode: str,
) -> DrawingScene:
    geoms = panel_geoms_from_ctx(ctx)
    hlines: list = []
    trendlines: list = []
    vlines: list = []
    if drawings is not None and geoms:
        visibility = {
            "timeframe": timeframe,
            "oi_mode": oi_mode,
            "oi_show_exchanges": oi_show_exchanges,
            "cvd_mode": cvd_mode,
        }
        hlines = [
            hl for hl in drawings.hlines if is_drawing_visible(hl, **visibility)
        ]
        trendlines = [
            tl for tl in drawings.trendlines if is_drawing_visible(tl, **visibility)
        ]
        vlines = list(drawings.vlines)
    stats: MeasureStats | None = None
    data = getattr(ctx, "data", None)
    if measure is not None and data is not None and int(getattr(data, "n", 0)) > 0:
        times = data.times_ms
        step = int(data.step_ms)
        idx1 = ts_to_bar_index(times, step, measure.t1_ms)
        idx2 = ts_to_bar_index(times, step, measure.t2_ms)
        if measure.panel_key == "price":
            v1, v2 = measure.v1, measure.v2
        else:
            v1 = v2 = None
        stats = compute_measure_stats(
            data,
            ctx.bundle,
            idx1,
            idx2,
            v1=v1,
            v2=v2,
            oi_unit=getattr(ctx, "oi_unit", "coin"),
        )
    return DrawingScene(
        geoms=geoms,
        hlines=hlines,
        trendlines=trendlines,
        vlines=vlines,
        selected_id=selected_id,
        hover_hit=hover_hit,
        pending=pending,
        pending_pos=pending_pos,
        measure=measure,
        measure_live=measure_live,
        measure_stats=stats,
        tool_mode=tool_mode,
    )


def _ts_x_fn(ctx: RenderContext):
    data = ctx.data
    times = data.times_ms
    step = int(data.step_ms)

    def ts_x(ts_ms: int) -> float:
        return ts_to_x(ts_ms, times, step, ctx.start, ctx.slot, ctx.left)

    return ts_x


def _tone_color(ctx: RenderContext, tone: str):
    styles = ctx.styles
    if tone == TONE_POS:
        return styles.qcolor(PALETTE["ok"])
    if tone == TONE_NEG:
        return styles.qcolor(PALETTE["err"])
    return styles.text_muted_color


def _visible_span_ms(ctx: RenderContext) -> int:
    times = ctx.data.times_ms
    n = int(times.size)
    first = max(0, min(n - 1, int(ctx.first)))
    last = max(0, min(n - 1, int(ctx.last)))
    if n <= 0 or last < first:
        return 0
    return int(times[last]) - int(times[first])


def paint_drawings(painter: QPainter, ctx: RenderContext, scene: DrawingScene) -> None:
    """Рисует все элементы Stage 4 в overlay (между заголовками и crosshair)."""
    if not scene.geoms:
        return
    has_items = bool(
        scene.hlines
        or scene.trendlines
        or scene.vlines
        or scene.measure is not None
        or (scene.pending is not None and scene.pending_pos is not None)
    )
    if not has_items:
        return
    ts_x = _ts_x_fn(ctx)
    pile_top = float(ctx.panels[0][1].top())
    pile_bottom = float(ctx.panels[-1][1].bottom())
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    # 1) Линейка — самый задний слой.
    if scene.measure is not None:
        _paint_measure_band(painter, ctx, scene, ts_x, pile_top, pile_bottom)
    # 2) Горизонтальные уровни.
    for hl in scene.hlines:
        _paint_hline(painter, ctx, scene, hl)
    # 3) Трендовые линии.
    for tl in scene.trendlines:
        _paint_trendline(painter, ctx, scene, tl, ts_x)
    # 4) Вертикальные линии на все панели.
    for vl in scene.vlines:
        _paint_vline(painter, ctx, scene, vl, ts_x, pile_top, pile_bottom)
    # 5) Rubber-band превью тренда.
    if scene.pending is not None and scene.pending_pos is not None:
        _paint_pending(painter, ctx, scene, ts_x)
    # 6) HUD-карточка линейки — поверх рисунков.
    if scene.measure is not None and scene.measure_stats is not None:
        _paint_measure_hud(painter, ctx, scene, ts_x)
    painter.restore()


def _paint_measure_band(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    ts_x,
    pile_top: float,
    pile_bottom: float,
) -> None:
    measure = scene.measure
    if measure is None:
        return
    styles = ctx.styles
    left = float(ctx.left)
    right = float(ctx.panels[0][1].right())
    x1 = ts_x(measure.t1_ms)
    x2 = ts_x(measure.t2_ms)
    lo_x = max(left, min(x1, x2))
    hi_x = min(right, max(x1, x2))
    if hi_x > lo_x:
        for key, rect in ctx.panels:
            alpha = 36 if key == measure.panel_key else 20
            painter.fillRect(
                QRectF(lo_x, float(rect.top()), hi_x - lo_x, float(rect.height())),
                styles.fill(MEASURE_COLOR, alpha),
            )
    pen_style = (
        Qt.PenStyle.DotLine if scene.measure_live else Qt.PenStyle.SolidLine
    )
    painter.save()
    painter.setPen(styles.pen(MEASURE_COLOR, 1.0, pen_style))
    for x_line in (lo_x, hi_x):
        painter.drawLine(QPointF(x_line, pile_top), QPointF(x_line, pile_bottom))
    painter.restore()


def _paint_hline(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    hl,
) -> None:
    geom = scene.geoms.get(hl.panel_key)
    if geom is None:
        return
    styles = ctx.styles
    y = geom_value_to_y(geom, hl.value)
    if y < geom.top - 0.5 or y > geom.bottom + 0.5:
        return
    selected = scene.selected_id is not None and hl.id == scene.selected_id
    hovered = scene.hover_hit is not None and scene.hover_hit.drawing_id == hl.id
    width = 1.8 if (selected or hovered) else 1.4
    painter.save()
    painter.setClipRect(
        QRectF(geom.left, geom.top, geom.width, geom.height)
    )
    painter.setPen(styles.pen(hl.color, width))
    painter.drawLine(QPointF(geom.left, y), QPointF(geom.right, y))
    painter.restore()
    # Клип снят: тег значения на правой оси панели.
    tag_y = y
    hover_pos = ctx.hover_pos
    if (
        hover_pos is not None
        and ctx.hover_panel == hl.panel_key
        and abs(float(hover_pos.y()) - y) < 10.0
    ):
        tag_y = y + 16.0 if y + 16.0 <= geom.bottom - 8.0 else y - 16.0
    tag_h = 15.0
    clamped_y = max(
        geom.top + tag_h / 2.0,
        min(geom.bottom - tag_h / 2.0, tag_y),
    )
    tag_x = geom.right + 3.0
    room = max(24.0, float(ctx.widget_width) - tag_x - 2.0)
    text = format_panel_value(
        hl.panel_key,
        hl.value,
        low=geom.low,
        high=geom.high,
        oi_mode=ctx.oi_mode,
        oi_show_exchanges=ctx.oi_show_exchanges,
        oi_unit=getattr(ctx, "oi_unit", "coin"),
    )
    fm = styles.metrics_mono7_bold
    tag_w = min(max(38.0, float(fm.horizontalAdvance(text)) + 10.0), room)
    tag = QRectF(tag_x, clamped_y - tag_h / 2.0, tag_w, tag_h)
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(styles.fill(hl.color, 230))
    painter.drawRoundedRect(tag, 2.0, 2.0)
    painter.setPen(styles.tag_text_color)
    painter.setFont(styles.mono7_bold)
    shown = fm.elidedText(
        text, Qt.TextElideMode.ElideRight, int(max(10.0, tag_w - 8.0))
    )
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, shown)
    painter.restore()


def _paint_trendline(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    tl,
    ts_x,
) -> None:
    geom = scene.geoms.get(tl.panel_key)
    if geom is None:
        return
    styles = ctx.styles
    x1 = ts_x(tl.t1_ms)
    y1 = geom_value_to_y(geom, tl.v1)
    x2 = ts_x(tl.t2_ms)
    y2 = geom_value_to_y(geom, tl.v2)
    if max(x1, x2) < geom.left - 20.0 or min(x1, x2) > geom.right + 20.0:
        return
    selected = scene.selected_id is not None and tl.id == scene.selected_id
    hovered = scene.hover_hit is not None and scene.hover_hit.drawing_id == tl.id
    width = 1.8 if (selected or hovered) else 1.5
    painter.save()
    painter.setClipRect(QRectF(geom.left, geom.top, geom.width, geom.height))
    painter.setPen(styles.pen(tl.color, width))
    painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    painter.restore()
    # Ручки рисуем после снятия клипа, но только внутри панели.
    if selected or hovered:
        for hx, hy in ((x1, y1), (x2, y2)):
            if not (
                geom.left <= hx <= geom.right and geom.top <= hy <= geom.bottom
            ):
                continue
            painter.save()
            painter.setPen(styles.pen(tl.color, 1.4))
            painter.setBrush(styles.header_pill_fill)
            painter.drawEllipse(QPointF(hx, hy), 3.5, 3.5)
            painter.restore()


def _paint_vline(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    vl,
    ts_x,
    pile_top: float,
    pile_bottom: float,
) -> None:
    styles = ctx.styles
    left = float(ctx.left)
    right = float(ctx.panels[0][1].right())
    x = ts_x(vl.t_ms)
    if x < left - 0.5 or x > right + 0.5:
        return
    selected = scene.selected_id is not None and vl.id == scene.selected_id
    hovered = scene.hover_hit is not None and scene.hover_hit.drawing_id == vl.id
    dot = Qt.PenStyle.SolidLine if (selected or hovered) else Qt.PenStyle.DashLine
    width = 1.8 if (selected or hovered) else 1.1
    painter.save()
    painter.setPen(styles.pen(vl.color, width, dot))
    painter.drawLine(QPointF(x, pile_top), QPointF(x, pile_bottom))
    painter.restore()
    # Тег времени на нижней оси (клип не активен).
    tz = ctx.bundle.params.tz_offset_hours
    text = format_time(int(vl.t_ms), tz, _visible_span_ms(ctx))
    fm = styles.metrics_mono8
    tag_w = float(fm.horizontalAdvance(text)) + 14.0
    tag = QRectF(x - tag_w / 2.0, pile_bottom + 2.0, tag_w, 16.0)
    tag.moveLeft(
        max(
            float(ctx.left),
            min(tag.left(), float(ctx.widget_width) - tag_w - 2.0),
        )
    )
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(styles.fill(vl.color, 235))
    painter.drawRoundedRect(tag, 3.0, 3.0)
    painter.setPen(styles.tag_text_color)
    painter.setFont(styles.mono8)
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)
    painter.restore()


def _paint_pending(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    ts_x,
) -> None:
    pending = scene.pending
    pos = scene.pending_pos
    if pending is None or pos is None:
        return
    if pending.tool != "trend":
        return
    geom = scene.geoms.get(pending.panel_key)
    if geom is None:
        return
    styles = ctx.styles
    x1 = ts_x(pending.t1_ms)
    y1 = geom_value_to_y(geom, pending.v1)
    # Y превью клампится в панель-источник, даже если курсор ушёл по вертикали.
    x2 = max(geom.left, min(geom.right, float(pos.x())))
    y2 = max(geom.top, min(geom.bottom, float(pos.y())))
    painter.save()
    painter.setClipRect(QRectF(geom.left, geom.top, geom.width, geom.height))
    painter.setPen(styles.pen(DEFAULT_DRAW_COLOR, 1.4, Qt.PenStyle.DashLine))
    painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    painter.setBrush(styles.header_pill_fill)
    painter.drawEllipse(QPointF(x1, y1), 3.0, 3.0)
    painter.restore()


def _paint_measure_hud(
    painter: QPainter,
    ctx: RenderContext,
    scene: DrawingScene,
    ts_x,
) -> None:
    stats = scene.measure_stats
    measure = scene.measure
    if stats is None or measure is None:
        return
    styles = ctx.styles
    price_rect = None
    for key, rect in ctx.panels:
        if key == "price":
            price_rect = rect
            break
    if price_rect is None:
        price_rect = ctx.panels[0][1]
    price_geom = scene.geoms.get("price")
    if price_geom is not None:
        band_x = (ts_x(measure.t1_ms), ts_x(measure.t2_ms))
        x, y, w, h = compute_hud_rect(price_geom, band_x=band_x)
    else:
        x = float(price_rect.right()) - HUD_WIDTH - HUD_MARGIN
        y = float(price_rect.top()) + HUD_TOP_MARGIN
        w = HUD_WIDTH
        h = HUD_HEIGHT
    card = QRectF(x, y, w, h)
    painter.save()
    # Карточка не выходит за пределы панели Price.
    painter.setClipRect(price_rect)
    painter.setPen(styles.header_pill_pen)
    painter.setBrush(styles.header_pill_fill)
    painter.drawRoundedRect(card, 4.0, 4.0)
    rows = measure_hud_rows(stats, oi_unit=getattr(ctx, "oi_unit", "coin"))
    pad = HUD_PAD
    label_font = styles.mono7
    value_font = styles.mono7_bold
    fm_label = styles.metrics_mono7
    row_y = card.top() + pad
    for label, value_text, tone in rows:
        painter.setFont(label_font)
        painter.setPen(styles.text_secondary_color)
        painter.drawText(
            QRectF(card.left() + pad, row_y, w * 0.42, HUD_ROW_H),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            label,
        )
        painter.setFont(value_font)
        painter.setPen(_tone_color(ctx, tone))
        value_rect = QRectF(
            card.left() + pad + w * 0.42,
            row_y,
            w - pad * 2.0 - w * 0.42,
            HUD_ROW_H,
        )
        max_w = max(20.0, value_rect.width() - 2.0)
        fm_value = styles.metrics_mono7_bold
        shown = fm_value.elidedText(
            value_text, Qt.TextElideMode.ElideRight, int(max_w)
        )
        painter.drawText(
            value_rect,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            shown,
        )
        row_y += HUD_ROW_H
    # Итоговая строка: бары и длительность.
    summary = measure_hud_summary(stats)
    painter.setFont(label_font)
    painter.setPen(styles.text_muted_color)
    painter.drawText(
        QRectF(card.left() + pad, row_y, w - pad * 2.0, HUD_ROW_H),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        fm_label.elidedText(
            summary, Qt.TextElideMode.ElideRight, int(max(20.0, w - pad * 2.0))
        ),
    )
    painter.restore()
