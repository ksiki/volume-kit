"""Пиксельно-колоночная децимация (LOD) для рендера CVD & OI Flow.

Модуль не зависит от Qt; вся математика строго в float64.
Порог LOD — ширина слота меньше 1 пикселя (``LOD_SLOT_MIN_PX``).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

LOD_SLOT_MIN_PX = 1.0


def should_decimate(visible_count: float, plot_width_px: float) -> bool:
    """True, когда ширина слота меньше 1.0 px (видимых баров больше ширины)."""
    width = float(plot_width_px)
    count = float(visible_count)
    if width <= 0.0 or count <= 0.0:
        return False
    return (width / count) < LOD_SLOT_MIN_PX


def x_coords(indices, start: float, slot: float, left: float) -> np.ndarray:
    """Векторные X-координаты баров: ``left + (idx - start + 0.5) * slot``."""
    idx = np.asarray(indices, dtype=np.float64)
    return float(left) + (idx - float(start) + 0.5) * float(slot)


@dataclass
class CandleLOD:
    cols: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    up: np.ndarray


def decimate_candles(
    xs: np.ndarray,
    open_a: np.ndarray,
    high_a: np.ndarray,
    low_a: np.ndarray,
    close_a: np.ndarray,
) -> CandleLOD:
    """Агрегирует свечи по целой пиксельной колонке ``col = floor(x)``.

    open — первый бар колонки, high — максимум, low — минимум, close — последний;
    ``up = close >= open`` (направление агрегированного тела).
    """
    xs_arr = np.asarray(xs, dtype=np.float64)
    open_arr = np.asarray(open_a, dtype=np.float64)
    high_arr = np.asarray(high_a, dtype=np.float64)
    low_arr = np.asarray(low_a, dtype=np.float64)
    close_arr = np.asarray(close_a, dtype=np.float64)
    if xs_arr.size == 0:
        empty = np.empty(0, dtype=np.float64)
        return CandleLOD(
            np.empty(0, dtype=np.int64),
            empty,
            empty.copy(),
            empty.copy(),
            empty.copy(),
            np.empty(0, dtype=bool),
        )
    cols = np.floor(xs_arr).astype(np.int64)
    starts = np.concatenate(
        ([0], np.flatnonzero(cols[1:] != cols[:-1]) + 1)
    ).astype(np.int64)
    ends = np.concatenate((starts[1:], [cols.size])).astype(np.int64)
    open_first = open_arr[starts]
    close_last = close_arr[ends - 1]
    high_max = np.maximum.reduceat(high_arr, starts)
    low_min = np.minimum.reduceat(low_arr, starts)
    return CandleLOD(
        cols=cols[starts],
        open=open_first,
        high=high_max,
        low=low_min,
        close=close_last,
        up=close_last >= open_first,
    )


@dataclass
class LineLOD:
    segments: list[tuple[np.ndarray, np.ndarray]]
    single_points: list[tuple[float, float]]


def decimate_line_m4(
    xs: np.ndarray,
    ys: np.ndarray,
    breaks: np.ndarray | None = None,
) -> LineLOD:
    """M4-децимация линии по пиксельным колонкам.

    * NaN-разрывы и ``breaks`` (сброс CVD в 00:00 UTC) образуют отдельные
      сегменты — линии никогда не соединяются через разрыв.
    * Изолированный сегмент из одного бара -> ``single_points`` (точка r=2.2).
    * Внутри непрерывного прогона (сегмент, колонка): при длине <= 4
      сохраняются все точки; иначе уникальные по времени индексы из
      {first, argmin, argmax, last}.
    * X-координаты остаются реальными float (не floor), чтобы соседние
      колонки соединялись плавно.
    """
    xs_arr = np.asarray(xs, dtype=np.float64)
    ys_arr = np.asarray(ys, dtype=np.float64)
    n = xs_arr.size
    if n == 0:
        return LineLOD([], [])
    if breaks is None:
        br = np.zeros(n, dtype=bool)
    else:
        br_src = np.asarray(breaks, dtype=bool)
        if br_src.size == n:
            br = br_src
        else:
            br = np.zeros(n, dtype=bool)
            m = min(n, br_src.size)
            if m:
                br[:m] = br_src[:m]
    valid = np.isfinite(ys_arr)
    if not valid.any():
        return LineLOD([], [])
    v_idx = np.flatnonzero(valid)
    boundary = br | ~valid
    seg_all = np.cumsum(boundary)
    v_seg = seg_all[v_idx]
    v_x = xs_arr[v_idx]
    v_y = ys_arr[v_idx]
    v_col = np.floor(v_x).astype(np.int64)
    m = v_idx.size
    change = np.zeros(m, dtype=bool)
    if m > 1:
        change[1:] = (v_seg[1:] != v_seg[:-1]) | (v_col[1:] != v_col[:-1])
    g_starts = np.flatnonzero(change).astype(np.int64)
    if g_starts.size == 0 or g_starts[0] != 0:
        g_starts = np.concatenate(([0], g_starts)).astype(np.int64)
    g_ends = np.concatenate((g_starts[1:], [m])).astype(np.int64)
    sizes = g_ends - g_starts
    mask = np.repeat(sizes <= 4, sizes)
    long_groups = np.flatnonzero(sizes > 4)
    if long_groups.size:
        group_id = np.repeat(np.arange(sizes.size, dtype=np.int64), sizes)
        order = np.lexsort((v_y, group_id))
        offsets = np.concatenate(([0], np.cumsum(sizes)))
        argmin_pos = order[offsets[:-1]]
        argmax_pos = order[offsets[1:] - 1]
        mask[g_starts[long_groups]] = True
        mask[g_ends[long_groups] - 1] = True
        mask[argmin_pos[long_groups]] = True
        mask[argmax_pos[long_groups]] = True
    sel_pos = np.flatnonzero(mask)
    if sel_pos.size == 0:
        return LineLOD([], [])
    sel_seg = v_seg[sel_pos]
    sel_x = v_x[sel_pos]
    sel_y = v_y[sel_pos]
    run_change = np.zeros(sel_pos.size, dtype=bool)
    if sel_pos.size > 1:
        run_change[1:] = sel_seg[1:] != sel_seg[:-1]
    run_starts = np.flatnonzero(run_change).astype(np.int64)
    if run_starts.size == 0 or run_starts[0] != 0:
        run_starts = np.concatenate(([0], run_starts)).astype(np.int64)
    run_ends = np.concatenate(
        (run_starts[1:], [sel_pos.size])
    ).astype(np.int64)
    segments: list[tuple[np.ndarray, np.ndarray]] = []
    single_points: list[tuple[float, float]] = []
    for run_start, run_end in zip(run_starts, run_ends):
        if run_end - run_start == 1:
            single_points.append(
                (float(sel_x[run_start]), float(sel_y[run_start]))
            )
        else:
            segments.append(
                (
                    sel_x[run_start:run_end].copy(),
                    sel_y[run_start:run_end].copy(),
                )
            )
    return LineLOD(segments, single_points)


@dataclass
class HistogramLOD:
    cols: np.ndarray
    up: np.ndarray
    down: np.ndarray


def decimate_histogram(xs: np.ndarray, values: np.ndarray) -> HistogramLOD:
    """Гистограмма по колонкам: положительный максимум и отрицательный минимум.

    Положительные и отрицательные всплески в одной колонке не компенсируют
    друг друга (рисуются двумя барами от нуля).
    """
    xs_arr = np.asarray(xs, dtype=np.float64)
    vals = np.asarray(values, dtype=np.float64)
    empty_cols = np.empty(0, dtype=np.int64)
    empty_vals = np.empty(0, dtype=np.float64)
    if xs_arr.size == 0 or vals.size == 0:
        return HistogramLOD(empty_cols, empty_vals, empty_vals.copy())
    finite = np.isfinite(vals)
    if not finite.any():
        return HistogramLOD(empty_cols, empty_vals, empty_vals.copy())
    xs_f = xs_arr[finite]
    v_f = vals[finite]
    cols = np.floor(xs_f).astype(np.int64)
    starts = np.concatenate(
        ([0], np.flatnonzero(cols[1:] != cols[:-1]) + 1)
    ).astype(np.int64)
    up_src = np.where(np.isfinite(v_f) & (v_f > 0.0), v_f, 0.0)
    down_src = np.where(np.isfinite(v_f) & (v_f < 0.0), v_f, 0.0)
    up = np.maximum.reduceat(up_src, starts)
    down = np.minimum.reduceat(down_src, starts)
    return HistogramLOD(cols[starts], up, down)


def decimate_regime_columns(
    codes: np.ndarray, cols: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Последний ненулевой код режима на пиксельную колонку (векторно).

    Возвращает ``(cols, codes)``, отсортированные по колонке; нулевые коды
    пропускаются — семантика идентична старому словарю ``picked[col] = code``.
    """
    codes_arr = np.asarray(codes, dtype=np.int64).ravel()
    cols_arr = np.asarray(cols, dtype=np.int64).ravel()
    n = min(codes_arr.size, cols_arr.size)
    empty = np.empty(0, dtype=np.int64)
    if n <= 0:
        return empty, empty.copy()
    codes_arr = codes_arr[:n]
    cols_arr = cols_arr[:n]
    keep = codes_arr != 0
    if not keep.any():
        return empty, empty.copy()
    c = cols_arr[keep]
    k = codes_arr[keep]
    order = np.argsort(c, kind="stable")
    c = c[order]
    k = k[order]
    ends = np.concatenate(
        (np.flatnonzero(c[1:] != c[:-1]), [c.size - 1])
    ).astype(np.int64)
    return c[ends], k[ends]


