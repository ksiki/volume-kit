"""Быстрая отрисовка базового слоя: NumPy-растр плотных слоёв + QPainter-обвязка.

Пер-панельный fallback: ``funding`` и панели-заглушки рисуются legacy
QPainter-функциями, остальные (``price``, ``oi`` во всех режимах,
``spot_cvd``, ``fut_cvd``, ``basis``) — вектором в ``ImageBuffer``.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainter

from app.tools.cvd_oi_flow import renderers as R
from app.tools.cvd_oi_flow.headers import oi_pct_bases
from app.tools.cvd_oi_flow.labels import (
    ABSORPTION_BUY_COLOR,
    ABSORPTION_SELL_COLOR,
    BASIS_LINE_COLOR,
    BASIS_NEGATIVE,
    BASIS_POSITIVE,
    FUT_CVD_COLOR,
    OI_AGGREGATE_COLOR,
    REGIME_COLORS,
    SPOT_CVD_COLOR,
    fmt_pct,
    fmt_usd,
)
from app.tools.cvd_oi_flow.lod import (
    column_envelope,
    decimate_candles,
    decimate_histogram,
    decimate_regime_columns,
    dedupe_absorption_columns,
)
from app.tools.cvd_oi_flow.paint_cache import UTC_MARK_COLOR, ZERO_COLOR, PaintStyles
from app.tools.cvd_oi_flow.raster import (
    ImageBuffer,
    blend_spans,
    composite_layer,
    draw_aa_line,
    draw_hline,
    draw_vlines_dashed,
    fill_circle,
    fill_diamonds,
    fill_rect,
    fill_row_runs,
    fill_spans,
    fill_spans_layer,
    pack_argb,
    pack_premul,
    rgb_tuple,
    scratch_layer,
    span_cells,
    thin_line_spans,
)
from app.tools.cvd_oi_flow.scaling import (
    fmt_price,
    value_to_y,
    values_to_y,
    y_bounds_np,
)
from app.ui.theme import PALETTE

FAST_PANEL_KEYS = ("price", "oi", "spot_cvd", "fut_cvd", "basis")
RASTER_MIN_VISIBLE = 300.0
RASTER_MAX_SLOT = 2.5

DashStyle = tuple[int, int]


@dataclass
class PanelJob:
    """Что нужно дорисовать QPainter'ом поверх растра для конкретной панели."""

    key: str
    rect: QRectF
    kind: str  # "raster" | "legacy" | "placeholder"
    low: float = 0.0
    high: float = 0.0
    formatter: Callable[[float, float], str] | None = None
    last_price: float | None = None
    message: str = ""
    notes: list[tuple[QRectF, str]] = field(default_factory=list)


def _cached_attr(ctx, name: str, factory):
    val = getattr(ctx, name, None)
    if val is None:
        val = factory()
        setattr(ctx, name, val)
    return val


def _vis_idx(ctx) -> np.ndarray:
    """??????? ???????? ???? (??? ?? ???? ? ctx)."""
    return _cached_attr(
        ctx, "_r_idx_vis", lambda: np.arange(ctx.first, ctx.last + 1, dtype=np.int64)
    )


def _vis_xs(ctx) -> np.ndarray:
    """?????????? X ???????? ???? (??? ?? ???? ? ctx)."""
    idx = _vis_idx(ctx)
    return _cached_attr(
        ctx, "_r_xs_vis", lambda: ctx.xs_of(idx) if idx.size else np.empty(0)
    )


def _edge_idx(ctx) -> np.ndarray:
    return _cached_attr(
        ctx,
        "_r_idx_edge",
        lambda: np.arange(ctx.edge_first, ctx.edge_last + 1, dtype=np.int64),
    )


def _edge_xs(ctx) -> np.ndarray:
    idx = _edge_idx(ctx)
    return _cached_attr(
        ctx, "_r_xs_edge", lambda: ctx.xs_of(idx) if idx.size else np.empty(0)
    )


def raster_enabled(ctx) -> bool:
    """Быстрый растр для плотных панелей (иначе — нативный QPainter)."""
    return (
        float(ctx.visible_count) > RASTER_MIN_VISIBLE
        or float(ctx.slot) < RASTER_MAX_SLOT
    )


def _dash(dpr: float, on: int = 4, off: int = 2) -> DashStyle:
    return (
        max(2, round(on * dpr)),
        max(1, round(off * dpr)),
    )


def _dash_dot(dpr: float, on: int = 1, off: int = 2) -> DashStyle:
    return (
        max(1, round(on * dpr)),
        max(1, round(off * dpr)),
    )


def _clip_rect(
    rect: QRectF, dpr: float, shape: tuple[int, int]
) -> tuple[int, int, int, int]:
    """(col0, col1, row0, row1) — полуоткрытый физический клип панели."""
    h, w = shape
    c0 = max(0, math.floor(float(rect.left()) * dpr))
    c1 = min(w, math.ceil(float(rect.right()) * dpr))
    r0 = max(0, math.floor(float(rect.top()) * dpr))
    r1 = min(h, math.ceil(float(rect.bottom()) * dpr))
    return c0, c1, r0, r1


def _y_logical(values, rect: QRectF, low: float, high: float) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    top = float(rect.top())
    height = float(rect.height())
    if high <= low:
        return np.full(arr.shape, top + height * 0.5, dtype=np.float64)
    ratio = (arr - low) / (high - low)
    return (top + height) - ratio * height


def _y_row_scalar(
    value: float, rect: QRectF, low: float, high: float, dpr: float
) -> float:
    return float(value_to_y(value, rect, low, high)) * dpr


def _clip_rows(
    top: np.ndarray, bot: np.ndarray, r0: int, r1: int
) -> tuple[np.ndarray, np.ndarray]:
    return np.clip(top, r0, r1), np.clip(bot, r0, r1)


def _unit_cols(cols_log: np.ndarray, dpr: float) -> tuple[np.ndarray, np.ndarray]:
    """Физические колонки для логических юнит-интервалов ``[col, col+1)``.

    Возвращает ``(phys_cols, owner)`` — колонку-владельца (индекс в ``cols_log``).
    """
    if cols_log.size == 0:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty.copy()
    c0 = np.floor(cols_log * dpr + 0.5).astype(np.int64)
    c1 = np.maximum(c0 + 1, np.floor((cols_log + 1.0) * dpr + 0.5).astype(np.int64))
    widths = c1 - c0
    phys, _within, counts_rep = span_cells(c0, widths)
    owner = np.repeat(np.arange(cols_log.size, dtype=np.int64), counts_rep)
    return phys, owner


