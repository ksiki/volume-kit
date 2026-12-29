"""Robust ATR: винзоризация (p95 + MAD-потолок), time-decay и единый фильтр выходных."""

import math

import numpy as np
import pandas as pd

from app.core.config import AppSettings

# Минимум валидных будничных баров, при котором фильтр выходных вообще применяется.
# Единое место определения правила для ATR и для кластеризации по ТФ.
MIN_WEEKDAY_BARS = 50

# Коэффициент приведения MAD к сигме нормального распределения (0.6745^-1).
MAD_TO_SIGMA = 1.4826


def _timeframe_to_minutes(timeframe: str) -> int:
    tf = timeframe.strip().lower()
    if tf.endswith("m"):
        return int(tf[:-1])
    if tf.endswith("h"):
        return int(tf[:-1]) * 60
    if tf.endswith("d"):
        return int(tf[:-1]) * 1440
    raise ValueError(f"Неподдерживаемый таймфрейм: {timeframe}")


def get_atr_lookback_days(timeframe_min: int, settings: AppSettings) -> int:
    """Глубина окна ATR (в днях) для ТФ; при отсутствии ключа — ближайший ТФ."""
    days = settings.atr_lookback_days.get(timeframe_min)
    if days is None:
        nearest_tf = min(settings.atr_lookback_days.keys(), key=lambda k: abs(k - timeframe_min))
        days = settings.atr_lookback_days[nearest_tf]
    return int(days)


def _get_atr_klines_count(timeframe_min: int, settings: AppSettings) -> int:
    days = get_atr_lookback_days(timeframe_min, settings)
    bars = int(math.ceil(days * 1440 / timeframe_min))
    return max(bars, 200)


def _get_atr_half_life_days(timeframe_min: int, settings: AppSettings) -> float:
    hl = settings.half_life_days.get(timeframe_min)
    if hl is not None and hl > 0:
        return float(hl)
    if settings.half_life_days:
        nearest_tf = min(settings.half_life_days.keys(), key=lambda k: abs(k - timeframe_min))
        if settings.half_life_days[nearest_tf] > 0:
            return float(settings.half_life_days[nearest_tf])
    return 7.0


def weekend_filter_mask(
    timestamps_ms: np.ndarray,
    timeframe_min: int,
    settings: AppSettings,
) -> np.ndarray:
    """Маска «оставить бар»: True для будней (Пн–Пт UTC).

    Единое правило фильтрации выходных для ATR и кластеризации:
    * если ``timeframe_min > settings.weekend_filter_max_tf`` — не фильтруем
      (по умолчанию 240 => 4h включительно попадает под фильтр, 1d — нет);
    * если валидных будничных баров меньше ``MIN_WEEKDAY_BARS`` — не фильтруем
      (защита от коротких/битых выборок).
    """
    ts = np.asarray(timestamps_ms)
    if ts.size == 0:
        return np.zeros(0, dtype=bool)
    if timeframe_min > settings.weekend_filter_max_tf:
        return np.ones(ts.size, dtype=bool)
    weekdays = pd.to_datetime(ts, unit="ms", utc=True).day_of_week.to_numpy()
    mask = weekdays < 5
    if int(np.count_nonzero(mask)) < MIN_WEEKDAY_BARS:
        return np.ones(ts.size, dtype=bool)
    return mask


def compute_winsor_cap(tr_pct: np.ndarray, settings: AppSettings) -> float:
    """Верхний потолок относительного TR: min(квантиль p, median + k·1.4826·MAD).

    MAD-потолок не даёт винзоризации «залипнуть» на высоком p95-квантиле при
    затяжном стрессе длиннее хвоста (p95 отрезает лишь 5% окна).
    При ``MAD == 0`` (плоский ряд) используется только квантильный потолок.
    """
    percentile_cap = float(np.percentile(tr_pct, settings.atr_winsor_pct))
    median = float(np.median(tr_pct))
    mad = float(np.median(np.abs(tr_pct - median)))
    if mad <= 0.0:
        return percentile_cap
    mad_cap = median + settings.atr_mad_cap_k * MAD_TO_SIGMA * mad
    return min(percentile_cap, mad_cap)


def calc_robust_atr(
    timestamps_ms: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    timeframe_min: int,
    settings: AppSettings,
) -> float:
    """
    Устойчивый расчёт базовой волатильности:
    1. Считает относительный True Range (TR / prev_close) по всем непрерывным свечам.
    2. Исключает выходные (Сб/Вс UTC) по единому правилу ``weekend_filter_mask``
       для всех ТФ <= ``WEEKEND_FILTER_MAX_TF`` (включая 4h).
    3. Ограничивает выбросы сверху: ``min(p-percentile, median + k·1.4826·MAD)``.
    4. Усредняет с экспоненциальным затуханием (time-decay по HALF_LIFE_DAYS)
       и переводит обратно в доллары по актуальной цене закрытия.
    """
    if len(closes) < 20:
        raise ValueError(f"Недостаточно свечей для расчёта Robust ATR: получено {len(closes)}")

    prev_close = closes[:-1]
    tr = np.maximum.reduce([
        highs[1:] - lows[1:],
        np.abs(highs[1:] - prev_close),
        np.abs(lows[1:] - prev_close),
    ])
    ts_tr = timestamps_ms[1:]

    valid_mask = prev_close > 0
    tr_pct = tr[valid_mask] / prev_close[valid_mask]
    ts_tr = ts_tr[valid_mask]

    if tr_pct.size < 20:
        raise ValueError(f"Недостаточно валидных свечей для расчёта Robust ATR: {tr_pct.size}")

    keep_mask = weekend_filter_mask(ts_tr, timeframe_min, settings)
    if not bool(keep_mask.all()):
        tr_pct = tr_pct[keep_mask]
        ts_tr = ts_tr[keep_mask]

    upper_cap = compute_winsor_cap(tr_pct, settings)
    winsorized_tr_pct = np.minimum(tr_pct, upper_cap)

    max_ts_ms = int(ts_tr.max())
    age_days = (max_ts_ms - ts_tr.astype(np.float64)) / 86_400_000.0
    half_life = _get_atr_half_life_days(timeframe_min, settings)
    weights = np.power(0.5, age_days / half_life)

    robust_tr_pct = float(np.average(winsorized_tr_pct, weights=weights))
    current_price = float(closes[-1])
    return robust_tr_pct * current_price