def dedupe_absorption_columns(
    flags: np.ndarray,
    side: np.ndarray,
    strength: np.ndarray,
    cols: np.ndarray,
) -> np.ndarray:
    """Индексы баров: максимальная сила на ``(колонка, сторона)`` (векторно).

    При равной силе побеждает более ранний бар (как в старом словаре
    ``if cur is None or st > cur[0]``). Возвращает индексы в исходном порядке.
    """
    flags_a = np.asarray(flags, dtype=bool).ravel()
    side_a = np.asarray(side, dtype=np.int64).ravel()
    strength_a = np.asarray(strength, dtype=np.float64).ravel()
    cols_a = np.asarray(cols, dtype=np.int64).ravel()
    n = min(flags_a.size, side_a.size, strength_a.size, cols_a.size)
    if n <= 0:
        return np.empty(0, dtype=np.int64)
    pos = np.flatnonzero(flags_a[:n] & (side_a[:n] != 0))
    if pos.size == 0:
        return pos
    c = cols_a[pos]
    s = side_a[pos]
    st = strength_a[pos]
    order = np.lexsort((pos, -st, s, c))
    cs = c[order]
    ss = s[order]
    change = np.ones(order.size, dtype=bool)
    if order.size > 1:
        change[1:] = (cs[1:] != cs[:-1]) | (ss[1:] != ss[:-1])
    return np.sort(pos[order][change])