def _bar_cols(
    x0_log: np.ndarray, width_log, dpr: float
) -> tuple[np.ndarray, np.ndarray]:
    """Физические колонки баров ``[x0, x0+width)``; ``(phys_cols, owner)``."""
    if x0_log.size == 0:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty.copy()
    c0 = np.floor(x0_log * dpr + 0.5).astype(np.int64)
    width_arr = np.broadcast_to(
        np.asarray(width_log, dtype=np.float64), x0_log.shape
    )
    c1 = np.maximum(
        c0 + 1, np.floor((x0_log + width_arr) * dpr + 0.5).astype(np.int64)
    )
    widths = c1 - c0
    phys, _within, counts_rep = span_cells(c0, widths)
    owner = np.repeat(np.arange(x0_log.size, dtype=np.int64), counts_rep)
    return phys, owner


def render_base_raster(
    ctx, buffer: ImageBuffer, dpr: float
) -> list[PanelJob] | None:
    """Растеризовать базовый слой в ``buffer``.

    ``None`` — быстрый путь неприменим (буфер не создан/превышен лимит или
    сработала политика ``raster_enabled``); тогда используется legacy QPainter.
    """
    if not raster_enabled(ctx):
        return None
    w, h = ctx.widget_width, ctx.widget_height
    if w <= 0 or h <= 0:
        return None
    px_w = max(1, round(w * dpr))
    px_h = max(1, round(h * dpr))
    if not buffer.ensure(px_w, px_h, dpr):
        return None
    buf = buffer.array
    buf[:, :] = pack_argb(rgb_tuple(ctx.styles.surface_color))
    ctx.resolved_ranges.clear()
    # Один QPainter на QImage-обёртке буфера: используется только для
    # SourceOver-композита полупрозрачных слоёв (SIMD-blend Qt).
    layer_painter = QPainter(buffer.qimage())
    jobs: list[PanelJob] = []
    try:
        for key, rect in ctx.panels:
            if key == "price":
                jobs.append(_raster_price(ctx, layer_painter, buf, rect, dpr))
            elif key == "oi":
                jobs.append(_raster_oi(ctx, layer_painter, buf, rect, dpr))
            elif key in ("spot_cvd", "fut_cvd"):
                jobs.append(_raster_cvd(ctx, layer_painter, buf, rect, dpr, key))
            elif key == "basis":
                jobs.append(_raster_basis(ctx, layer_painter, buf, rect, dpr))
            else:
                jobs.append(PanelJob(key, rect, "legacy"))
        _raster_time_axis(ctx, buf, dpr)
    finally:
        layer_painter.end()
    return jobs


def _raster_time_axis(ctx, buf: np.ndarray, dpr: float) -> None:
    """Пунктирные вертикальные линии оси времени (поверх данных, в буфер)."""
    if not ctx.panels:
        return
    ticks = R.time_axis_ticks(ctx)
    if not ticks:
        return
    top_row = round(float(ctx.panels[0][1].top()) * dpr)
    axis_row = round(float(ctx.panels[-1][1].bottom()) * dpr)
    if axis_row <= top_row:
        return
    cols_list: list[int] = []
    for _idx, x in ticks:
        lo, hi = thin_line_spans(x * dpr, dpr)
        cols_list.extend(range(lo, hi))
    cols_px = np.array(cols_list, dtype=np.int64)
    dash, gap = _dash_dot(dpr)
    draw_vlines_dashed(
        buf,
        cols_px,
        top_row,
        axis_row,
        rgb_tuple(ctx.styles.qcolor(PALETTE["border"])),
        dash=dash,
        gap=gap,
        origin=float(ctx.panels[0][1].top()) * dpr,
    )


def draw_furniture(painter: QPainter, ctx, jobs: list[PanelJob]) -> None:
    """QPainter-обвязка поверх растра: рамки, подписи, ось времени."""
    styles = ctx.styles
    for job in jobs:
        if job.kind == "placeholder":
            R.draw_placeholder(painter, job.rect, job.message, "", styles)
        elif job.kind == "legacy":
            _draw_legacy_panel(painter, ctx, job.key, job.rect)
        else:
            R.draw_frame_text(
                painter,
                job.rect,
                job.low,
                job.high,
                job.formatter or (lambda v, _step: f"{v:g}"),
                styles,
                right_room=R._axis_room(ctx, job.rect),
            )
            for note_rect, note_text in job.notes:
                painter.save()
                painter.setFont(styles.ui8)
                painter.setPen(styles.text_muted_color)
                painter.drawText(
                    note_rect,
                    R.Qt.AlignmentFlag.AlignLeft | R.Qt.AlignmentFlag.AlignVCenter,
                    note_text,
                )
                painter.restore()
            if job.last_price is not None:
                R._draw_last_price_tag(
                    painter, ctx, job.rect, job.low, job.high, job.last_price
                )
        if not ctx.scale_for(job.key).auto:
            R._draw_manual_indicator(painter, job.rect, styles)
    R.draw_time_axis(painter, ctx, draw_lines=False)


def _draw_legacy_panel(painter: QPainter, ctx, key: str, rect: QRectF) -> None:
    if key == "funding":
        R.draw_funding(painter, ctx, rect)
        return
    if key == "price":
        R.draw_price(painter, ctx, rect)
        R.draw_regime_ribbon(painter, ctx, rect)
        R.draw_absorption_markers(painter, ctx, rect)
        return
    if key == "oi":
        R.draw_oi(painter, ctx, rect)
        return
    if key in ("spot_cvd", "fut_cvd"):
        R.draw_cvd(painter, ctx, rect, key)
        return
    if key == "basis":
        R.draw_basis(painter, ctx, rect)


def _raster_grid(
    buf: np.ndarray,
    rect: QRectF,
    low: float,
    high: float,
    dpr: float,
    styles: PaintStyles,
    *,
    zero_line: bool,
    clip: tuple[int, int, int, int],
) -> None:
    """Горизонтальные линии сетки и пунктирный zero-line в буфер."""
    c0, c1, r0, r1 = clip
    _step, values = R.frame_ticks(low, high)
    grid_rgb = rgb_tuple(styles.qcolor(PALETTE["border"]))
    for value in values:
        y_dev = _y_row_scalar(value, rect, low, high, dpr)
        lo, hi = thin_line_spans(y_dev, dpr)
        for row in range(lo, hi):
            if r0 <= row < r1:
                draw_hline(buf, row, c0, c1, grid_rgb)
    if zero_line and low <= 0.0 <= high:
        y_dev = _y_row_scalar(0.0, rect, low, high, dpr)
        lo, hi = thin_line_spans(y_dev, dpr)
        dash, gap = _dash(dpr)
        for row in range(lo, hi):
            draw_hline(
                buf,
                row,
                c0,
                c1,
                rgb_tuple(styles.qcolor(ZERO_COLOR)),
                dash=dash,
                gap=gap,
                origin=float(rect.left()) * dpr,
            )


