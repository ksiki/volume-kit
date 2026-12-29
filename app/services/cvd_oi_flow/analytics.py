"""Строго причинная (causal) аналитика потока рынка CVD & OI Flow.

Чистый NumPy (float64), без Qt и pandas. Все скользящие статистики считаются
только по окну ``[max(0, i - window + 1) .. i]`` — будущие бары никогда не
влияют на метку текущего бара (проверяется тестами причинности).
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

REGIME_NEUTRAL = 0
REGIME_LONG_BUILD = 1  # P↑ ΔOI↑
REGIME_SHORT_BUILD = 2  # P↓ ΔOI↑
REGIME_SHORT_COVER = 3  # P↑ ΔOI↓
REGIME_LONG_FLUSH = 4  # P↓ ΔOI↓

_MAD_SCALE = 1.4826
_EPS = 1e-12


def _row_median_sorted(sorted_vals: np.ndarray, counts: np.ndarray) -> np.ndarray:
    """Медиана по строкам уже отсортированной матрицы (NaN в конце строк).

    ``counts`` — число конечных элементов в каждой строке (>= 0). Для строк
    без конечных значений возвращает NaN без предупреждений.
    """
    c = np.maximum(counts, 1)
    lo = (c - 1) // 2
    hi = c // 2
    rows = np.arange(sorted_vals.shape[0])
    return 0.5 * (sorted_vals[rows, lo] + sorted_vals[rows, hi])


def _rolling_median_scale(
    values: np.ndarray,
    window: int,
    min_periods: int,
    *,
    mad_abs_fallback: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Причинные скользящие ``(median, scale, ok)``.

    ``scale = 1.4826 * MAD``. Если MAD == 0 и ``mad_abs_fallback`` включён,
    масштабом служит ``median(|x|)`` (затем пол ``eps``). Строки с числом
    конечных значений меньше ``min_periods`` помечаются ``ok=False``.
    Реализация через ``np.sort`` по строкам окна: без ``nanmedian`` и без
    предупреждений ``All-NaN slice encountered``.
    """
    x = np.asarray(values, dtype=np.float64)
    n = int(x.size)
    med = np.full(n, np.nan, dtype=np.float64)
    scale = np.full(n, np.nan, dtype=np.float64)
    ok = np.zeros(n, dtype=bool)
    if n == 0:
        return med, scale, ok
    w = max(1, int(window))
    need = max(1, int(min_periods))
    if w < need:
        return med, scale, ok
    padded = np.full(n + w - 1, np.nan, dtype=np.float64)
    padded[w - 1 :] = x
    view = sliding_window_view(padded, w)
    lo_w = (w - 1) // 2
    hi_w = w // 2
    # Индексы строк, начиная с которых окно не содержит NaN (только внутри x).
    bad = np.flatnonzero(~np.isfinite(x))
    if bad.size == 0:
        first_full = w - 1
    else:
        first_full = max(w - 1, int(bad[-1]) + w)
    first_full = min(first_full, n)
    # Быстрый путь: полностью конечные окна (основная масса баров).
    if first_full < n:
        rows = view[first_full:]
        srt = np.sort(rows, axis=1)
        med_f = 0.5 * (srt[:, lo_w] + srt[:, hi_w])
        dev = rows - med_f[:, None]
        np.abs(dev, out=dev)
        dev.sort(axis=1)
        sc_f = _MAD_SCALE * 0.5 * (dev[:, lo_w] + dev[:, hi_w])
        zero = ~(sc_f > 0.0)
        if mad_abs_fallback and zero.any():
            abs_srt = np.sort(np.abs(rows[zero]), axis=1)
            sc_f[zero] = 0.5 * (abs_srt[:, lo_w] + abs_srt[:, hi_w])
        sc_f = np.maximum(
            np.nan_to_num(sc_f, nan=0.0, posinf=0.0, neginf=0.0), _EPS
        )
        med[first_full:] = med_f
        scale[first_full:] = sc_f
        ok[first_full:] = True
    # Медленный путь: частичные окна (прогрев, окрестность NaN-разрывов).
    if first_full > 0:
        rows = view[:first_full]
        fin = np.isfinite(rows)
        cnt = fin.sum(axis=1)
        ok_pref = cnt >= need
        if ok_pref.any():
            part_idx = np.flatnonzero(ok_pref)
            p_rows = rows[part_idx]
            p_fin = fin[part_idx]
            p_cnt = cnt[part_idx]
            safe = np.where(p_fin, p_rows, np.nan)
            med_p = _row_median_sorted(np.sort(safe, axis=1), p_cnt)
            absdev = np.where(
                p_fin, np.abs(safe - med_p[:, None]), np.nan
            )
            mad = _row_median_sorted(np.sort(absdev, axis=1), p_cnt)
            sc_p = _MAD_SCALE * mad
            zero = ~(sc_p > 0.0)
            if mad_abs_fallback and zero.any():
                absvals = np.where(
                    p_fin[zero], np.abs(safe[zero]), np.nan
                )
                sc_p[zero] = _row_median_sorted(
                    np.sort(absvals, axis=1), p_cnt[zero]
                )
            sc_p = np.maximum(
                np.nan_to_num(sc_p, nan=0.0, posinf=0.0, neginf=0.0), _EPS
            )
            med[part_idx] = med_p
            scale[part_idx] = sc_p
            ok[part_idx] = True
    return med, scale, ok


