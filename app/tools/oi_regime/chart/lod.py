"""Пиксельная агрегация (LOD) баров графика OI & Delta Regime.

Модуль не зависит от PySide6: все функции работают с последовательностью
баров (``.open/.high/.low/.close``) и линейной раскладкой ``x(index)``.
Используется для снижения числа рисуемых примитивов при сильном отдалении:
на 3000 видимых барах на экран выводится не более одной свечи/Z-столбца
на пиксель X.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np

LOD_MIN_SLOT_PX = 2.0


@dataclass(frozen=True)
class CandleBucket:
    """Агрегированная свеча для одного пиксельного столбца."""

    x: float
    high: float
    low: float
    open: float
    close: float
    up: bool
    count: int


@dataclass(frozen=True)
class ZBucket:
    """Экстремум Z-значения в одном пиксельном столбце."""

    x: float
    value: float
    count: int


def should_use_lod(
    bar_count: int,
    plot_width: float,
    min_slot: float = LOD_MIN_SLOT_PX,
) -> bool:
    """True, если баров больше ширины графика или слот бара уже ``min_slot`` px."""
    count = int(bar_count)
    width = float(plot_width)
    if count <= 0 or width <= 0.0:
        return False
    if count > width:
        return True
    return (width / count) < float(min_slot)


def pixel_column(index: int, start: float, slot: float, plot_width: float) -> int:
    """Номер пиксельного столбца для индекса бара (0 .. ceil(width)-1)."""
    if slot <= 0.0:
        return 0
    x_rel = (float(index) - float(start) + 0.5) * float(slot)
    columns = max(1, int(math.ceil(float(plot_width))))
    column = int(math.floor(x_rel))
    if column < 0:
        return 0
    if column >= columns:
        return columns - 1
    return column


def lod_bin_width(bar_count: int, plot_width: float) -> float:
    """Ширина бина LOD: 1 px обычно, 2–3 px на сверхплотном графике (≤ ширины экрана)."""
    count = int(bar_count)
    width = float(plot_width)
    if count <= 0 or width <= 0.0:
        return 1.0
    if count > width * 2.3:
        return 4.0
    if count > width * 1.5:
        return 2.0
    return 1.0


def column_ranges(
    first: int,
    last: int,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
):
    """Итерирует пиксельные столбцы: ``(column, index_from, index_to)``.

    Позволяет агрегировать бары по столбцам без словаря и без расчёта
    ``floor`` на каждый бар: границы столбца вычисляются один раз.
    ``bin_width`` — ширина бина в пикселях (1.0 или 2.0).
    """
    if slot <= 0.0 or last < first:
        return
    unit = float(bin_width)
    if unit <= 0.0:
        unit = 1.0
    width = float(plot_width)
    columns = max(1, int(math.ceil(width / unit)))
    # (index - start + 0.5) * slot / unit = column + t, t ∈ [0;1)
    step = slot / unit
    inv_step = 1.0 / step
    for column in range(columns):
        i0 = int(math.ceil(start + column * inv_step - 0.5))
        i1 = int(math.ceil(start + (column + 1) * inv_step - 0.5)) - 1
        if i1 < first or i0 > last:
            continue
        if i0 < first:
            i0 = int(first)
        if i1 > last:
            i1 = int(last)
        if i1 < i0:
            continue
        yield column, i0, i1


def _column_x(plot_left: float, column: int, bin_width: float) -> float:
    unit = float(bin_width) if bin_width > 0 else 1.0
    return float(plot_left) + column * unit + unit / 2.0


def bucket_candles(
    bars: Sequence[Any],
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[CandleBucket]:
    """Агрегирует свечи видимого диапазона по пиксельным столбцам X.

    Для каждого столбца: ``high = max(high)``, ``low = min(low)``,
    ``open`` первого бара, ``close`` последнего бара, цвет — по большинству
    голосов (``close >= open``).
    """
    if last < first or not bars:
        return []
    result: list[CandleBucket] = []
    for column, i0, i1 in column_ranges(
        first, last, plot_width, start, slot, bin_width
    ):
        first_bar = bars[i0]
        high = float(first_bar.high)
        low = float(first_bar.low)
        open_price = float(first_bar.open)
        close_price = float(first_bar.close)
        up_votes = 1 if close_price >= open_price else 0
        count = 1
        for index in range(i0 + 1, i1 + 1):
            bar = bars[index]
            bar_high = float(bar.high)
            bar_low = float(bar.low)
            if bar_high > high:
                high = bar_high
            if bar_low < low:
                low = bar_low
            close_price = float(bar.close)
            if close_price >= float(bar.open):
                up_votes += 1
            count += 1
        result.append(
            CandleBucket(
                x=_column_x(plot_left, column, bin_width),
                high=high,
                low=low,
                open=open_price,
                close=close_price,
                up=up_votes * 2 >= count,
                count=count,
            )
        )
    return result


def bucket_candles_series(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[CandleBucket]:
    """Быстрая версия :func:`bucket_candles` по плоским спискам float."""
    if last < first:
        return []
    result: list[CandleBucket] = []
    for column, i0, i1 in column_ranges(
        first, last, plot_width, start, slot, bin_width
    ):
        high = highs[i0]
        low = lows[i0]
        open_price = opens[i0]
        close_price = closes[i0]
        up_votes = 1 if close_price >= open_price else 0
        count = 1
        for index in range(i0 + 1, i1 + 1):
            value = highs[index]
            if value > high:
                high = value
            value = lows[index]
            if value < low:
                low = value
            close_price = closes[index]
            if close_price >= opens[index]:
                up_votes += 1
            count += 1
        result.append(
            CandleBucket(
                x=_column_x(plot_left, column, bin_width),
                high=high,
                low=low,
                open=open_price,
                close=close_price,
                up=up_votes * 2 >= count,
                count=count,
            )
        )
    return result


def bucket_z_extremes(
    bars: Sequence[Any],
    first: int,
    last: int,
    attr: str,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[ZBucket]:
    """Экстремум ``getattr(bar, attr)`` (по модулю) в каждом пиксельном столбце."""
    if last < first or not bars:
        return []
    result: list[ZBucket] = []
    for column, i0, i1 in column_ranges(
        first, last, plot_width, start, slot, bin_width
    ):
        best: float | None = None
        best_abs = -1.0
        count = 0
        for index in range(i0, i1 + 1):
            value = getattr(bars[index], attr, None)
            if value is None:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                continue
            count += 1
            magnitude = abs(number)
            if magnitude > best_abs:
                best_abs = magnitude
                best = number
        if best is None:
            continue
        result.append(
            ZBucket(
                x=_column_x(plot_left, column, bin_width),
                value=best,
                count=count,
            )
        )
    return result


def bucket_z_series(
    series: Sequence[Sequence[float]],
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[list[ZBucket]]:
    """Экстремумы сразу по нескольким плоским Z-сериям за один проход.

    ``math.nan`` трактуется как отсутствие значения. Возвращает список
    (по числу серий) списков :class:`ZBucket` с одинаковыми X-координатами.
    """
    if last < first or not series:
        return [[] for _ in series]
    track_count = len(series)
    results: list[list[ZBucket]] = [[] for _ in range(track_count)]
    if track_count == 2:
        s0, s1 = series[0], series[1]
        for column, i0, i1 in column_ranges(
            first, last, plot_width, start, slot, bin_width
        ):
            b0: float | None = None
            b1: float | None = None
            a0 = -1.0
            a1 = -1.0
            c0 = 0
            c1 = 0
            for index in range(i0, i1 + 1):
                v = s0[index]
                if v == v and v != math.inf and v != -math.inf:
                    c0 += 1
                    av = -v if v < 0 else v
                    if av > a0:
                        a0 = av
                        b0 = v
                v = s1[index]
                if v == v and v != math.inf and v != -math.inf:
                    c1 += 1
                    av = -v if v < 0 else v
                    if av > a1:
                        a1 = av
                        b1 = v
            x = _column_x(plot_left, column, bin_width)
            if b0 is not None:
                results[0].append(ZBucket(x=x, value=b0, count=c0))
            if b1 is not None:
                results[1].append(ZBucket(x=x, value=b1, count=c1))
        return results
    for column, i0, i1 in column_ranges(
        first, last, plot_width, start, slot, bin_width
    ):
        best_values: list[float | None] = [None] * track_count
        best_abs: list[float] = [-1.0] * track_count
        counts = [0] * track_count
        for index in range(i0, i1 + 1):
            for track in range(track_count):
                number = series[track][index]
                if number != number or number == math.inf or number == -math.inf:
                    continue
                counts[track] += 1
                magnitude = abs(number)
                if magnitude > best_abs[track]:
                    best_abs[track] = magnitude
                    best_values[track] = number
        x = _column_x(plot_left, column, bin_width)
        for track in range(track_count):
            value = best_values[track]
            if value is None:
                continue
            results[track].append(ZBucket(x=x, value=value, count=counts[track]))
    return results


def _np_column_groups(
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float,
):
    """Векторно раскладывает индексы баров по бинам; возвращает группы."""
    columns = max(1, int(math.ceil(float(plot_width) / max(1e-9, float(bin_width)))))
    count = int(last) - int(first) + 1
    if count <= 0:
        return None
    indices = np.arange(int(first), int(last) + 1, dtype=np.float64)
    col = np.floor((indices - float(start) + 0.5) * (float(slot) / float(bin_width)))
    valid = (col >= 0) & (col < columns)
    if not bool(valid.any()):
        return None
    col_valid = col[valid].astype(np.int64)
    unique, starts, counts = np.unique(
        col_valid, return_index=True, return_counts=True
    )
    offsets = np.flatnonzero(valid)
    return unique, starts, counts, offsets, valid


def bucket_candles_np(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[CandleBucket]:
    """Векторная (numpy) версия :func:`bucket_candles_series`."""
    groups = _np_column_groups(
        first, last, plot_left, plot_width, start, slot, bin_width
    )
    if groups is None:
        return []
    unique, starts, counts, offsets, _valid = groups
    lo = int(first)
    hi = int(last) + 1
    o = np.asarray(opens[lo:hi])[offsets]
    h = np.asarray(highs[lo:hi])[offsets]
    l = np.asarray(lows[lo:hi])[offsets]
    c = np.asarray(closes[lo:hi])[offsets]
    max_high = np.maximum.reduceat(h, starts)
    min_low = np.minimum.reduceat(l, starts)
    open_price = o[starts]
    close_price = c[starts + counts - 1]
    up_votes = np.add.reduceat((c >= o).astype(np.int64), starts)
    unit = float(bin_width) if bin_width > 0 else 1.0
    xs = float(plot_left) + unique.astype(np.float64) * unit + unit / 2.0
    result: list[CandleBucket] = []
    for pos in range(len(unique)):
        cnt = int(counts[pos])
        result.append(
            CandleBucket(
                x=float(xs[pos]),
                high=float(max_high[pos]),
                low=float(min_low[pos]),
                open=float(open_price[pos]),
                close=float(close_price[pos]),
                up=int(up_votes[pos]) * 2 >= cnt,
                count=cnt,
            )
        )
    return result


def bucket_z_series_np(
    series: Sequence[np.ndarray],
    first: int,
    last: int,
    plot_left: float,
    plot_width: float,
    start: float,
    slot: float,
    bin_width: float = 1.0,
) -> list[list[ZBucket]]:
    """Векторная (numpy) версия :func:`bucket_z_series`."""
    groups = _np_column_groups(
        first, last, plot_left, plot_width, start, slot, bin_width
    )
    if groups is None:
        return [[] for _ in series]
    unique, starts, _counts, offsets, _valid = groups
    lo = int(first)
    hi = int(last) + 1
    unit = float(bin_width) if bin_width > 0 else 1.0
    xs = float(plot_left) + unique.astype(np.float64) * unit + unit / 2.0
    results: list[list[ZBucket]] = []
    for array in series:
        vals = np.asarray(array[lo:hi], dtype=np.float64)[offsets]
        finite = np.isfinite(vals)
        counts = np.add.reduceat(finite.astype(np.int64), starts)
        pos = np.where(finite, vals, -np.inf)
        neg = np.where(finite, vals, np.inf)
        max_v = np.maximum.reduceat(pos, starts)
        min_v = np.minimum.reduceat(neg, starts)
        use_max = np.abs(max_v) >= np.abs(min_v)
        values = np.where(use_max, max_v, min_v)
        buckets: list[ZBucket] = []
        for idx in range(len(unique)):
            cnt = int(counts[idx])
            if cnt <= 0:
                continue
            buckets.append(
                ZBucket(x=float(xs[idx]), value=float(values[idx]), count=cnt)
            )
        results.append(buckets)
    return results


def compress_by_pixel(
    indices: Sequence[int],
    plot_width: float,
    start: float,
    slot: float,
    *,
    key: Any = None,
) -> list[int]:
    """Схлопывает индексы до одного на пиксельный столбец.

    ``key(index)`` задаёт «важность»: для столбца остаётся индекс с минимальным
    значением ключа (например, приоритет маркера). Без ключа — первый индекс.
    """
    if not indices or slot <= 0.0:
        return []
    columns = max(1, int(math.ceil(float(plot_width))))
    chosen: dict[int, tuple[Any, int]] = {}
    inv_slot = 1.0 / slot
    for index in indices:
        pos = int(index)
        column = int(math.floor((pos - start + 0.5) * inv_slot))
        if column < 0:
            column = 0
        elif column >= columns:
            column = columns - 1
        rank = key(pos) if key is not None else 0
        current = chosen.get(column)
        if current is None or rank < current[0]:
            chosen[column] = (rank, pos)
    return [chosen[column][1] for column in sorted(chosen)]