def _raster_oi_zone(ctx, buf, rect, dpr, clip) -> list[tuple[QRectF, str]]:
    """Зона «Нет истории OI» + пунктир частичного покрытия (под данными)."""
    notes: list[tuple[QRectF, str]] = []
    bundle = ctx.bundle
    data = ctx.data
    styles = ctx.styles
    c0, c1, r0, r1 = clip
    dash, gap = _dash(dpr)
    boundary = getattr(bundle, "oi_available_from_ms", None)
    if boundary is not None:
        idx = int(np.searchsorted(data.times_ms, int(boundary), side="left"))
        if idx > ctx.first:
            if idx >= ctx.n:
                x_b = float(rect.right()) - 1.0
            else:
                x_b = ctx.x_of(idx) - ctx.slot / 2.0
            x_b = max(float(rect.left()) + 1.0, min(float(rect.right()) - 1.0, x_b))
            zone_width = x_b - float(rect.left())
            if zone_width > 2.0:
                fill = styles.fill(PALETTE["text_muted"], 16)
                cb = round(x_b * dpr)
                fill_rect(
                    buf, c0, min(c1, cb), r0, r1, rgb_tuple(fill), int(fill.alpha())
                )
                zlo, zhi = thin_line_spans(x_b * dpr, dpr)
                draw_vlines_dashed(
                    buf,
                    np.arange(zlo, zhi, dtype=np.int64),
                    r0,
                    r1,
                    rgb_tuple(styles.qcolor(PALETTE["border_strong"])),
                    dash=dash,
                    gap=gap,
                    origin=float(rect.top()) * dpr,
                )
                if zone_width > 64.0:
                    notes.append(
                        (
                            QRectF(
                                float(rect.left()) + 6,
                                float(rect.top()) + 18,
                                zone_width - 10,
                                14,
                            ),
                            "Нет истории OI (>30д)",
                        )
                    )
    partial = getattr(bundle, "oi_partial_before_ms", None)
    if partial is not None:
        idx = int(np.searchsorted(data.times_ms, int(partial), side="left"))
        if ctx.first < idx <= ctx.last:
            x = ctx.x_of(idx) - ctx.slot / 2.0
            if float(rect.left()) + 1.0 < x < float(rect.right()) - 1.0:
                plo, phi = thin_line_spans(x * dpr, dpr)
                color = styles.fill(ZERO_COLOR, 150)
                draw_vlines_dashed(
                    buf,
                    np.arange(plo, phi, dtype=np.int64),
                    r0,
                    r1,
                    rgb_tuple(color),
                    alpha=int(color.alpha()),
                    dash=dash,
                    gap=gap,
                    origin=float(rect.top()) * dpr,
                )
                label = R._partial_label(bundle, int(partial))
                if label:
                    fm = styles.metrics_mono8
                    label_w = min(
                        float(fm.horizontalAdvance(label)) + 6.0,
                        max(20.0, float(rect.width()) * 0.6),
                    )
                    lx = x + 4.0
                    if lx + label_w > float(rect.right()) - 2.0:
                        lx = max(float(rect.left()) + 2.0, x - 4.0 - label_w)
                    notes.append(
                        (
                            QRectF(
                                lx, float(rect.bottom()) - 15.0, label_w, 12.0
                            ),
                            label,
                        )
                    )
    return notes


def _draw_env_line(
    buf: np.ndarray,
    env,
    rgb: tuple[int, int, int],
    width_logical: float,
    dpr: float,
    clip: tuple[int, int, int, int],
    *,
    alpha: int = 255,
) -> None:
    """Нарисовать AA-линию по уже готовой колоночной оболочке."""
    draw_aa_line(
        buf,
        env.cols,
        env.ymin,
        env.ymax,
        rgb,
        float(width_logical) * dpr / 2.0,
        clip_col=(clip[0], clip[1]),
        clip_row=(clip[2], clip[3]),
        alpha=alpha,
    )
    if env.single_x.size:
        fill_circle(
            buf,
            np.rint(env.single_x).astype(np.int64),
            np.rint(env.single_y).astype(np.int64),
            rgb,
            2.2 * dpr,
            alpha=alpha,
        )


def _raster_line(
    buf: np.ndarray,
    xs_log: np.ndarray,
    ys_log: np.ndarray,
    breaks,
    rgb: tuple[int, int, int],
    width_logical: float,
    dpr: float,
    clip: tuple[int, int, int, int],
    *,
    alpha: int = 255,
) -> None:
    """Гэп-фри AA-линия по логическим координатам (column-envelope)."""
    xs_arr = np.asarray(xs_log, dtype=np.float64)
    ys_arr = np.asarray(ys_log, dtype=np.float64)
    if xs_arr.size == 0:
        return
    env = column_envelope(xs_arr * dpr, ys_arr * dpr, breaks)
    _draw_env_line(buf, env, rgb, width_logical, dpr, clip, alpha=alpha)