def classify_regime(
    close: np.ndarray,
    oi_delta: np.ndarray,
    *,
    window: int = 50,
    min_periods: int = 10,
    mad_mult: float = 0.5,
) -> np.ndarray:
    """Классифицирует каждый бар в режим потока рынка (int8).

    * ``REGIME_LONG_BUILD``  — цена ↑, ΔOI ↑;
    * ``REGIME_SHORT_BUILD`` — цена ↓, ΔOI ↑;
    * ``REGIME_SHORT_COVER`` — цена ↑, ΔOI ↓;
    * ``REGIME_LONG_FLUSH``  — цена ↓, ΔOI ↓;
    * ``REGIME_NEUTRAL`` — шум (|dp|/|ΔOI| в пределах порога), NaN либо
      недостаточно валидных значений в окне.

    Строго причинно: бар ``i`` зависит только от ``[i - window + 1 .. i]``.
    """
    c = np.asarray(close, dtype=np.float64).ravel()
    oi = np.asarray(oi_delta, dtype=np.float64).ravel()
    n = int(c.size)
    out = np.zeros(n, dtype=np.int8)
    if n == 0:
        return out
    m = min(n, int(oi.size))
    dp = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        prev = c[:-1]
        cur = c[1:]
        with np.errstate(divide="ignore", invalid="ignore"):
            dp[1:] = np.where(prev > 0.0, (cur - prev) / prev, np.nan)
    oi_aligned = np.full(n, np.nan, dtype=np.float64)
    if m > 0:
        oi_aligned[:m] = oi[:m]

    _dp_med, dp_scale, dp_ok = _rolling_median_scale(dp, window, min_periods)
    _oi_med, oi_scale, oi_ok = _rolling_median_scale(
        oi_aligned, window, min_periods
    )
    with np.errstate(invalid="ignore"):
        dp_thresh = float(mad_mult) * dp_scale
        oi_thresh = float(mad_mult) * oi_scale
        valid = dp_ok & oi_ok & np.isfinite(dp) & np.isfinite(oi_aligned)
        active = (
            valid
            & (np.abs(dp) > dp_thresh)
            & (np.abs(oi_aligned) > oi_thresh)
        )
    price_up = dp > 0.0
    oi_up = oi_aligned > 0.0
    out[active & price_up & oi_up] = REGIME_LONG_BUILD
    out[active & ~price_up & oi_up] = REGIME_SHORT_BUILD
    out[active & price_up & ~oi_up] = REGIME_SHORT_COVER
    out[active & ~price_up & ~oi_up] = REGIME_LONG_FLUSH
    return out


def _fit_len(arr: np.ndarray, n: int) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64).ravel()
    if a.size == n:
        return a
    out = np.full(n, np.nan, dtype=np.float64)
    k = min(n, int(a.size))
    if k > 0:
        out[:k] = a[:k]
    return out


def detect_absorption(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    delta: np.ndarray,
    *,
    window: int = 50,
    min_periods: int = 10,
    mad_k: float = 2.5,
    body_ratio_max: float = 0.35,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Маркеры абсорбции: ``(flags, side, strength)``.

    Строго причинно: робастная статистика ``delta`` берётся по окну
    ``[max(0, i - window + 1) .. i]``. Требуется ``scale = 1.4826 * MAD >
    1e-9`` и валидных значений не меньше ``min_periods`` — плоские участки
    с нулевым MAD не дают ложных срабатываний.

    Триггер: ``|z| > mad_k`` И ``range = high - low > 0`` И хотя бы одно:
    остановившееся тело (``|close - open| <= body_ratio_max * range``) либо
    rejection/trap-закрытие (``delta > 0 and close < open`` или
    ``delta < 0 and close > open``).

    ``side = -1`` при ``delta < 0`` (тяжёлые продажи поглощены лимитными
    бидами — маркер под ``low``), ``side = +1`` при ``delta > 0`` (тяжёлые
    покупки поглощены лимитными асками — маркер над ``high``), иначе ``0``.
    """
    d = np.asarray(delta, dtype=np.float64).ravel()
    n = int(d.size)
    flags = np.zeros(n, dtype=bool)
    side = np.zeros(n, dtype=np.int8)
    strength = np.zeros(n, dtype=np.float64)
    if n == 0:
        return flags, side, strength

    o = _fit_len(open_, n)
    h = _fit_len(high, n)
    lo = _fit_len(low, n)
    c = _fit_len(close, n)

    med, scale, ok = _rolling_median_scale(
        d, window, min_periods, mad_abs_fallback=False
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(ok & (scale > 1e-9), (d - med) / scale, np.nan)
    rng = h - lo
    body = np.abs(c - o)
    with np.errstate(invalid="ignore"):
        valid = np.isfinite(d) & np.isfinite(z)
        z_ok = valid & np.isfinite(scale) & (scale > 1e-9) & ok
        strong = z_ok & (np.abs(z) > float(mad_k))
        rng_ok = np.isfinite(rng) & (rng > 0.0)
        stalled = np.isfinite(body) & (body <= float(body_ratio_max) * rng)
        trap = ((d > 0.0) & (c < o)) | ((d < 0.0) & (c > o))
        trig = strong & rng_ok & (stalled | trap)
    flags = trig
    side = np.zeros(n, dtype=np.int8)
    side[trig & (d < 0.0)] = -1
    side[trig & (d > 0.0)] = 1
    abs_z = np.abs(z)
    strength = np.where(trig & np.isfinite(abs_z), abs_z, 0.0)
    return flags, side, strength