@dataclass
class FundingWindow:
    prev_idx: int
    vis_start: int
    vis_end: int


@dataclass
class ColumnEnvelope:
    """Колоночная оболочка линии (физ. пиксели) для быстрого AA-растеризатора."""

    cols: np.ndarray
    ymin: np.ndarray
    ymax: np.ndarray
    single_x: np.ndarray
    single_y: np.ndarray


def column_envelope(
    xs: np.ndarray, ys: np.ndarray, breaks: np.ndarray | None = None
) -> ColumnEnvelope:
    """Гэп-фри колоночная оболочка линии в пиксельных координатах.

    * NaN и ``breaks`` разрывают линию на независимые сегменты;
    * в каждой целой пиксельной колонке — ``ymin/ymax`` её точек;
    * пропущенные колонки между соседними точками одного сегмента линейно
      интерполируются (ноль горизонтальных разрывов при ``slot > 1``);
    * крутые скачки между соседними колонками одного сегмента сшиваются
      серединой ``mid = 0.5 * (y_last[c-1] + y_first[c])``;
    * сегменты из единственной точки возвращаются отдельно
      (``single_x/single_y``).
    """
    xs_arr = np.asarray(xs, dtype=np.float64)
    ys_arr = np.asarray(ys, dtype=np.float64)
    n = xs_arr.size
    if n == 0 or ys_arr.size != n or xs_arr.size != ys_arr.size:
        empty_f = np.empty(0, dtype=np.float64)
        return ColumnEnvelope(
            np.empty(0, dtype=np.int64),
            empty_f,
            empty_f.copy(),
            empty_f.copy(),
            empty_f.copy(),
        )
    valid = np.isfinite(ys_arr)
    if valid.all():
        if breaks is None:
            br_fast = None
        else:
            br_src = np.asarray(breaks, dtype=bool)
            if br_src.size == n:
                br_fast = br_src
            else:
                br_fast = np.zeros(n, dtype=bool)
                m = min(n, br_src.size)
                if m:
                    br_fast[:m] = br_src[:m]
        dense = _column_envelope_dense(xs_arr, ys_arr, br_fast)
        if dense is not None:
            return dense
    return _column_envelope_generic(xs_arr, ys_arr, breaks)