def _raster_candles(
    buf: np.ndarray,
    x_centers: np.ndarray,
    opens,
    highs,
    lows,
    closes,
    up,
    body_w: float,
    rect: QRectF,
    low: float,
    high: float,
    dpr: float,
    styles: PaintStyles,
    clip: tuple[int, int, int, int],
) -> None:
    """Свечи: тени + тела (1px LOD либо ``clamp(slot*0.62, 1, 12)``)."""
    c0, c1, r0, r1 = clip
    xc_arr = np.asarray(x_centers, dtype=np.float64)
    if xc_arr.size == 0:
        return
    xc = xc_arr * dpr
    y_open = _y_logical(opens, rect, low, high) * dpr
    y_close = _y_logical(closes, rect, low, high) * dpr
    y_high = _y_logical(highs, rect, low, high) * dpr
    y_low = _y_logical(lows, rect, low, high) * dpr
    up_arr = np.asarray(up, dtype=bool)
    ok_col = rgb_tuple(styles.qcolor(PALETTE["ok"]))
    err_col = rgb_tuple(styles.qcolor(PALETTE["err"]))
    fill_alpha = int(styles.fill(PALETTE["ok"], 230).alpha())
    rgba = np.empty((xc_arr.size, 3), dtype=np.int32)
    rgba[:] = np.asarray(ok_col, dtype=np.int32)
    rgba[~up_arr] = np.asarray(err_col, dtype=np.int32)
    packed = np.where(up_arr, pack_argb(ok_col), pack_argb(err_col)).astype(np.uint32)
    np.rint(xc).astype(np.int64)
    # --- тени: колонки по правилу Qt для пера 1 logical px (1–2 device px)
    if dpr <= 1.0:
        wick_pairs = [(np.floor(xc).astype(np.int64), np.ones(xc_arr.size, bool))]
    else:
        wt = xc - dpr * 0.5
        wb = xc + dpr * 0.5
        w0 = np.floor(wt).astype(np.int64)
        wick_pairs = []
        for off in range(3):
            cand = w0 + off
            cov = np.minimum(cand + 1.0, wb) - np.maximum(
                cand.astype(np.float64), wt
            )
            wick_pairs.append((cand, cov >= 0.5))
    w_top = np.floor(np.minimum(y_high, y_low)).astype(np.int64)
    w_bot = np.floor(np.maximum(y_high, y_low)).astype(np.int64) + 1
    w_top, w_bot = _clip_rows(w_top, w_bot, r0, r1)
    for cols, ok in wick_pairs:
        m = ok & (cols >= c0) & (cols < c1) & (w_bot > w_top)
        if m.any():
            fill_spans(buf, cols[m], w_top[m], w_bot[m], packed[m])
    # --- тела (геометрия как у Qt: fillRect + drawRect с пером 1 logical px)
    top_dev = np.minimum(y_open, y_close)
    h_dev = np.maximum(dpr, np.abs(y_close - y_open))
    b_top = np.floor(top_dev - 0.5 * dpr + 0.5).astype(np.int64)
    b_bot = np.floor(top_dev + h_dev + 0.5 * dpr + 0.5).astype(np.int64)
    b_bot = np.maximum(b_bot, b_top + 1)
    b_top, b_bot = _clip_rows(b_top, b_bot, r0, r1)
    x0_log = xc_arr - float(body_w) / 2.0
    c_left = np.floor((x0_log - 0.5) * dpr + 0.5).astype(np.int64)
    c_right = np.floor((x0_log + float(body_w) + 0.5) * dpr + 0.5).astype(
        np.int64
    )
    c_right = np.maximum(c_right, c_left + 1)
    width_cols = c_right - c_left
    thin_body = width_cols <= 3
    # Узкие тела: обводка пера закрывает заливку целиком → сплошной цвет пера.
    max_w = int(width_cols.max()) if width_cols.size else 0
    if max_w > 0:
        offs_mat = np.tile(np.arange(max_w, dtype=np.int64), width_cols.size)
        all_owner = np.repeat(
            np.arange(width_cols.size, dtype=np.int64), max_w
        )
        valid = width_cols[all_owner] > offs_mat
        all_owner = all_owner[valid]
        all_phys = c_left[all_owner] + offs_mat[valid]
        t = b_top[all_owner]
        b = b_bot[all_owner]
        inb = (all_phys >= c0) & (all_phys < c1) & (b > t)
        core = (
            (~thin_body[all_owner])
            & (all_phys != c_left[all_owner])
            & (all_phys != c_right[all_owner] - 1)
        )
        pen_mask = inb & ~core
        fill_mask = inb & core
        if pen_mask.any():
            fill_spans(
                buf,
                all_phys[pen_mask],
                t[pen_mask],
                b[pen_mask],
                packed[all_owner[pen_mask]],
            )
        if fill_mask.any():
            blend_spans(
                buf,
                all_phys[fill_mask],
                t[fill_mask],
                b[fill_mask],
                rgba[all_owner[fill_mask]],
                fill_alpha,
            )
    wide = ~thin_body
    if wide.any():
        wi = np.flatnonzero(wide)
        width_w = width_cols[wi]
        mh = (c_left[wi] < c1) & (c_right[wi] > c0) & (b_bot[wi] > b_top[wi])
        if mh.any():
            x0c = np.clip(c_left[wi][mh], c0, max(c0, c1 - 1))
            wc = np.minimum(width_w[mh], c1 - x0c)
            fill_row_runs(buf, x0c, wc, b_top[wi][mh], packed[wi][mh])
            fill_row_runs(buf, x0c, wc, b_bot[wi][mh] - 1, packed[wi][mh])


def _raster_regime(ctx, painter, buf, rect, dpr, clip) -> None:
    """Лента режима потока (5px внизу панели Price) поверх данных."""
    if not ctx.show_regime or ctx.n <= 0:
        return
    data = ctx.data
    styles = ctx.styles
    codes = data.regime_codes()
    if codes.size != ctx.n:
        return
    first, last = ctx.first, ctx.last
    if last < first:
        return
    c0, c1, r0, r1 = clip
    y_top = float(rect.bottom()) - 5.0
    strip_h = 5.0
    tr0 = max(r0, int(np.floor(y_top * dpr + 0.5)))
    tr1 = min(r1, int(np.floor((y_top + strip_h) * dpr + 0.5)))
    if tr1 <= tr0:
        return
    idx = _vis_idx(ctx)
    xs = _vis_xs(ctx)
    if ctx.slot < 1.0:
        cols_log, picked = decimate_regime_columns(
            codes[idx], np.floor(xs).astype(np.int64)
        )
        if cols_log.size == 0:
            return
        phys, owner = _unit_cols(cols_log.astype(np.float64), dpr)
    else:
        local = codes[idx]
        keep = local != 0
        if not keep.any():
            return
        step = max(1.0, ctx.slot)
        phys, owner = _bar_cols(xs[keep] - ctx.slot / 2.0, step, dpr)
        picked = local[keep]
    if phys.size == 0:
        return
    m = (phys >= c0) & (phys < c1)
    if not m.any():
        return
    phys = phys[m]
    owners = picked[owner[m]]
    layer_h = tr1 - tr0
    layer = scratch_layer(layer_h, c1 - c0)
    for code in np.unique(owners):
        color_hex = REGIME_COLORS.get(int(code))
        if color_hex is None:
            continue
        premul = pack_premul(rgb_tuple(styles.qcolor(color_hex)), 165)
        cols_local = phys[owners == code] - c0
        fill_spans_layer(
            layer,
            cols_local,
            np.zeros(cols_local.size, dtype=np.int32),
            np.full(cols_local.size, layer_h, dtype=np.int32),
            premul,
        )
    composite_layer(painter, layer, c0, tr0)


def _raster_absorption(ctx, buf, rect, low, high, dpr, clip) -> None:
    """Ромбы абсорбции (NumPy-заливка, alpha 235) поверх данных."""
    if not ctx.show_absorption or ctx.n <= 0:
        return
    data = ctx.data
    styles = ctx.styles
    flags, side, strength = data.absorption()
    if flags.size != ctx.n or side.size != ctx.n:
        return
    first, last = ctx.first, ctx.last
    if last < first:
        return
    idx = _vis_idx(ctx)
    active = flags[idx] & (side[idx] != 0)
    if not active.any():
        return
    xs = _vis_xs(ctx)
    if ctx.slot < 1.0:
        cols_log = np.floor(xs).astype(np.int64)
        sel = dedupe_absorption_columns(
            flags[idx], side[idx], strength[idx], cols_log
        )
    else:
        sel = np.flatnonzero(active)
    if sel.size == 0:
        return
    bar_i = idx[sel]
    s = side[bar_i].astype(np.int64)
    y_val = np.where(s < 0, data.low[bar_i], data.high[bar_i])
    fin = np.isfinite(y_val)
    if not fin.any():
        return
    s = s[fin]
    y_val = y_val[fin]
    x_sel = xs[sel][fin]
    n_sel = s.size
    y_log = _y_logical(y_val, rect, low, high) + np.where(s < 0, 5.0, -5.0)
    y_min = float(rect.top()) + 18.0
    y_max = float(rect.bottom()) - 8.0
    y_log = np.clip(y_log, y_min, y_max)
    col_px = np.rint(x_sel * dpr).astype(np.int64)
    row_px = np.rint(y_log * dpr).astype(np.int64)
    c0, c1, _r0, _r1 = clip
    m = (col_px >= c0) & (col_px < c1)
    if not m.any():
        return
    rgb = np.empty((n_sel, 3), dtype=np.int32)
    rgb[:] = np.asarray(
        rgb_tuple(styles.qcolor(ABSORPTION_BUY_COLOR)), dtype=np.int32
    )
    rgb[s < 0] = np.asarray(
        rgb_tuple(styles.qcolor(ABSORPTION_SELL_COLOR)), dtype=np.int32
    )
    col_m = col_px[m]
    row_m = row_px[m]
    rgb_m = rgb[m]
    side_m = s[m] < 0
    for mask_side in (side_m, ~side_m):
        if not mask_side.any():
            continue
        first = int(np.flatnonzero(mask_side)[0])
        fill_diamonds(
            buf,
            col_m[mask_side],
            row_m[mask_side],
            (int(rgb_m[first, 0]), int(rgb_m[first, 1]), int(rgb_m[first, 2])),
            235,
            3.2 * dpr,
        )


