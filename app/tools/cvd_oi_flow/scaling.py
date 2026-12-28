"""Чистая математика масштабирования осей CVD & OI Flow (без Qt).

Все вычисления выполняются в float64. ``PanelScale`` — хук Stage 3 для ручного
переопределения шкалы панели; в Stage 2 используется только режим ``auto=True``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass
class PanelScale:
    """Масштаб панели: авто (Stage 2) или ручное переопределение (хук Stage 3)."""

    auto: bool = True
    min_val: float | None = None
    max_val: float | None = None

    def resolve(
        self, bounds: tuple[float, float] | None
    ) -> tuple[float, float] | None:
        if self.auto or self.min_val is None or self.max_val is None:
            return bounds
        low = float(self.min_val)
        high = float(self.max_val)
        if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
            return bounds
        return low, high


def nice_step(span: float, target_ticks: int = 5) -> float:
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


def y_bounds(
    values,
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


def y_bounds_np(
    values: np.ndarray,
    *,
    include_zero: bool = False,
    pad_ratio: float = 0.07,
    min_span: float = 0.0,
) -> tuple[float, float] | None:
    """Векторный аналог :func:`y_bounds` (NaN/Inf игнорируются)."""
    arr = np.asarray(values, dtype=np.float64).ravel()
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        if not include_zero:
            return None
        low = 0.0
        high = 0.0
    else:
        low = float(finite.min())
        high = float(finite.max())
        if include_zero:
            low = min(low, 0.0)
            high = max(high, 0.0)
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


def value_to_y(value: float, rect, low: float, high: float) -> float:
    """Переводит значение в Y (duck-typing на QRectF: bottom()/height()/center())."""
    if high <= low:
        return rect.center().y()
    ratio = (float(value) - low) / (high - low)
    return rect.bottom() - ratio * rect.height()


def values_to_y(
    values,
    top: float,
    height: float,
    low: float,
    high: float,
) -> np.ndarray:
    """Векторный перевод значений в пиксельные Y (float64)."""
    arr = np.asarray(values, dtype=np.float64)
    if high <= low:
        return np.full(arr.shape, float(top) + float(height) * 0.5, dtype=np.float64)
    ratio = (arr - low) / (high - low)
    return (float(top) + float(height)) - ratio * float(height)


def fmt_price(value: float, step: float) -> str:
    decimals = 0
    if step > 0:
        decimals = max(0, min(8, int(-math.floor(math.log10(step))) if step < 1 else 0))
    return f"{value:,.{decimals}f}"


def times_to_x_float(
    ts_ms,
    times_ms: np.ndarray,
    step_ms: int,
    start: float,
    slot: float,
    left: float,
) -> np.ndarray:
    """Векторный аналог ``_index_pos_for_time`` + ``_x_for_time`` (float64).

    Точность и ветвления полностью повторяют скалярную реализацию:
    ``pos = searchsorted(times, ts, 'right') - 1``; ветки ``pos < 0``,
    ``pos >= n - 1`` и линейная интерполяция между соседними барами.
    """
    ts = np.asarray(ts_ms, dtype=np.float64)
    times = np.asarray(times_ms, dtype=np.int64)
    n = int(times.size)
    if n == 0:
        return np.full(ts.shape, float(left), dtype=np.float64)
    step = max(1, int(step_ms)) if step_ms else 1
    right = np.searchsorted(times, ts, side="right")
    pos = right - 1
    index_pos = np.empty(ts.shape, dtype=np.float64)
    before = right <= 0
    after = right >= n
    mid = ~(before | after)
    if np.any(before):
        index_pos[before] = (
            pos[before].astype(np.float64) + 1.0
            + (ts[before] - float(times[0])) / float(step)
        )
    if np.any(after):
        idx = np.full(int(np.sum(after)), n - 1, dtype=np.int64)
        index_pos[after] = (
            idx.astype(np.float64)
            + (ts[after] - times[n - 1].astype(np.float64)) / float(step)
        )
    if np.any(mid):
        idx = pos[mid]
        t0 = times[idx].astype(np.float64)
        t1 = times[idx + 1].astype(np.float64)
        span = t1 - t0
        ts_m = ts[mid]
        safe_span = np.where(span > 0, span, 1.0)
        frac = np.where(span > 0, (ts_m - t0) / safe_span, 0.0)
        index_pos[mid] = idx.astype(np.float64) + frac
    return float(left) + (index_pos - float(start) + 0.5) * float(slot)