def _column_envelope_dense(
    xs: np.ndarray, ys: np.ndarray, br: np.ndarray | None
) -> ColumnEnvelope | None:
    """Быстрый путь: все ``ys`` конечны и нет пропусков колонок в сегменте."""
    n = xs.size
    cols = np.floor(xs).astype(np.int64)
    has_breaks = br is not None and bool(br.any())
    change = np.empty(n, dtype=bool)
    change[0] = True
    if has_breaks:
        change[1:] = br[1:] | (cols[1:] != cols[:-1])
    else:
        change[1:] = cols[1:] != cols[:-1]
    g_starts = np.flatnonzero(change)
    if g_starts.size == 0 or g_starts[0] != 0:
        g_starts = np.concatenate(([0], g_starts)).astype(np.int64)
    g_ends = np.empty(g_starts.size, dtype=np.int64)
    g_ends[:-1] = g_starts[1:]
    g_ends[-1] = n
    g_cols = cols[g_starts]
    g_counts = g_ends - g_starts
    if has_breaks:
        seg_ids = np.cumsum(br)
        g_seg = seg_ids[g_starts]
        if g_cols.size > 1:
            same = g_seg[1:] == g_seg[:-1]
            if bool(np.any(same & (g_cols[1:] - g_cols[:-1] > 1))):
                return None
    else:
        g_seg = np.zeros(g_cols.size, dtype=np.int64)
        if g_cols.size > 1 and bool(np.any(g_cols[1:] - g_cols[:-1] > 1)):
            return None
    g_ymin = np.minimum.reduceat(ys, g_starts).astype(np.float64, copy=True)
    g_ymax = np.maximum.reduceat(ys, g_starts).astype(np.float64, copy=True)
    g_first = ys[g_starts]
    g_last = ys[g_ends - 1]
    # Изолированные сегменты из единственной точки.
    if g_cols.size > 1:
        run_change = np.empty(g_cols.size, dtype=bool)
        run_change[0] = True
        run_change[1:] = g_seg[1:] != g_seg[:-1]
        run_starts = np.flatnonzero(run_change)
        run_ends = np.empty(run_starts.size, dtype=np.int64)
        run_ends[:-1] = run_starts[1:]
        run_ends[-1] = g_cols.size
        run_points = np.add.reduceat(g_counts, run_starts)
        single_group = run_starts[(run_ends - run_starts == 1) & (run_points == 1)]
    elif int(g_counts[0]) == 1:
        single_group = np.zeros(1, dtype=np.int64)
    else:
        single_group = np.empty(0, dtype=np.int64)
    if single_group.size:
        single_x = xs[g_starts[single_group]].copy()
        single_y = g_first[single_group].copy()
        keep = np.ones(g_cols.size, dtype=bool)
        keep[single_group] = False
        g_cols = g_cols[keep]
        g_seg = g_seg[keep]
        g_ymin = g_ymin[keep]
        g_ymax = g_ymax[keep]
        g_first = g_first[keep]
        g_last = g_last[keep]
    else:
        single_x = np.empty(0, dtype=np.float64)
        single_y = np.empty(0, dtype=np.float64)
    if g_cols.size == 0:
        empty_f = np.empty(0, dtype=np.float64)
        return ColumnEnvelope(
            np.empty(0, dtype=np.int64), empty_f, empty_f.copy(), single_x, single_y
        )
    if g_cols.size > 1:
        adj = np.flatnonzero(
            (g_seg[1:] == g_seg[:-1]) & (g_cols[1:] - g_cols[:-1] == 1)
        )
        if adj.size:
            mid = 0.5 * (g_last[adj] + g_first[adj + 1])
            g_ymin[adj] = np.minimum(g_ymin[adj], mid)
            g_ymax[adj] = np.maximum(g_ymax[adj], mid)
            g_ymin[adj + 1] = np.minimum(g_ymin[adj + 1], mid)
            g_ymax[adj + 1] = np.maximum(g_ymax[adj + 1], mid)
    return ColumnEnvelope(g_cols, g_ymin, g_ymax, single_x, single_y)