def _raster_delta_band(
    ctx,
    painter,
    buf,
    rect,
    dpr,
    clip,
    delta_values,
    *,
    baseline_frac: float,
    half_frac: float,
    bar_width_frac: float = 0.62,
) -> None:
    """Полупрозрачная полоса Δ в нижней части панели (alpha 85, под линией)."""
    if float(rect.height()) < 48.0 or ctx.n <= 0:
        return
    _first, _last = ctx.first, ctx.last
    idx = _vis_idx(ctx)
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
    h = float(rect.height())
    baseline_log = float(rect.bottom()) - baseline_frac * h
    half = half_frac * h
    c0, c1, r0, r1 = clip
    dash, gap = _dash_dot(dpr)
    b_lo, b_hi = thin_line_spans(baseline_log * dpr, dpr)
    for b_row in range(b_lo, b_hi):
        if r0 <= b_row < r1:
            draw_hline(
                buf,
                b_row,
                c0,
                c1,
                rgb_tuple(styles.qcolor(ZERO_COLOR)),
                dash=dash,
                gap=gap,
                origin=float(rect.left()) * dpr,
            )
    xs = _vis_xs(ctx)
    up_rgb = rgb_tuple(styles.qcolor(PALETTE["ok"]))
    dn_rgb = rgb_tuple(styles.qcolor(PALETTE["err"]))
    alpha = int(styles.fill(PALETTE["ok"], 85).alpha())
    prem_up = pack_premul(up_rgb, alpha)
    prem_dn = pack_premul(dn_rgb, alpha)
    zero_row_val = round(baseline_log * dpr)
    # Слой = узкая полоса вокруг baseline (ровно покрывает бары).
    layer_half = round(half * dpr) + 2
    band_row0 = max(r0, zero_row_val - layer_half)
    band_row1 = min(r1, zero_row_val + layer_half)
    if band_row1 <= band_row0:
        return
    layer = scratch_layer(band_row1 - band_row0, c1 - c0)
    wrote = False
    if ctx.is_decimated:
        lod = decimate_histogram(xs, window)
        if lod.cols.size == 0:
            return
        cols_log = lod.cols.astype(np.float64)
        phys, owner = _unit_cols(cols_log, dpr)
        if phys.size == 0:
            return
        m = (phys >= c0) & (phys < c1)
        if not m.any():
            return
        ph = phys[m]
        ow = owner[m]
        up_m = lod.up > 0.0
        if up_m.any():
            amp = np.where(up_m, np.minimum(1.0, lod.up / scale) * half, 0.0)
            rect_top = baseline_log - amp
            rect_h = np.maximum(1.0, amp)
            top_r = np.floor(rect_top * dpr + 0.5).astype(np.int64)
            bot_r = np.floor((rect_top + rect_h) * dpr + 0.5).astype(np.int64)
            mu = up_m[ow]
            if mu.any():
                t, b = _clip_rows(
                    top_r[ow[mu]], bot_r[ow[mu]], band_row0, band_row1
                )
                k = b > t
                if k.any():
                    fill_spans_layer(
                        layer,
                        ph[mu][k] - c0,
                        t[k] - band_row0,
                        b[k] - band_row0,
                        prem_up,
                    )
                    wrote = True
        dn_m = lod.down < 0.0
        if dn_m.any():
            amp = np.where(dn_m, np.minimum(1.0, -lod.down / scale) * half, 0.0)
            rect_h = np.maximum(1.0, amp)
            top_r = np.full(lod.cols.size, zero_row_val, dtype=np.int64)
            bot_r = np.floor((baseline_log + rect_h) * dpr + 0.5).astype(np.int64)
            md = dn_m[ow]
            if md.any():
                t, b = _clip_rows(
                    top_r[ow[md]], bot_r[ow[md]], band_row0, band_row1
                )
                k = b > t
                if k.any():
                    fill_spans_layer(
                        layer,
                        ph[md][k] - c0,
                        t[k] - band_row0,
                        b[k] - band_row0,
                        prem_dn,
                    )
                    wrote = True
    else:
        bar_w = max(1.0, min(8.0, ctx.slot * bar_width_frac))
        fin = np.isfinite(window)
        fin_vals = np.where(fin, window, 0.0)
        up_m = fin & (fin_vals > 0.0)
        dn_m = fin & (fin_vals < 0.0)
        phys, owner = _bar_cols(xs - bar_w / 2.0, bar_w, dpr)
        if phys.size == 0:
            return
        m = (phys >= c0) & (phys < c1)
        if not m.any():
            return
        ph = phys[m]
        ow = owner[m]
        amp_all = np.minimum(1.0, np.abs(fin_vals) / scale) * half
        rect_h = np.maximum(1.0, amp_all)
        top_up = baseline_log - amp_all
        top_r_up = np.floor(top_up * dpr + 0.5).astype(np.int64)
        bot_r_up = np.floor((top_up + rect_h) * dpr + 0.5).astype(np.int64)
        top_r_dn = np.full(fin_vals.size, zero_row_val, dtype=np.int64)
        bot_r_dn = np.floor((baseline_log + rect_h) * dpr + 0.5).astype(np.int64)
        sides = (
            (up_m, prem_up, top_r_up, bot_r_up),
            (dn_m, prem_dn, top_r_dn, bot_r_dn),
        )
        for side_m, prem, top_arr, bot_arr in sides:
            if not side_m.any():
                continue
            ms = side_m[ow]
            if not ms.any():
                continue
            t, b = _clip_rows(
                top_arr[ow[ms]], bot_arr[ow[ms]], band_row0, band_row1
            )
            k = b > t
            if k.any():
                fill_spans_layer(
                    layer,
                    ph[ms][k] - c0,
                    t[k] - band_row0,
                    b[k] - band_row0,
                    prem,
                )
                wrote = True
    if wrote:
        composite_layer(painter, layer, c0, band_row0)