def _column_envelope_generic(
    xs_arr: np.ndarray, ys_arr: np.ndarray, breaks: np.ndarray | None
) -> ColumnEnvelope:
    """Полный путь с NaN-дырами, интерполяцией пропусков и одиночными точками."""
    n = xs_arr.size
    empty_f = np.empty(0, dtype=np.float64)
    empty_i = np.empty(0, dtype=np.int64)
    if n == 0 or ys_arr.size != n:
        return ColumnEnvelope(
            empty_i, empty_f, empty_f.copy(), empty_f.copy(), empty_f.copy()
        )
    if breaks is None:
        br = np.zeros(n, dtype=bool)
    else:
        br_src = np.asarray(breaks, dtype=bool)
        if br_src.size == n:
            br = br_src
        else:
            br = np.zeros(n, dtype=bool)
            m = min(n, br_src.size)
            if m:
                br[:m] = br_src[:m]
    valid = np.isfinite(ys_arr)
    if not valid.any():
        return ColumnEnvelope(
            empty_i, empty_f, empty_f.copy(), empty_f.copy(), empty_f.copy()
        )
    seg_all = np.cumsum(br | ~valid)
    v_idx = np.flatnonzero(valid)
    v_x = xs_arr[v_idx]
    v_y = ys_arr[v_idx]
    v_seg = seg_all[v_idx]
    v_col = np.floor(v_x).astype(np.int64)
    m = v_idx.size
    change = np.zeros(m, dtype=bool)
    if m > 1:
        change[1:] = (v_seg[1:] != v_seg[:-1]) | (v_col[1:] != v_col[:-1])
    g_starts = np.flatnonzero(change)
    if g_starts.size == 0 or g_starts[0] != 0:
        g_starts = np.concatenate(([0], g_starts)).astype(np.int64)
    g_ends = np.concatenate((g_starts[1:], [m])).astype(np.int64)
    cols = v_col[g_starts].astype(np.int64)
    seg = v_seg[g_starts]
    ymin = np.minimum.reduceat(v_y, g_starts)
    ymax = np.maximum.reduceat(v_y, g_starts)
    y_first = v_y[g_starts].copy()
    y_last = v_y[g_ends - 1].copy()
    run_change = np.zeros(cols.size, dtype=bool)
    if cols.size > 1:
        run_change[1:] = seg[1:] != seg[:-1]
    run_starts = np.flatnonzero(run_change)
    if run_starts.size == 0 or run_starts[0] != 0:
        run_starts = np.concatenate(([0], run_starts)).astype(np.int64)
    run_ends = np.concatenate((run_starts[1:], [cols.size])).astype(np.int64)
    g_counts = g_ends - g_starts
    run_points = np.add.reduceat(g_counts, run_starts)
    run_groups = run_ends - run_starts
    single_runs = (run_groups == 1) & (run_points == 1)
    single_group = run_starts[single_runs]
    if single_group.size:
        single_x = v_x[g_starts[single_group]].copy()
        single_y = y_first[single_group].copy()
        keep_g = np.ones(cols.size, dtype=bool)
        keep_g[single_group] = False
        cols = cols[keep_g]
        seg = seg[keep_g]
        ymin = ymin[keep_g]
        ymax = ymax[keep_g]
        y_first = y_first[keep_g]
        y_last = y_last[keep_g]
        g_starts = g_starts[keep_g]
        g_ends = g_ends[keep_g]
    else:
        single_x = empty_f
        single_y = empty_f.copy()
    if cols.size == 0:
        return ColumnEnvelope(empty_i, empty_f, empty_f.copy(), single_x, single_y)
    if cols.size > 1:
        same_seg = seg[1:] == seg[:-1]
        gaps = cols[1:] - cols[:-1] - 1
        gap_idx = np.flatnonzero(same_seg & (gaps > 0))
        if gap_idx.size:
            cnt = gaps[gap_idx]
            n_gap = int(cnt.sum())
            offsets = np.cumsum(cnt) - cnt
            within = np.arange(n_gap, dtype=np.int64) - np.repeat(offsets, cnt)
            sample_cols = np.repeat(cols[gap_idx] + 1, cnt) + within
            pair = np.repeat(gap_idx, cnt)
            x_prev = v_x[g_ends[pair] - 1]
            y_prev = y_last[pair]
            x_next = v_x[g_starts[pair + 1]]
            y_next = y_first[pair + 1]
            denom = x_next - x_prev
            safe_denom = np.where(np.abs(denom) > 1e-12, denom, 1.0)
            t = np.where(
                np.abs(denom) > 1e-12,
                (sample_cols + 0.5 - x_prev) / safe_denom,
                0.5,
            )
            t = np.clip(t, 0.0, 1.0)
            sample_y = y_prev + t * (y_next - y_prev)
            sample_seg = seg[pair]
            cols = np.concatenate((cols, sample_cols))
            ymin = np.concatenate((ymin, sample_y))
            ymax = np.concatenate((ymax, sample_y))
            y_first = np.concatenate((y_first, sample_y))
            y_last = np.concatenate((y_last, sample_y))
            seg = np.concatenate((seg, sample_seg))
            order = np.lexsort((cols, seg))
            cols = cols[order]
            seg = seg[order]
            ymin = ymin[order]
            ymax = ymax[order]
            y_first = y_first[order]
            y_last = y_last[order]
    if cols.size > 1:
        adj = np.flatnonzero(
            (seg[1:] == seg[:-1]) & (cols[1:] - cols[:-1] == 1)
        )
        if adj.size:
            mid = 0.5 * (y_last[adj] + y_first[adj + 1])
            ymin[adj] = np.minimum(ymin[adj], mid)
            ymax[adj] = np.maximum(ymax[adj], mid)
            ymin[adj + 1] = np.minimum(ymin[adj + 1], mid)
            ymax[adj + 1] = np.maximum(ymax[adj + 1], mid)
    return ColumnEnvelope(cols, ymin, ymax, single_x, single_y)


def funding_visible_slice(
    event_times: np.ndarray, t_start: int, t_end: int
) -> FundingWindow:
    """Индексы событий funding по точным правилам ``bisect_right``.

    Событие ровно в ``t_start`` становится ``prev_event`` и в видимый срез не
    попадает (``vis_start = bisect_right(t_start)``). Событие ровно в ``t_end``
    включается в видимый срез (``vis_end = bisect_right(t_end)``).
    """
    times = np.asarray(event_times, dtype=np.int64)
    t0 = int(t_start)
    t1 = int(t_end)
    right_start = int(np.searchsorted(times, t0, side="right"))
    prev_idx = right_start - 1
    vis_start = right_start
    vis_end = int(np.searchsorted(times, t1, side="right"))
    return FundingWindow(prev_idx, vis_start, vis_end)


@dataclass
class FundingStepData:
    seg_starts: np.ndarray
    seg_ends: np.ndarray
    seg_rates: np.ndarray
    trans_times: np.ndarray
    trans_from: np.ndarray
    trans_to: np.ndarray
    marker_times: np.ndarray
    marker_rates: np.ndarray
    has_prev: bool


def funding_step_arrays(
    event_times: np.ndarray,
    event_rates: np.ndarray,
    window: FundingWindow,
    t_start: int,
    t_end: int,
) -> FundingStepData:
    """Строит шаговые сегменты/переходы/маркеры funding (векторно)."""
    times = np.asarray(event_times, dtype=np.int64)
    rates = np.asarray(event_rates, dtype=np.float64)
    times_vis = times[window.vis_start:window.vis_end]
    rates_vis = rates[window.vis_start:window.vis_end]
    empty = np.empty(0, dtype=np.float64)
    if window.prev_idx >= 0:
        prev_rate = float(rates[window.prev_idx])
        m = times_vis.size
        seg_starts = np.empty(m + 1, dtype=np.float64)
        seg_ends = np.empty(m + 1, dtype=np.float64)
        seg_rates = np.empty(m + 1, dtype=np.float64)
        seg_starts[0] = float(t_start)
        seg_starts[1:] = times_vis.astype(np.float64)
        seg_ends[:-1] = times_vis.astype(np.float64)
        seg_ends[-1] = float(t_end)
        seg_rates[0] = prev_rate
        seg_rates[1:] = rates_vis
        trans_from = np.empty(m, dtype=np.float64)
        if m:
            trans_from[0] = prev_rate
            if m > 1:
                trans_from[1:] = rates_vis[:-1]
        return FundingStepData(
            seg_starts=seg_starts,
            seg_ends=seg_ends,
            seg_rates=seg_rates,
            trans_times=times_vis.astype(np.float64),
            trans_from=trans_from,
            trans_to=rates_vis.astype(np.float64),
            marker_times=times_vis.astype(np.float64),
            marker_rates=rates_vis.astype(np.float64),
            has_prev=True,
        )
    if times_vis.size == 0:
        return FundingStepData(
            empty, empty, empty, empty, empty, empty, empty, empty, False
        )
    m = times_vis.size
    seg_starts = times_vis.astype(np.float64)
    seg_ends = np.empty(m, dtype=np.float64)
    if m > 1:
        seg_ends[:-1] = times_vis[1:].astype(np.float64)
        trans_times = times_vis[1:].astype(np.float64)
        trans_from = rates_vis[:-1].astype(np.float64)
        trans_to = rates_vis[1:].astype(np.float64)
    else:
        trans_times = empty.copy()
        trans_from = empty.copy()
        trans_to = empty.copy()
    seg_ends[-1] = float(t_end)
    return FundingStepData(
        seg_starts=seg_starts,
        seg_ends=seg_ends,
        seg_rates=rates_vis.astype(np.float64),
        trans_times=trans_times,
        trans_from=trans_from,
        trans_to=trans_to,
        marker_times=times_vis.astype(np.float64),
        marker_rates=rates_vis.astype(np.float64),
        has_prev=False,
    )