def _raster_price(ctx, painter, buf, rect, dpr) -> PanelJob:
    """Панель Price: свечи/линия + regime ribbon + absorption (в растре)."""
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    highs = data.high[first : last + 1]
    lows = data.low[first : last + 1]
    bounds = y_bounds_np(np.concatenate((highs, lows)), pad_ratio=0.07)
    if bounds is not None:
        bounds = ctx.resolve_range("price", bounds)
    if bounds is None:
        return PanelJob("price", rect, "placeholder", message="Нет данных цены")
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=False, clip=clip)
    top, height = float(rect.top()), float(rect.height())
    idx = _edge_idx(ctx)
    xs = _edge_xs(ctx)
    if ctx.price_mode == "line":
        ys = values_to_y(data.close[idx], top, height, low, high)
        _raster_line(
            buf,
            xs,
            ys,
            None,
            rgb_tuple(styles.qcolor(PALETTE["accent"])),
            1.6,
            dpr,
            clip,
        )
    else:
        opens = data.open[idx]
        highs_v = data.high[idx]
        lows_v = data.low[idx]
        closes = data.close[idx]
        if ctx.is_decimated:
            lod_c = decimate_candles(xs, opens, highs_v, lows_v, closes)
            _raster_candles(
                buf,
                lod_c.cols.astype(np.float64) + 0.5,
                lod_c.open,
                lod_c.high,
                lod_c.low,
                lod_c.close,
                lod_c.up,
                1.0,
                rect,
                low,
                high,
                dpr,
                styles,
                clip,
            )
        else:
            body_w = max(1.0, min(12.0, ctx.slot * 0.62))
            _raster_candles(
                buf,
                xs,
                opens,
                highs_v,
                lows_v,
                closes,
                closes >= opens,
                body_w,
                rect,
                low,
                high,
                dpr,
                styles,
                clip,
            )
    if ctx.show_regime:
        _raster_regime(ctx, painter, buf, rect, dpr, clip)
    if ctx.show_absorption:
        _raster_absorption(ctx, buf, rect, low, high, dpr, clip)
    last_close = float(data.close[ctx.n - 1]) if ctx.n > 0 else float("nan")
    return PanelJob(
        "price",
        rect,
        "raster",
        low=low,
        high=high,
        formatter=lambda v, step: fmt_price(v, step),
        last_price=last_close if math.isfinite(last_close) else None,
    )


def _raster_zero_histogram(
    ctx,
    painter,
    buf,
    rect,
    dpr,
    clip,
    xs: np.ndarray,
    vals: np.ndarray,
    low: float,
    high: float,
    styles: PaintStyles,
) -> None:
    """Гистограмма OI Δ от нуля (alpha 205) через ARGB-слой + Qt SourceOver."""
    c0, c1, r0, r1 = clip
    top, height = float(rect.top()), float(rect.height())
    zero_log = float(value_to_y(0.0, rect, low, high))
    up_rgb = rgb_tuple(styles.qcolor(PALETTE["ok"]))
    dn_rgb = rgb_tuple(styles.qcolor(PALETTE["err"]))
    alpha = int(styles.fill(PALETTE["ok"], 205).alpha())
    prem_up = pack_premul(up_rgb, alpha)
    prem_dn = pack_premul(dn_rgb, alpha)
    layer = scratch_layer(r1 - r0, c1 - c0)
    wrote = False
    if ctx.is_decimated:
        lod = decimate_histogram(xs, vals)
        if lod.cols.size == 0:
            return
        phys, owner = _unit_cols(lod.cols.astype(np.float64), dpr)
        if phys.size == 0:
            return
        m = (phys >= c0) & (phys < c1)
        if not m.any():
            return
        ph = phys[m]
        ow = owner[m]
        for mask_up, series in ((True, lod.up), (False, lod.down)):
            y_log = values_to_y(series, top, height, low, high)
            sel_m = lod.up > 0.0 if mask_up else lod.down < 0.0
            if not sel_m.any():
                continue
            if mask_up:
                bar_h = np.maximum(1.0, zero_log - y_log)
                top_r = np.floor((zero_log - bar_h) * dpr + 0.5).astype(np.int64)
                bot_r = np.floor(zero_log * dpr + 0.5).astype(np.int64)
            else:
                bar_h = np.maximum(1.0, y_log - zero_log)
                top_r = np.floor(zero_log * dpr + 0.5).astype(np.int64)
                bot_r = np.floor((zero_log + bar_h) * dpr + 0.5).astype(np.int64)
            prem = prem_up if mask_up else prem_dn
            mm = sel_m[ow]
            if mm.any():
                t, b = _clip_rows(top_r[ow[mm]], bot_r[ow[mm]], r0, r1)
                k = b > t
                if k.any():
                    fill_spans_layer(
                        layer, ph[mm][k] - c0, t[k] - r0, b[k] - r0, prem
                    )
                    wrote = True
    else:
        bar_w = max(2.0, min(10.0, ctx.slot * 0.62))
        fin = np.isfinite(vals)
        if not fin.any():
            return
        xs_f = xs[fin]
        vals_f = vals[fin]
        y_log = values_to_y(vals_f, top, height, low, high)
        top_log = np.minimum(y_log, zero_log)
        h_log = np.maximum(1.0, np.abs(y_log - zero_log))
        top_r = np.floor(top_log * dpr + 0.5).astype(np.int64)
        bot_r = np.floor((top_log + h_log) * dpr + 0.5).astype(np.int64)
        up_m = vals_f >= 0.0
        phys, owner = _bar_cols(xs_f - bar_w / 2.0, bar_w, dpr)
        if phys.size == 0:
            return
        m = (phys >= c0) & (phys < c1)
        if not m.any():
            return
        ph = phys[m]
        ow = owner[m]
        mu = up_m[ow]
        for mask_side, prem in ((mu, prem_up), (~mu, prem_dn)):
            if mask_side.any():
                t, b = _clip_rows(
                    top_r[ow[mask_side]], bot_r[ow[mask_side]], r0, r1
                )
                k = b > t
                if k.any():
                    fill_spans_layer(
                        layer,
                        ph[mask_side][k] - c0,
                        t[k] - r0,
                        b[k] - r0,
                        prem,
                    )
                    wrote = True
    if wrote:
        composite_layer(painter, layer, c0, r0)


def _raster_oi(ctx, painter, buf, rect, dpr) -> PanelJob:
    if ctx.bundle is None:
        return PanelJob("oi", rect, "legacy")
    if ctx.oi_mode == "delta":
        return _raster_oi_delta(ctx, painter, buf, rect, dpr)
    if ctx.oi_mode == "line_delta":
        if ctx.oi_show_exchanges:
            return _raster_oi_pct_lines(ctx, buf, rect, dpr)
        return _raster_oi_line_delta(ctx, painter, buf, rect, dpr)
    if ctx.oi_show_exchanges:
        return _raster_oi_pct_lines(ctx, buf, rect, dpr)
    return _raster_oi_absolute(ctx, buf, rect, dpr)