@dataclass
class FundingLOD:
    seg_x1: np.ndarray
    seg_x2: np.ndarray
    seg_rates: np.ndarray
    trans_x: np.ndarray
    trans_from: np.ndarray
    trans_to: np.ndarray
    marker_x: np.ndarray
    marker_rates: np.ndarray


def decimate_funding(
    step: FundingStepData,
    seg_x1: np.ndarray,
    seg_x2: np.ndarray,
    trans_x: np.ndarray,
    marker_x: np.ndarray,
    *,
    decimate: bool,
    left: float,
    right: float,
    first_edge_left: bool,
    last_edge_right: bool,
) -> FundingLOD:
    """Схлопывает суб-пиксельные константные участки funding.

    * границы: первый сегмент при наличии prev_event начинается с ``left``,
      последний всегда заканчивается на ``right``;
    * соседние сегменты с одинаковой ставкой сливаются (константный ряд);
    * в LOD: no-op переходы (from == to) отбрасываются; в одной пиксельной
      колонке остаются крайние и самый широкий переходы; маркеры — min/max
      ставка и последний в колонке (sign flips и экстремумы сохранены).
    """
    x1 = np.array(seg_x1, dtype=np.float64, copy=True)
    x2 = np.array(seg_x2, dtype=np.float64, copy=True)
    rates = np.array(step.seg_rates, dtype=np.float64, copy=True)
    tx = np.array(trans_x, dtype=np.float64, copy=True)
    t_from = np.array(step.trans_from, dtype=np.float64, copy=True)
    t_to = np.array(step.trans_to, dtype=np.float64, copy=True)
    mx = np.array(marker_x, dtype=np.float64, copy=True)
    m_rates = np.array(step.marker_rates, dtype=np.float64, copy=True)
    if x1.size:
        if first_edge_left:
            x1[0] = float(left)
        if last_edge_right:
            x2[-1] = float(right)
    if not decimate:
        return FundingLOD(x1, x2, rates, tx, t_from, t_to, mx, m_rates)
    if x1.size > 1:
        same = (rates[1:] == rates[:-1]) & (
            np.abs(x1[1:] - x2[:-1]) <= 1e-9
        )
        run_starts = np.concatenate(([0], np.flatnonzero(~same) + 1))
        run_ends = np.concatenate((run_starts[1:], [x1.size]))
        x1 = x1[run_starts]
        x2 = x2[run_ends - 1]
        rates = rates[run_starts]
    if tx.size > 2:
        keep_trans = t_from != t_to
        tx = tx[keep_trans]
        t_from = t_from[keep_trans]
        t_to = t_to[keep_trans]
        if tx.size > 2:
            cols = np.floor(tx).astype(np.int64)
            starts = np.concatenate(
                ([0], np.flatnonzero(cols[1:] != cols[:-1]) + 1)
            ).astype(np.int64)
            ends = np.concatenate((starts[1:], [cols.size])).astype(np.int64)
            counts = ends - starts
            sel = _funding_pick_transitions(starts, ends, counts, t_from, t_to)
            tx = tx[sel]
            t_from = t_from[sel]
            t_to = t_to[sel]
    if mx.size > 3:
        cols = np.floor(mx).astype(np.int64)
        starts = np.concatenate(
            ([0], np.flatnonzero(cols[1:] != cols[:-1]) + 1)
        ).astype(np.int64)
        ends = np.concatenate((starts[1:], [cols.size])).astype(np.int64)
        counts = ends - starts
        sel_m = _funding_pick_markers(starts, ends, counts, m_rates)
        mx = mx[sel_m]
        m_rates = m_rates[sel_m]
    return FundingLOD(x1, x2, rates, tx, t_from, t_to, mx, m_rates)


def _funding_pick_transitions(
    starts: np.ndarray,
    ends: np.ndarray,
    counts: np.ndarray,
    t_from: np.ndarray,
    t_to: np.ndarray,
) -> np.ndarray:
    """Векторный аналог отбора переходов funding (small -> все, big -> first/last/widest)."""
    pos = np.arange(t_from.size, dtype=np.int64)
    keep = np.zeros(t_from.size, dtype=bool)
    small = counts <= 2
    if small.any():
        keep |= np.repeat(small, counts)
    big = np.flatnonzero(~small)
    if big.size:
        gid = np.repeat(np.arange(counts.size, dtype=np.int64), counts)
        widths = np.abs(t_to - t_from)
        order = np.lexsort((pos, -widths, gid))
        gid_sorted = gid[order]
        first_per_group = np.ones(order.size, dtype=bool)
        if order.size > 1:
            first_per_group[1:] = gid_sorted[1:] != gid_sorted[:-1]
        widest = order[first_per_group]
        keep[widest[big]] = True
        keep[starts[big]] = True
        keep[ends[big] - 1] = True
    return np.flatnonzero(keep)


def _funding_pick_markers(
    starts: np.ndarray,
    ends: np.ndarray,
    counts: np.ndarray,
    m_rates: np.ndarray,
) -> np.ndarray:
    """Векторный аналог отбора маркеров funding (small -> все, big -> min/max/last)."""
    pos = np.arange(m_rates.size, dtype=np.int64)
    keep = np.zeros(m_rates.size, dtype=bool)
    small = counts <= 3
    if small.any():
        keep |= np.repeat(small, counts)
    big = np.flatnonzero(~small)
    if big.size:
        gid = np.repeat(np.arange(counts.size, dtype=np.int64), counts)
        order_min = np.lexsort((pos, m_rates, gid))
        gid_min = gid[order_min]
        first_min = np.ones(order_min.size, dtype=bool)
        if order_min.size > 1:
            first_min[1:] = gid_min[1:] != gid_min[:-1]
        i_min = order_min[first_min]
        order_max = np.lexsort((pos, -m_rates, gid))
        gid_max = gid[order_max]
        first_max = np.ones(order_max.size, dtype=bool)
        if order_max.size > 1:
            first_max[1:] = gid_max[1:] != gid_max[:-1]
        i_max = order_max[first_max]
        keep[i_min[big]] = True
        keep[i_max[big]] = True
        keep[ends[big] - 1] = True
    return np.flatnonzero(keep)