def _oi_line_job(ctx, rect, low, high, formatter) -> PanelJob:
    return PanelJob(
        "oi", rect, "raster", low=low, high=high, formatter=formatter
    )


def _raster_oi_absolute(ctx, buf, rect, dpr) -> PanelJob:
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    values = R._oi_total_array(ctx)
    window = values[first : last + 1]
    bounds = y_bounds_np(window, pad_ratio=0.07)
    if bounds is not None:
        bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        return PanelJob("oi", rect, "placeholder", message="OI недоступен")
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=False, clip=clip)
    notes = _raster_oi_zone(ctx, buf, rect, dpr, clip)
    top, height = float(rect.top()), float(rect.height())
    idx = _edge_idx(ctx)
    xs = _edge_xs(ctx)
    ys = values_to_y(values[idx], top, height, low, high)
    _raster_line(
        buf,
        xs,
        ys,
        None,
        rgb_tuple(styles.qcolor(OI_AGGREGATE_COLOR)),
        1.7,
        dpr,
        clip,
    )
    job = _oi_line_job(
        ctx,
        rect,
        low,
        high,
        lambda v, step: R._fmt_oi_unit(v, ctx.oi_unit, signed=False),
    )
    job.notes = notes
    return job


def _raster_oi_pct_lines(ctx, buf, rect, dpr) -> PanelJob:
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    series = oi_pct_bases(data, ctx.bundle, first, last, oi_unit=ctx.oi_unit)
    transformed: list[tuple[str, float, np.ndarray]] = []
    collected: list[np.ndarray] = []
    for _label, _exchange, color, width, _base, full in series:
        part = full[first : last + 1]
        part = part[np.isfinite(part)]
        if part.size == 0:
            continue
        collected.append(part)
        transformed.append((color, width, full))
    if not collected:
        return PanelJob("oi", rect, "placeholder", message="OI недоступен")
    bounds = y_bounds_np(
        np.concatenate(collected), include_zero=True, pad_ratio=0.09
    )
    if bounds is not None:
        bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        return PanelJob("oi", rect, "placeholder", message="OI недоступен")
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=True, clip=clip)
    notes = _raster_oi_zone(ctx, buf, rect, dpr, clip)
    top, height = float(rect.top()), float(rect.height())
    idx = _edge_idx(ctx)
    xs = _edge_xs(ctx)
    for color, width, full in transformed:
        ys = values_to_y(full[idx], top, height, low, high)
        _raster_line(
            buf,
            xs,
            ys,
            None,
            rgb_tuple(styles.qcolor(color)),
            width,
            dpr,
            clip,
        )
    job = _oi_line_job(
        ctx, rect, low, high, lambda v, step: fmt_pct(v, 2)
    )
    job.notes = notes
    return job


def _raster_oi_line_delta(ctx, painter, buf, rect, dpr) -> PanelJob:
    """OI-линия + полоса ΔOI (``line_delta``)."""
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    values = R._oi_total_array(ctx)
    window = values[first : last + 1]
    bounds = y_bounds_np(window, pad_ratio=0.07)
    if bounds is not None:
        bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        return PanelJob("oi", rect, "placeholder", message="OI недоступен")
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=False, clip=clip)
    notes = _raster_oi_zone(ctx, buf, rect, dpr, clip)
    _raster_delta_band(
        ctx,
        painter,
        buf,
        rect,
        dpr,
        clip,
        R._oi_delta_array(ctx),
        baseline_frac=0.16,
        half_frac=0.15,
    )
    top, height = float(rect.top()), float(rect.height())
    idx = _edge_idx(ctx)
    xs = _edge_xs(ctx)
    ys = values_to_y(values[idx], top, height, low, high)
    _raster_line(
        buf,
        xs,
        ys,
        None,
        rgb_tuple(styles.qcolor(OI_AGGREGATE_COLOR)),
        1.7,
        dpr,
        clip,
    )
    job = _oi_line_job(
        ctx,
        rect,
        low,
        high,
        lambda v, step: R._fmt_oi_unit(v, ctx.oi_unit, signed=False),
    )
    job.notes = notes
    return job


def _raster_oi_delta(ctx, painter, buf, rect, dpr) -> PanelJob:
    """Режим ``delta``: гистограмма ΔOI от нуля (+ линии бирж при exchanges)."""
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    active = R._oi_exchanges(ctx)
    exch_map = R._oi_exchange_map(ctx)
    exchange_series: list[tuple[str, np.ndarray, str]] = []
    if ctx.oi_show_exchanges:
        for ex in active:
            arr = exch_map.get(ex)
            if arr is None:
                continue
            exchange_series.append(
                (
                    R.EXCHANGE_SHORT.get(ex, ex),
                    R._delta_array(arr),
                    R.EXCHANGE_COLORS.get(ex, PALETTE["text_muted"]),
                )
            )
    collected: list[np.ndarray] = []
    agg_delta = R._oi_delta_array(ctx)
    agg_window = agg_delta[first : last + 1]
    agg_finite = agg_window[np.isfinite(agg_window)]
    if agg_finite.size:
        collected.append(agg_finite)
    for _label, delta, _color in exchange_series:
        part = delta[first : last + 1]
        part = part[np.isfinite(part)]
        if part.size:
            collected.append(part)
    values = (
        np.concatenate(collected)
        if collected
        else np.empty(0, dtype=np.float64)
    )
    bounds = y_bounds_np(values, include_zero=True, pad_ratio=0.10)
    if bounds is not None:
        bounds = ctx.resolve_range("oi", bounds)
    if bounds is None:
        return PanelJob("oi", rect, "placeholder", message="OI недоступен")
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=True, clip=clip)
    notes = _raster_oi_zone(ctx, buf, rect, dpr, clip)
    idx = _vis_idx(ctx)
    xs = _vis_xs(ctx)
    _raster_zero_histogram(
        ctx, painter, buf, rect, dpr, clip, xs, agg_delta[idx], low, high, styles
    )
    top, height = float(rect.top()), float(rect.height())
    edge_idx = _edge_idx(ctx)
    xs_edge = _edge_xs(ctx)
    for _label, delta, color in exchange_series:
        ys = values_to_y(delta[edge_idx], top, height, low, high)
        _raster_line(
            buf,
            xs_edge,
            ys,
            None,
            rgb_tuple(styles.qcolor(color)),
            1.1,
            dpr,
            clip,
        )
    job = PanelJob(
        "oi",
        rect,
        "raster",
        low=low,
        high=high,
        formatter=lambda v, step: R._fmt_oi_unit(v, ctx.oi_unit, signed=True),
    )
    job.notes = notes
    return job


def _raster_cvd(ctx, painter, buf, rect, dpr, key: str) -> PanelJob:
    """Панель Spot/Futures CVD: Bar Delta полоса + M4-линия (AA растр)."""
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
        getattr(getattr(ctx.bundle, "params", None), "cvd_mode", "window")
        or "window"
    ).lower()
    anchor_index = (
        R.index_for_ts(data.times_ms, ctx.cvd_anchor_ts_ms)
        if cvd_mode in ("window", "visible")
        else None
    )
    offset = 0.0
    if anchor_index is not None:
        offset = R.rebase_at_index(values_arr, delta_arr, anchor_index)
    elif cvd_mode == "visible":
        offset = R.rebase_visible(values_arr, delta_arr, first, last)
    display_arr = values_arr - offset if offset != 0.0 else values_arr
    window = display_arr[first : last + 1]
    bounds = y_bounds_np(window, pad_ratio=0.07)
    if bounds is not None:
        bounds = ctx.resolve_range(key, bounds)
    if bounds is None:
        if key == "spot_cvd" and not ctx.bundle.spot_available:
            message = "Binance Spot: спот-пара не найдена"
        else:
            message = f"Нет данных {title.split(' (')[0]}"
        return PanelJob(key, rect, "placeholder", message=message)
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    _c0, _c1, r0, r1 = clip
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=True, clip=clip)
    dash, gap = _dash(dpr)
    if anchor_index is not None and first <= anchor_index <= last:
        alo, ahi = thin_line_spans(ctx.x_of(anchor_index) * dpr, dpr)
        draw_vlines_dashed(
            buf,
            np.arange(alo, ahi, dtype=np.int64),
            r0,
            r1,
            rgb_tuple(styles.qcolor(PALETTE["accent"])),
            dash=dash,
            gap=gap,
            origin=float(rect.top()) * dpr,
        )
    if cvd_mode in ("utc", "week"):
        start_i = max(1, first)
        end_i = min(last, ctx.n - 1)
        if end_i >= start_i:
            idxs = np.arange(start_i, end_i + 1, dtype=np.int64)
            sel = idxs[breaks[idxs]]
            if sel.size:
                base_cols = ctx.xs_of(sel) * dpr
                cols_px_list: list[int] = []
                for x_dev in base_cols:
                    ulo, uhi = thin_line_spans(float(x_dev), dpr)
                    cols_px_list.extend(range(ulo, uhi))
                cols_px = np.array(cols_px_list, dtype=np.int64)
                draw_vlines_dashed(
                    buf,
                    cols_px,
                    r0,
                    r1,
                    rgb_tuple(styles.qcolor(UTC_MARK_COLOR)),
                    dash=dash,
                    gap=gap,
                    origin=float(rect.top()) * dpr,
                )
    if ctx.show_bar_delta:
        _raster_delta_band(
            ctx,
            painter,
            buf,
            rect,
            dpr,
            clip,
            delta_arr,
            baseline_frac=0.16,
            half_frac=0.14,
            bar_width_frac=0.62,
        )
    top, height = float(rect.top()), float(rect.height())
    edge_idx = _edge_idx(ctx)
    xs = _edge_xs(ctx)
    ys = values_to_y(display_arr[edge_idx], top, height, low, high)
    br = None
    if breaks is not None:
        br_arr = np.asarray(breaks, dtype=bool)
        if br_arr.size == ctx.n:
            br = br_arr[edge_idx]
    _raster_line(
        buf,
        xs,
        ys,
        br,
        rgb_tuple(styles.qcolor(color)),
        1.65,
        dpr,
        clip,
    )
    return PanelJob(
        key,
        rect,
        "raster",
        low=low,
        high=high,
        formatter=lambda v, step: fmt_usd(v, signed=True),
    )


def _raster_basis(ctx, painter, buf, rect, dpr) -> PanelJob:
    """Basis / Premium: заливка контанго/бэквордации (alpha 45) + линия."""
    data = ctx.data
    styles = ctx.styles
    first, last = ctx.first, ctx.last
    if not data.basis_available or data.premium_basis.size != ctx.n:
        return PanelJob(
            "basis", rect, "placeholder", message="Basis / Premium недоступен"
        )
    window = data.premium_basis[first : last + 1]
    bounds = y_bounds_np(window, include_zero=True, pad_ratio=0.12)
    if bounds is not None:
        bounds = ctx.resolve_range("basis", bounds)
    if bounds is None:
        return PanelJob(
            "basis", rect, "placeholder", message="Basis / Premium недоступен"
        )
    low, high = bounds
    clip = _clip_rect(rect, dpr, buf.shape)
    c0, c1, r0, r1 = clip
    _raster_grid(buf, rect, low, high, dpr, styles, zero_line=True, clip=clip)
    edge_idx = _edge_idx(ctx)
    top, height = float(rect.top()), float(rect.height())
    if edge_idx.size:
        xs_edge = _edge_xs(ctx)
        ys_edge = values_to_y(
            data.premium_basis[edge_idx], top, height, low, high
        )
        # Единая оболочка на заливку и линию (минус один проход).
        env = column_envelope(xs_edge * dpr, ys_edge * dpr, None)
        if env.cols.size:
            cols = env.cols
            m = (cols >= c0) & (cols < c1)
            if m.any():
                cc = cols[m]
                y_zero_log = float(value_to_y(0.0, rect, low, high))
                zero_row = round(y_zero_log * dpr)
                r_lo = np.floor(env.ymin[m]).astype(np.int64)
                r_hi = np.floor(env.ymax[m]).astype(np.int64) + 1
                # Позитивная часть (выше нулевой) и негативная (ниже) — площадь
                # между кривой и нулевой линией в каждой колонке.
                pos_top, pos_bot = _clip_rows(
                    r_lo, np.maximum(r_lo, zero_row), r0, r1
                )
                layer = scratch_layer(r1 - r0, c1 - c0)
                prem_pos = pack_premul(
                    rgb_tuple(styles.qcolor(BASIS_POSITIVE)),
                    int(styles.fill(BASIS_POSITIVE, 45).alpha()),
                )
                prem_neg = pack_premul(
                    rgb_tuple(styles.qcolor(BASIS_NEGATIVE)),
                    int(styles.fill(BASIS_NEGATIVE, 45).alpha()),
                )
                wrote = False
                k = pos_bot > pos_top
                if k.any():
                    fill_spans_layer(
                        layer,
                        cc[k] - c0,
                        pos_top[k] - r0,
                        pos_bot[k] - r0,
                        prem_pos,
                    )
                    wrote = True
                neg_top, neg_bot = _clip_rows(
                    np.minimum(r_hi, zero_row), r_hi, r0, r1
                )
                k = neg_bot > neg_top
                if k.any():
                    fill_spans_layer(
                        layer,
                        cc[k] - c0,
                        neg_top[k] - r0,
                        neg_bot[k] - r0,
                        prem_neg,
                    )
                    wrote = True
                if wrote:
                    composite_layer(painter, layer, c0, r0)
        _draw_env_line(
            buf,
            env,
            rgb_tuple(styles.qcolor(BASIS_LINE_COLOR)),
            1.4,
            dpr,
            clip,
        )
    return PanelJob(
        "basis",
        rect,
        "raster",
        low=low,
        high=high,
        formatter=lambda v, step: fmt_pct(v, 3),
    )
