"""Математическое ядро OI & Delta Regime: robust Z, режимы и контекстные теги."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from app.services.oi_regime.fetcher import (
    EXCHANGE_LABELS,
    AlignedRegimeData,
    RawRegimeData,
    align_raw,
    base_asset,
)
from app.services.oi_regime.models import (
    REGIME_META,
    SPOT_STATUS_DIV,
    SPOT_STATUS_NEUTRAL,
    SPOT_STATUS_PASSIVE,
    SPOT_STATUS_SYNC,
    SPOT_STATUS_UNAVAILABLE,
    AnomalyEvent,
    ArchiveCoverage,
    CandleBar,
    MultiBarZone,
    OutcomeHorizonRow,
    OutcomeStats,
    RegimeBundle,
    RegimeOutcomeRow,
    RegimeParams,
    SetupStats,
    TrapLevel,
)
from app.services.oi_regime.setups import compute_setup_stats

log = logging.getLogger(__name__)

_EPS = 1e-12
_MAD_TO_SIGMA = 0.6745
_MEANAD_TO_SIGMA = 1.253314

_OUTCOME_HORIZONS = (3, 6, 12)
_OUTCOME_GROUP_ORDER = (
    "LONG_BUILD",
    "LONG_CLOSE",
    "SHORT_BUILD",
    "SHORT_CLOSE",
    "ABSORPTION",
)
_OUTCOME_LABELS = {
    "LONG_BUILD": "Покупатель набирает позицию",
    "LONG_CLOSE": "Покупатель закрывает позицию",
    "SHORT_BUILD": "Продавец набирает позицию",
    "SHORT_CLOSE": "Продавец закрывает позицию",
    "ABSORPTION": "С поглощением",
}

_MAX_TRAP_LEVELS = 8


# ==================== ROBUST Z ====================


def _rolling_robust_z(
    series: pd.Series,
    window: int,
    shift: int = 1,
    floor_frac: float = 0.0,
) -> tuple[pd.Series, pd.Series]:
    """Robust Z по предшествующим N значениям с настраиваемым сдвигом базы.

    Векторизованная реализация: ``sliding_window_view`` + ``np.median`` по
    оси окон (без Python-callback на каждое окно).

    Масштаб: ``sigma = MAD / 0.6745`` (``_MAD_TO_SIGMA`` — тот же коэффициент,
    что и в прежней формуле ``0.6745 * (x - median) / MAD``).
    При ``floor_frac > 0`` включается MAD floor:
    ``scale = max(MAD / 0.6745, floor_frac * mean(|x|))`` — защита от провала
    в MeanAD/нулевой масштаб на «плоских» окнах (без выбросов и разброса).
    При ``floor_frac == 0`` результат совпадает с прежней реализацией
    (``MAD → MeanAD-fallback → 0``) с точностью до порядка float-операций.
    """
    window = max(1, int(window))
    shift = max(1, int(shift))
    floor_frac = max(0.0, float(floor_frac))
    values = pd.to_numeric(series, errors="coerce").astype(np.float64)
    n = int(values.size)
    z = np.full(n, np.nan, dtype=np.float64)
    warmup = np.ones(n, dtype=bool)
    if n == 0:
        return (
            pd.Series(z, index=values.index, dtype=np.float64),
            pd.Series(warmup, index=values.index, dtype=bool),
        )
    prev = values.shift(shift).to_numpy(dtype=np.float64)
    current = values.to_numpy(dtype=np.float64)
    finite = np.isfinite(prev)
    # Количество валидных значений в окне [i-window+1; i] (как rolling(min_periods=window)).
    # np.convolve('full')[k] = сумма prev[k-window+1 .. k], поэтому берём первые n элементов.
    counts = np.convolve(
        finite.astype(np.int64), np.ones(window, dtype=np.int64), mode="full"
    )[:n]
    valid_windows = np.flatnonzero(counts >= window)
    if window <= n and valid_windows.size:
        windows = np.lib.stride_tricks.sliding_window_view(prev, window)
        # Строка r соответствует окну, заканчивающемуся в индексе r + window - 1.
        rows = valid_windows - (window - 1)
        selected = windows[rows]
        center = np.median(selected, axis=1)
        deviations = np.abs(selected - center[:, None])
        mad = np.median(deviations, axis=1)
        cur = current[valid_windows]
        finite_cur = np.isfinite(cur)
        z_vals = np.full(valid_windows.size, np.nan, dtype=np.float64)
        if floor_frac > 0.0:
            mean_abs = np.mean(np.abs(selected), axis=1)
            # sigma = MAD / 0.6745; floor задаёт минимальный масштаб.
            scale = np.maximum(mad / _MAD_TO_SIGMA, floor_frac * mean_abs)
            positive = finite_cur & (scale > _EPS)
            z_vals[positive] = (cur[positive] - center[positive]) / scale[positive]
            degenerate = finite_cur & (scale <= _EPS)
            z_vals[degenerate] = 0.0
        else:
            meanad = np.mean(deviations, axis=1)
            mad_scale = np.where(mad > _EPS, mad / _MAD_TO_SIGMA, np.nan)
            meanad_scale = np.where(meanad > _EPS, meanad * _MEANAD_TO_SIGMA, np.nan)
            primary = finite_cur & np.isfinite(mad_scale)
            z_vals[primary] = (cur[primary] - center[primary]) / mad_scale[primary]
            fallback = finite_cur & ~np.isfinite(mad_scale) & np.isfinite(meanad_scale)
            z_vals[fallback] = (cur[fallback] - center[fallback]) / meanad_scale[fallback]
            degenerate = finite_cur & ~np.isfinite(mad_scale) & ~np.isfinite(meanad_scale)
            z_vals[degenerate] = 0.0
        z[valid_windows] = z_vals
        warmup[valid_windows] = ~finite_cur | ~np.isfinite(center)
    return (
        pd.Series(z, index=values.index, dtype=np.float64),
        pd.Series(warmup, index=values.index, dtype=bool),
    )


def _opt_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _sign(value: float | None) -> int:
    if value is None or not np.isfinite(value) or value == 0:
        return 0
    return 1 if value > 0 else -1


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _numeric_column(frame: pd.DataFrame, name: str) -> pd.Series:
    if name not in frame:
        return pd.Series(np.nan, index=frame.index, dtype=np.float64)
    return pd.to_numeric(frame[name], errors="coerce").astype(np.float64)


# ==================== ПРЕДРАСЧЁТЫ ====================


def _oi_total_start(frame: pd.DataFrame, active_exchanges: list[str]) -> pd.Series:
    """Суммарный стартовый OI бирж, участвующих в ΔOI на каждом баре.

    Набор бирж определяется ровно непустыми ``delta_oi_<ex>``: это гарантирует,
    что числитель (``delta_oi_total``) и знаменатель (стартовый OI) на каждом баре
    собраны по одному и тому же набору валидных бирж.
    """
    bin_start = _numeric_column(frame, "oi_binance_start")
    bin_delta = _numeric_column(frame, "delta_oi_binance")
    total = bin_start.copy()
    for ex in active_exchanges:
        if ex == "binance":
            continue
        ex_start = _numeric_column(frame, f"oi_{ex}_start")
        ex_delta = _numeric_column(frame, f"delta_oi_{ex}")
        contribution = ex_start.where(ex_delta.notna(), 0.0).fillna(0.0)
        total = total.add(contribution, fill_value=0.0)
    return total.where(bin_delta.notna())


def _delta_oi_pct_series(frame: pd.DataFrame, active_exchanges: list[str]) -> pd.Series:
    """Относительный прирост OI в % к стартовому значению активных бирж."""
    delta_total = _numeric_column(frame, "delta_oi_total")
    total_start = _oi_total_start(frame, active_exchanges)
    result = pd.Series(np.nan, index=frame.index, dtype=np.float64)
    valid = delta_total.notna() & total_start.notna() & (total_start > _EPS)
    result.loc[valid] = delta_total.loc[valid] / total_start.loc[valid] * 100.0
    return result


def _atr14_context(
    frame: pd.DataFrame, seed_atr: float | None = None
) -> tuple[pd.Series, pd.Series]:
    """Wilder ATR(14) строго по закрытым свечам и ATR предыдущей закрытой свечи.

    Незакрытая LIVE-свеча не участвует в расчёте и не «дёргает» сглаживание.
    Возвращает две серии на индексе кадра: ATR текущей закрытой свечи и ATR
    предыдущей закрытой свечи (для отношения размаха бара к предыдущему ATR).

    ``seed_atr`` позволяет продолжить сглаживание с известного значения ATR
    (используется при домашнем пересчёте только live-хвоста из кэша аналитики).
    """
    empty = pd.Series(np.nan, index=frame.index, dtype=np.float64)
    if frame is None or frame.empty:
        return empty, empty.copy()

    if "is_live" in frame:
        live_mask = frame["is_live"].astype(bool)
    else:
        live_mask = pd.Series(False, index=frame.index, dtype=bool)
    closed = frame.loc[~live_mask]
    if closed.empty:
        return empty, empty.copy()

    high = _numeric_column(closed, "high")
    low = _numeric_column(closed, "low")
    close = _numeric_column(closed, "close")
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    tr.iloc[0] = high.iloc[0] - low.iloc[0]
    if seed_atr is not None and np.isfinite(float(seed_atr)):
        alpha = 1.0 / 14.0
        prev = float(seed_atr)
        tr_values = tr.to_numpy(dtype=np.float64)
        smoothed = np.empty(tr_values.size, dtype=np.float64)
        for idx in range(tr_values.size):
            prev = prev + alpha * (tr_values[idx] - prev)
            smoothed[idx] = prev
        atr = pd.Series(smoothed, index=tr.index, dtype=np.float64)
    else:
        atr = tr.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    prev_atr = atr.shift(1)

    atr_full = pd.Series(np.nan, index=frame.index, dtype=np.float64)
    prev_full = pd.Series(np.nan, index=frame.index, dtype=np.float64)
    atr_full.loc[closed.index] = atr.to_numpy(dtype=np.float64)
    prev_full.loc[closed.index] = prev_atr.to_numpy(dtype=np.float64)
    return atr_full, prev_full



def _range_ratio_series(frame: pd.DataFrame, window: int) -> pd.Series:
    """Отношение диапазона свечи к медиане диапазонов предыдущих N свечей."""
    bar_range = _numeric_column(frame, "high") - _numeric_column(frame, "low")
    bar_range = bar_range.where(bar_range >= 0)
    lookback = max(3, int(window))
    median_prev = bar_range.shift(1).rolling(
        lookback, min_periods=max(3, min(lookback, 5))
    ).median()
    return bar_range / median_prev.where(median_prev > _EPS)


def _volume_ratio_series(frame: pd.DataFrame, window: int = 20) -> pd.Series:
    """Отношение объёма свечи к медиане объёмов предыдущих N свечей (v2-активность)."""
    volume = _numeric_column(frame, "volume")
    volume = volume.where(volume >= 0)
    lookback = max(5, int(window))
    median_prev = volume.shift(1).rolling(
        lookback, min_periods=min(5, lookback)
    ).median()
    return volume / median_prev.where(median_prev > _EPS)


def _multi_bar_series(
    frame: pd.DataFrame, delta_oi_pct: pd.Series, params: RegimeParams
) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Скользящие суммы k баров и их Z-score со сдвигом базы на k (без самозагрязнения)."""
    k = _multi_window(params)
    fut_delta = _numeric_column(frame, "fut_delta")
    multi_doi = delta_oi_pct.rolling(k, min_periods=k).sum()
    multi_delta = fut_delta.rolling(k, min_periods=k).sum()
    floor_frac = max(0.0, float(getattr(params, "z_scale_floor_frac", 0.0)))
    z_multi_doi, _ = _rolling_robust_z(
        multi_doi, params.z_window, shift=k, floor_frac=floor_frac
    )
    z_multi_delta, _ = _rolling_robust_z(
        multi_delta, params.z_window, shift=k, floor_frac=floor_frac
    )
    return multi_doi, multi_delta, z_multi_doi, z_multi_delta


def _multi_window(params: RegimeParams) -> int:
    """Размер окна мульти-бар режима (защищён от некорректных значений)."""
    return max(3, min(6, int(params.multi_bar_window)))


def _multi_bar_persistence(
    frame: pd.DataFrame,
    multi_doi: pd.Series,
    multi_delta: pd.Series,
    params: RegimeParams,
) -> pd.Series:
    """Persistence-фильтр: реальное накопление/разгрузка вместо эха одиночной свечи."""
    k = _multi_window(params)
    result = pd.Series(False, index=frame.index, dtype=bool)
    n = len(frame)
    if n < k:
        return result

    doi = _numeric_column(frame, "delta_oi_total").to_numpy(dtype=np.float64)
    fut = _numeric_column(frame, "fut_delta").to_numpy(dtype=np.float64)
    sum_doi = multi_doi.to_numpy(dtype=np.float64)
    sum_delta = multi_delta.to_numpy(dtype=np.float64)
    min_matches = max(2, k // 2)

    for i in range(k - 1, n):
        doi_total = sum_doi[i]
        delta_total = sum_delta[i]
        if not np.isfinite(doi_total) or not np.isfinite(delta_total):
            continue
        doi_sign = _sign(float(doi_total))
        delta_sign = _sign(float(delta_total))
        if doi_sign == 0 or delta_sign == 0:
            continue

        start = i - k + 1
        window_doi = doi[start : i + 1]
        window_fut = fut[start : i + 1]
        if not np.all(np.isfinite(window_doi)) or not np.all(np.isfinite(window_fut)):
            continue

        doi_matches = int(np.count_nonzero(np.sign(window_doi) == doi_sign))
        delta_matches = int(np.count_nonzero(np.sign(window_fut) == delta_sign))
        if doi_matches < min_matches or delta_matches < min_matches:
            continue

        abs_doi = np.abs(window_doi)
        abs_delta = np.abs(window_fut)
        sum_abs_doi = float(abs_doi.sum())
        sum_abs_delta = float(abs_delta.sum())
        dominant_doi = sum_abs_doi > _EPS and float(abs_doi.max()) > 0.8 * sum_abs_doi
        dominant_delta = (
            sum_abs_delta > _EPS and float(abs_delta.max()) > 0.8 * sum_abs_delta
        )
        if dominant_doi and dominant_delta:
            continue

        result.iloc[i] = True
    return result


_BUILD_DIRECTION = {"LONG_BUILD": 1, "SHORT_BUILD": -1}


def _build_extreme_bar(bar: CandleBar, key: str) -> bool:
    """Экстремальный бар набора того же направления (S+ для шортов, L+ для лонгов)."""
    return bool(bar.is_anomaly and bar.regime_key == key)


def _price_stops_against_delta(bar: CandleBar, direction: int, params: RegimeParams) -> bool:
    """Явная остановка цены против знака сильной дельты (поглощение без тега)."""
    z_fut = bar.z_fut_delta
    if z_fut is None or _sign(z_fut) != direction:
        return False
    if abs(z_fut) < params.absorption_min_z_delta:
        return False
    if direction > 0:
        if bar.close <= bar.open:
            return True
        bar_range = bar.high - bar.low
        return (
            bar_range > _EPS
            and (bar.close - bar.low) / bar_range < params.absorption_close_ratio
        )
    if bar.close >= bar.open:
        return True
    bar_range = bar.high - bar.low
    return (
        bar_range > _EPS
        and (bar.close - bar.low) / bar_range > (1.0 - params.absorption_close_ratio)
    )


def _zone_climax_bar(bar: CandleBar, key: str, direction: int, params: RegimeParams) -> bool:
    """Кульминация: экстремальный бар набора, поглощение или остановка цены против дельты."""
    if _build_extreme_bar(bar, key):
        return True
    trap_side = "LONG_TRAP" if direction > 0 else "SHORT_TRAP"
    if bar.is_absorption and bar.absorption_side == trap_side:
        return True
    return _price_stops_against_delta(bar, direction, params)


def _classify_zone_subtype(
    segment: list[CandleBar], key: str, params: RegimeParams
) -> str | None:
    """Классифицирует подтип зоны набора: flat / initiative / climax.

    Для зон закрытия (LONG_CLOSE / SHORT_CLOSE) подтип не определяется.
    Приоритет — ``climax`` (последние 1–2 бара зоны), затем ``initiative``
    (первые 1–2 бара), иначе ``flat``. Для коротких зон (1–2 бара) «начало»
    и «конец» не перекрываются: первый бар — начало, последний — конец.
    """
    direction = _BUILD_DIRECTION.get(key)
    if direction is None or not segment:
        return None
    count = len(segment)
    if count <= 2:
        head = segment[:1]
        tail = segment[-1:]
    else:
        head = segment[:2]
        tail = segment[-2:]
    if any(_zone_climax_bar(bar, key, direction, params) for bar in tail):
        return "climax"
    if any(_build_extreme_bar(bar, key) for bar in head):
        return "initiative"
    return "flat"


def _multi_bar_zones(
    bars: list[CandleBar], visible_offset: int, params: RegimeParams
) -> list[MultiBarZone]:
    """Склеивает пересекающиеся окна одного режима в непрерывные зоны."""
    k = _multi_window(params)
    runs: list[list[object]] = []
    for full_index, bar in enumerate(bars):
        key = bar.multi_regime_key
        if key is None:
            continue
        window_start = max(0, full_index - k + 1)
        window_end = full_index
        if runs and runs[-1][0] == key and window_start <= int(runs[-1][2]) + 1:
            runs[-1][2] = window_end
        else:
            runs.append([key, window_start, window_end])

    zones: list[MultiBarZone] = []
    first_visible = max(0, int(visible_offset))
    last_visible = len(bars) - 1
    for key_obj, start_obj, end_obj in runs:
        key = str(key_obj)
        start = max(int(start_obj), first_visible)
        end = min(int(end_obj), last_visible)
        if start > end:
            continue
        segment = bars[start : end + 1]
        if not segment:
            continue

        doi_values = [bar.delta_oi_total for bar in segment if bar.delta_oi_total is not None]
        pct_values = [bar.delta_oi_pct for bar in segment if bar.delta_oi_pct is not None]
        z_doi_values = [bar.z_doi for bar in segment if bar.z_doi is not None]
        z_delta_values = [
            bar.z_fut_delta for bar in segment if bar.z_fut_delta is not None
        ]
        peak_z_doi = max(z_doi_values, key=abs) if z_doi_values else 0.0
        peak_z_delta = max(z_delta_values, key=abs) if z_delta_values else 0.0
        label, _marker, color = REGIME_META.get(key, ("", "", "#64748B"))

        zones.append(
            MultiBarZone(
                start_index=start - first_visible,
                end_index=end - first_visible,
                start_time_ms=segment[0].open_time_ms,
                end_time_ms=segment[-1].close_time_ms,
                regime_key=key,
                regime_label=label,
                color=color,
                bar_count=len(segment),
                sum_delta_oi=float(sum(doi_values)) if doi_values else 0.0,
                sum_delta_oi_pct=float(sum(pct_values)) if pct_values else None,
                sum_fut_delta=float(sum(bar.fut_delta for bar in segment)),
                peak_z_doi=float(peak_z_doi),
                peak_z_delta=float(peak_z_delta),
                price_low=float(min(bar.low for bar in segment)),
                price_high=float(max(bar.high for bar in segment)),
                subtype=_classify_zone_subtype(segment, key, params),
            )
        )
    return zones



# ==================== ТЕГИ ====================


def _absorption(
    bar_open: float,
    bar_close: float,
    bar_high: float,
    bar_low: float,
    z_fut: float | None,
    range_ratio: float | None,
    regime_key: str | None,
    params: RegimeParams,
) -> tuple[bool, str | None, str | None, str | None]:
    """Поглощение v1: отбой против дельты либо «усилие без результата».

    Возвращает ``(is_absorption, side, reason, kind)``; ``kind`` всегда
    ``"single"`` для v1 (односвечная формула).
    """
    if z_fut is None:
        return False, None, None, None
    bar_range = bar_high - bar_low
    close_pos = (bar_close - bar_low) / bar_range if bar_range > 0 else 0.5
    effort = (
        range_ratio is not None
        and np.isfinite(range_ratio)
        and range_ratio <= params.absorption_effort_range_ratio
    )

    if z_fut >= params.absorption_min_z_delta:
        reasons: list[str] = []
        if bar_close <= bar_open:
            reasons.append("медвежья свеча на позитивной дельте")
        if close_pos < params.absorption_close_ratio:
            reasons.append("закрытие в нижней трети")
        if effort:
            reasons.append("высокая дельта при сжатом диапазоне")
        if reasons:
            if regime_key == "SHORT_CLOSE":
                reasons.insert(0, "лимитное сопротивление при закрытии шортов")
            return True, "LONG_TRAP", "; ".join(reasons), "single"

    if z_fut <= -params.absorption_min_z_delta:
        reasons = []
        if bar_close >= bar_open:
            reasons.append("бычья свеча на негативной дельте")
        if close_pos > (1.0 - params.absorption_close_ratio):
            reasons.append("закрытие в верхней трети")
        if effort:
            reasons.append("высокая дельта при сжатом диапазоне")
        if reasons:
            if regime_key == "LONG_CLOSE":
                reasons.insert(0, "лимитная поддержка при закрытии лонгов")
            return True, "SHORT_TRAP", "; ".join(reasons), "single"

    return False, None, None, None


def _absorption_activity_ok(
    z_doi: float | None, vol_ratio: float | None, params: RegimeParams
) -> bool:
    """Подтверждение активностью для v2: И экстремальный ΔOI, И объём выше медианы."""
    z_ok = (
        z_doi is not None
        and np.isfinite(z_doi)
        and abs(z_doi) >= 0.5 * params.threshold_oi
    )
    vol_ok = vol_ratio is not None and np.isfinite(vol_ratio) and vol_ratio >= 0.8
    return bool(z_ok and vol_ok)


def _pair_activity_ok(
    z_doi: float | None,
    prev_z_doi: float | None,
    vol_ratio: float | None,
    prev_vol_ratio: float | None,
    params: RegimeParams,
) -> bool:
    """Активность пары баров для 2-барного v2: max по |z_doi| И max по объёму."""
    z_abs: list[float] = []
    for value in (z_doi, prev_z_doi):
        if value is not None and np.isfinite(float(value)):
            z_abs.append(abs(float(value)))
    vol_values: list[float] = []
    for value in (vol_ratio, prev_vol_ratio):
        if value is not None and np.isfinite(float(value)):
            vol_values.append(float(value))
    z_ok = bool(z_abs) and max(z_abs) >= 0.5 * params.threshold_oi
    vol_ok = bool(vol_values) and max(vol_values) >= 0.8
    return bool(z_ok and vol_ok)


def _absorption_v2(
    bar_open: float,
    bar_close: float,
    bar_high: float,
    bar_low: float,
    z_fut: float | None,
    z_doi: float | None,
    range_atr: float | None,
    atr14: float | None,
    regime_key: str | None,
    params: RegimeParams,
    *,
    vol_ratio: float | None = None,
    is_live: bool = False,
    prev_open: float | None = None,
    prev_close: float | None = None,
    prev_live: bool = True,
    delta2: float | None = None,
    z_delta2: float | None = None,
    prev_z_fut: float | None = None,
    prev_z_doi: float | None = None,
    prev_vol_ratio: float | None = None,
) -> tuple[bool, str | None, str | None, str | None]:
    """Поглощение v2: ATR-нормировка усилия, 2-барное поглощение и фильтр активности.

    Отличия от v1:
    * «усилие без результата» считается как ``range / ATR ≤ absorption_effort_atr``
      вместо сжатия к медианному диапазону;
    * добавлено 2-барное поглощение (накопленная дельта + сжатый прогресс к ATR
      либо возврат цены 2-й свечой против знака дельты);
    * фильтр активности: ``|z_doi| >= 0.5·threshold_oi`` **И** объём
      ``>= 0.8`` медианы; для 2-барной ветки активность проверяется по паре
      баров (``max`` по ``|z_doi|`` и ``max`` по объёму).

    Возвращает ``(is_absorption, side, reason, kind)``; ``kind`` —
    ``"single"`` (односвечная ветка) или ``"two_bar"`` (2-барная ветка).
    """
    activity_ok = _absorption_activity_ok(z_doi, vol_ratio, params)
    pair_activity_ok = _pair_activity_ok(
        z_doi, prev_z_doi, vol_ratio, prev_vol_ratio, params
    )
    bar_range = bar_high - bar_low
    close_pos = (bar_close - bar_low) / bar_range if bar_range > 0 else 0.5
    effort_atr = float(params.absorption_effort_atr)
    effort = (
        range_atr is not None and np.isfinite(range_atr) and range_atr <= effort_atr
    )

    if activity_ok and z_fut is not None:
        if z_fut >= params.absorption_min_z_delta:
            reasons: list[str] = []
            if bar_close <= bar_open:
                reasons.append("медвежья свеча на позитивной дельте")
            if close_pos < params.absorption_close_ratio:
                reasons.append("закрытие в нижней трети")
            if effort:
                reasons.append(
                    f"высокая дельта при сжатом диапазоне (≤ {effort_atr:.2f}× ATR)"
                )
            if reasons:
                if regime_key == "SHORT_CLOSE":
                    reasons.insert(0, "лимитное сопротивление при закрытии шортов")
                return True, "LONG_TRAP", "; ".join(reasons), "single"

        if z_fut <= -params.absorption_min_z_delta:
            reasons = []
            if bar_close >= bar_open:
                reasons.append("бычья свеча на негативной дельте")
            if close_pos > (1.0 - params.absorption_close_ratio):
                reasons.append("закрытие в верхней трети")
            if effort:
                reasons.append(
                    f"высокая дельта при сжатом диапазоне (≤ {effort_atr:.2f}× ATR)"
                )
            if reasons:
                if regime_key == "LONG_CLOSE":
                    reasons.insert(0, "лимитная поддержка при закрытии лонгов")
                return True, "SHORT_TRAP", "; ".join(reasons), "single"

    # ---- Многосвечное (2 бара) поглощение: актуально для 1h ----
    if (
        pair_activity_ok
        and not is_live
        and not prev_live
        and prev_open is not None
        and prev_close is not None
        and delta2 is not None
        and np.isfinite(delta2)
        and abs(delta2) > _EPS
        and atr14 is not None
        and np.isfinite(atr14)
        and atr14 > _EPS
    ):
        direction = _sign(delta2)
        z_delta2_ok = (
            z_delta2 is not None
            and np.isfinite(z_delta2)
            and abs(z_delta2) >= params.absorption_min_z_delta
            and _sign(z_delta2) == direction
        )
        current_ok = (
            z_fut is not None
            and np.isfinite(z_fut)
            and abs(z_fut) >= params.absorption_min_z_delta
            and _sign(z_fut) == direction
        )
        prev_ok = (
            prev_z_fut is not None
            and np.isfinite(prev_z_fut)
            and abs(prev_z_fut) >= params.absorption_min_z_delta
            and _sign(prev_z_fut) == direction
        )
        if z_delta2_ok or current_ok or prev_ok:
            progress_atr = abs(bar_close - prev_open) / atr14
            compressed = progress_atr <= effort_atr
            returned = (
                (bar_close - bar_open) * direction < -_EPS
                or (bar_close - prev_close) * direction < -_EPS
            )
            if compressed or returned:
                reasons = []
                if compressed:
                    reasons.append(
                        f"2 бара: прогресс {progress_atr:.2f}× ATR ≤ {effort_atr:.2f}"
                    )
                if returned:
                    reasons.append("2-я свеча вернула цену против дельты")
                if direction > 0:
                    if regime_key == "SHORT_CLOSE":
                        reasons.insert(0, "лимитное сопротивление при закрытии шортов")
                    return True, "LONG_TRAP", "; ".join(reasons), "two_bar"
                if regime_key == "LONG_CLOSE":
                    reasons.insert(0, "лимитная поддержка при закрытии лонгов")
                return True, "SHORT_TRAP", "; ".join(reasons), "two_bar"

    return False, None, None, None


def _spot_status(
    z_spot: float | None,
    z_fut: float | None,
    z_doi: float | None,
    spot_available: bool,
    params: RegimeParams,
) -> str:
    """Статус спота: подтверждение, дивергенция, пассивный спот или нейтрально."""
    if not spot_available or z_spot is None:
        return SPOT_STATUS_UNAVAILABLE if not spot_available else SPOT_STATUS_NEUTRAL

    spot_sign = _sign(z_spot)
    fut_sign = _sign(z_fut)
    abs_spot = abs(z_spot)
    abs_doi = abs(z_doi) if z_doi is not None else 0.0

    if spot_sign != 0 and spot_sign == fut_sign and abs_spot >= params.spot_sync_min_z:
        return SPOT_STATUS_SYNC

    divergence = (
        spot_sign != 0
        and fut_sign != 0
        and spot_sign != fut_sign
        and abs_spot >= params.spot_div_min_z
    )
    if divergence:
        return SPOT_STATUS_DIV

    passive = (
        abs_spot < params.spot_dead_max_z
        and z_doi is not None
        and abs_doi >= params.spot_dead_extreme_oi_z
    )
    if passive:
        return SPOT_STATUS_PASSIVE

    return SPOT_STATUS_NEUTRAL


# ==================== УРОВНИ И СТАТИСТИКА ====================


def trap_level_candidates(
    bars: list[CandleBar], params: RegimeParams
) -> list[TrapLevel]:
    """Строит ВСЕ уровни «застрявших» участников, включая митигированные.

    Единая геометрия зоны (SSOT для графика, митигации, статистики и CSV):
    * ``price_low = bar.low``, ``price_high = bar.high`` — полный диапазон свечи;
    * ``price_mid`` (линия и подпись цены на графике) = защитная граница:
      ``price_low`` для SUPPORT, ``price_high`` для RESISTANCE;
    * митигация — закрытие свечи строго за этой же защитной границей
      (``close < price_low`` для SUPPORT, ``close > price_high`` для RESISTANCE).

    Поиск снятия уровня выполняется через сегментные деревья минимума/максимума
    по close за O(log n) на бар → итоговая сложность O(n log n) вместо O(n²).
    Митигированные уровни помечаются ``is_mitigated=True`` и
    ``mitigated_at_index`` — они нужны исторической статистике (без ошибки
    выжившего), но не попадают в проекцию на графике.

    Поглощения дают уровень только при подтверждении OI (``is_anomaly``),
    то есть когда на свече гарантированно рисуется маркер поглощения.
    Standalone-поглощения («Поглощение без OI») уровней не создают.

    Маппинг сторон (зафиксирован):
    * ``LONG_BUILD`` → SUPPORT, ``SHORT_BUILD`` → RESISTANCE;
    * ``SHORT_TRAP`` → SUPPORT (поглощение продавцов у поддержки),
      ``LONG_TRAP`` → RESISTANCE (поглощение покупателей у сопротивления).
    """
    levels: list[TrapLevel] = []
    if not bars:
        return levels
    closed_last = len(bars) - 1
    while closed_last >= 0 and bars[closed_last].is_live:
        closed_last -= 1
    if closed_last < 0:
        return levels

    size = 1
    while size <= closed_last:
        size <<= 1
    inf = float("inf")
    min_tree = [inf] * (2 * size)
    max_tree = [-inf] * (2 * size)
    for pos in range(closed_last + 1):
        close_value = float(bars[pos].close)
        min_tree[size + pos] = close_value
        max_tree[size + pos] = close_value
    for node in range(size - 1, 0, -1):
        left = node * 2
        min_tree[node] = min(min_tree[left], min_tree[left + 1])
        max_tree[node] = max(max_tree[left], max_tree[left + 1])

    def _find_less(
        node: int, nl: int, nr: int, ql: int, qr: int, threshold: float
    ) -> int | None:
        """Первый индекс в [ql; qr], где close < threshold (левосторонний приоритет)."""
        if nr < ql or qr < nl or min_tree[node] >= threshold:
            return None
        if nl == nr:
            return nl if nl <= closed_last and min_tree[node] < threshold else None
        mid = (nl + nr) // 2
        found = _find_less(node * 2, nl, mid, ql, qr, threshold)
        if found is not None:
            return found
        return _find_less(node * 2 + 1, mid + 1, nr, ql, qr, threshold)

    def _find_greater(
        node: int, nl: int, nr: int, ql: int, qr: int, threshold: float
    ) -> int | None:
        """Первый индекс в [ql; qr], где close > threshold (левосторонний приоритет)."""
        if nr < ql or qr < nl or max_tree[node] <= threshold:
            return None
        if nl == nr:
            return nl if nl <= closed_last and max_tree[node] > threshold else None
        mid = (nl + nr) // 2
        found = _find_greater(node * 2, nl, mid, ql, qr, threshold)
        if found is not None:
            return found
        return _find_greater(node * 2 + 1, mid + 1, nr, ql, qr, threshold)

    for index, bar in enumerate(bars):
        if bar.is_live or bar.is_warmup or not bar.has_oi:
            continue
        # «Поглощение без OI» — исключительно визуальный слой (янтарные ромбы),
        # уровни ловушек и статистика «Зона Ловушки» его не используют.
        if bar.is_standalone_absorption:
            continue
        strength = max(abs(bar.z_doi or 0.0), abs(bar.z_fut_delta or 0.0))
        side: str | None = None
        absorption_kind: str | None = None
        if (
            bar.regime_key in ("LONG_BUILD", "SHORT_BUILD")
            and strength >= params.trap_level_min_z
        ):
            side = "SUPPORT" if bar.regime_key == "LONG_BUILD" else "RESISTANCE"
        if side is None:
            # Уровень «Погл.» создаётся только при подтверждении OI (is_anomaly):
            # это гарантирует видимый маркер поглощения на свече старта.
            strong_absorption = bool(
                bar.is_absorption
                and bar.is_anomaly
                and not bar.is_standalone_absorption
            )
            if not strong_absorption:
                continue
            if bar.absorption_side == "LONG_TRAP":
                side = "RESISTANCE"
            elif bar.absorption_side == "SHORT_TRAP":
                side = "SUPPORT"
            else:
                continue
            absorption_kind = bar.absorption_kind or "single"

        price_low = float(bar.low)
        price_high = float(bar.high)
        line_price = price_low if side == "SUPPORT" else price_high
        regime_key = (
            bar.regime_key
            if absorption_kind is None and bar.regime_key
            else (
                "ABSORPTION_RESISTANCE"
                if side == "RESISTANCE"
                else "ABSORPTION_SUPPORT"
            )
        )

        if side == "SUPPORT":
            broken_at = _find_less(1, 0, size - 1, index + 1, closed_last, price_low)
        else:
            broken_at = _find_greater(
                1, 0, size - 1, index + 1, closed_last, price_high
            )
        levels.append(
            TrapLevel(
                start_index=index,
                end_index=closed_last,
                open_time_ms=bar.open_time_ms,
                price_low=float(price_low),
                price_high=float(price_high),
                price_mid=float(line_price),
                side=side,
                regime_key=regime_key,
                strength=float(strength),
                is_mitigated=broken_at is not None,
                mitigated_at_index=(int(broken_at) if broken_at is not None else None),
                absorption_kind=absorption_kind,
            )
        )
    return levels


def _trap_levels(bars: list[CandleBar], params: RegimeParams) -> list[TrapLevel]:
    """Актуальные (немитигированные) уровни ловушек для проекции на графике."""
    candidates = trap_level_candidates(bars, params)
    active = [level for level in candidates if not level.is_mitigated]
    return active[-_MAX_TRAP_LEVELS:]


def multi_bar_zones_all(
    bars: list[CandleBar], params: RegimeParams
) -> list[MultiBarZone]:
    """Все непрерывные «М-бар» зоны по всей истории (индексы — от начала bars)."""
    if not bars:
        return []
    return _multi_bar_zones(bars, 0, params)


def _median_or_none(values: list[float]) -> float | None:
    clean = [float(v) for v in values if np.isfinite(float(v))]
    if not clean:
        return None
    return float(np.median(clean))


def _outcome_horizons(params: RegimeParams) -> tuple[int, ...]:
    """Горизонты статистики из параметров (с fallback на _OUTCOME_HORIZONS)."""
    raw = getattr(params, "outcome_horizons", None) or _OUTCOME_HORIZONS
    values: list[int] = []
    for item in raw:
        try:
            horizon = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= horizon <= 100 and horizon not in values:
            values.append(horizon)
    if not values:
        return _OUTCOME_HORIZONS
    return tuple(sorted(values)[:6])


def _outcome_stats(
    bars: list[CandleBar], horizons: tuple[int, ...] | None = None
) -> OutcomeStats:
    """Медианная отработка событий по горизонтам без заглядывания в будущее.

    Бары без OI (старше 30-дневного окна Binance OI) в статистику не попадают.
    """
    horizon_list = tuple(horizons) if horizons else _OUTCOME_HORIZONS
    groups: dict[str, list[int]] = {}
    for index, bar in enumerate(bars):
        if bar.is_live or bar.is_warmup or not bar.has_oi:
            continue
        if bar.is_anomaly and bar.regime_key:
            groups.setdefault(bar.regime_key, []).append(index)
        if bar.is_absorption:
            groups.setdefault("ABSORPTION", []).append(index)

    rows: list[RegimeOutcomeRow] = []
    for key in _OUTCOME_GROUP_ORDER:
        positions = groups.get(key, [])
        if not positions:
            continue
        horizons: list[OutcomeHorizonRow] = []
        for horizon in horizon_list:
            mfe: list[float] = []
            mae: list[float] = []
            closes: list[float] = []
            for pos in positions:
                if pos + horizon >= len(bars):
                    continue
                window = bars[pos + 1 : pos + horizon + 1]
                if len(window) < horizon or any(item.is_live for item in window):
                    continue
                base_close = bars[pos].close
                if base_close <= 0:
                    continue
                mfe.append((max(item.high for item in window) - base_close) / base_close * 100.0)
                mae.append((min(item.low for item in window) - base_close) / base_close * 100.0)
                closes.append((window[-1].close - base_close) / base_close * 100.0)
            horizons.append(
                OutcomeHorizonRow(
                    horizon=horizon,
                    n=len(mfe),
                    mfe_pct=_median_or_none(mfe),
                    mae_pct=_median_or_none(mae),
                    close_pct=_median_or_none(closes),
                )
            )
        rows.append(
            RegimeOutcomeRow(
                regime_key=key,
                label=_OUTCOME_LABELS.get(key, key),
                count=len(positions),
                horizons=horizons,
            )
        )
    return OutcomeStats(rows=rows, generated_bars=len(bars))



# ==================== ОСНОВНОЙ РАСЧЁТ ====================


def coverage_from_bars(bars: list[CandleBar]) -> ArchiveCoverage:
    """Покрытие OI-архива по рассчитанным закрытым барам."""
    oi_values = [int(bar.open_time_ms) for bar in bars if not bar.is_live and bar.has_oi]
    total_closed = sum(1 for bar in bars if not bar.is_live)
    if not oi_values:
        return ArchiveCoverage(None, None, 0, total_closed)
    return ArchiveCoverage(min(oi_values), max(oi_values), len(oi_values), total_closed)


def _compute_bars_full(
    frame: pd.DataFrame,
    active_exchanges: list[str],
    params: RegimeParams,
    *,
    fetched_at_ms: int,
    step_ms: int,
    atr_seed: float | None = None,
) -> list[CandleBar]:
    """Считает CandleBar по всем строкам выровненного кадра (без обрезки visible)."""
    active_exchanges = list(active_exchanges or ["binance"])
    z_window = max(1, int(params.z_window))
    floor_frac = max(0.0, float(getattr(params, "z_scale_floor_frac", 0.0)))
    delta_oi_total_s = _numeric_column(frame, "delta_oi_total")
    fut_delta_s = _numeric_column(frame, "fut_delta")
    delta_oi_pct_s = _delta_oi_pct_series(frame, active_exchanges)
    atr_s, atr_prev_s = _atr14_context(frame, atr_seed)

    # Сила — по %ΔOI; если стартовый OI неизвестен, используем абсолютный ΔOI.
    z_pct, warm_pct = _rolling_robust_z(delta_oi_pct_s, z_window, floor_frac=floor_frac)
    z_abs, warm_abs = _rolling_robust_z(delta_oi_total_s, z_window, floor_frac=floor_frac)
    z_doi = z_pct.where(delta_oi_pct_s.notna(), z_abs)
    warm_doi = warm_pct.where(delta_oi_pct_s.notna(), warm_abs).astype(bool)
    z_fut, warm_fut = _rolling_robust_z(fut_delta_s, z_window, floor_frac=floor_frac)
    z_spot, _warm_spot = _rolling_robust_z(
        _numeric_column(frame, "spot_delta"), z_window, floor_frac=floor_frac
    )
    range_ratio_s = _range_ratio_series(frame, z_window)
    multi_doi_s, multi_delta_s, z_multi_doi_s, z_multi_delta_s = _multi_bar_series(
        frame, delta_oi_pct_s, params
    )
    multi_persist_s = _multi_bar_persistence(frame, multi_doi_s, multi_delta_s, params)

    # ---- numpy-проекции вместо iterrows(): строки кадра читаются по позиции ----
    row_count = len(frame)
    timestamps = frame.index.to_numpy(dtype=np.int64)

    use_absorption_v2 = (
        str(getattr(params, "absorption_mode", "v1")).strip().lower() == "v2"
    )
    if use_absorption_v2:
        vol_ratio_s = _volume_ratio_series(frame, 20)
        fut_delta2_s = fut_delta_s.rolling(2, min_periods=2).sum()
        z_delta2_s, _ = _rolling_robust_z(
            fut_delta2_s, z_window, shift=2, floor_frac=floor_frac
        )
        vol_ratio_arr = vol_ratio_s.to_numpy(dtype=np.float64)
        delta2_arr = fut_delta2_s.to_numpy(dtype=np.float64)
        z_delta2_arr = z_delta2_s.to_numpy(dtype=np.float64)
    else:
        vol_ratio_arr = np.full(row_count, np.nan, dtype=np.float64)
        delta2_arr = np.full(row_count, np.nan, dtype=np.float64)
        z_delta2_arr = np.full(row_count, np.nan, dtype=np.float64)

    def _frame_column(name: str) -> np.ndarray:
        if name not in frame:
            return np.full(row_count, np.nan, dtype=np.float64)
        return pd.to_numeric(frame[name], errors="coerce").to_numpy(dtype=np.float64)

    def _frame_bool(name: str) -> np.ndarray:
        if name not in frame:
            return np.zeros(row_count, dtype=bool)
        return frame[name].astype(bool).to_numpy()

    open_arr = _frame_column("open")
    high_arr = _frame_column("high")
    low_arr = _frame_column("low")
    close_arr = _frame_column("close")
    volume_arr = _frame_column("volume")
    taker_arr = _frame_column("taker_buy")
    fut_arr = _frame_column("fut_delta")
    delta_total_arr = _frame_column("delta_oi_total")
    spot_delta_arr = _frame_column("spot_delta")
    spot_avail_arr = _frame_bool("spot_available")
    live_arr = _frame_bool("is_live")
    live_est_arr = _frame_bool("live_start_estimated")
    close_time_arr = _frame_column("close_time_ms")
    basis_arr = _frame_column("basis_pct")
    funding_arr = _frame_column("funding_rate")
    frame_pct_arr = _frame_column("delta_oi_pct") if "delta_oi_pct" in frame else None

    z_doi_arr = z_doi.to_numpy(dtype=np.float64)
    z_fut_arr = z_fut.to_numpy(dtype=np.float64)
    z_spot_arr = z_spot.to_numpy(dtype=np.float64)
    delta_pct_arr = delta_oi_pct_s.to_numpy(dtype=np.float64)
    pct_valid_arr = delta_oi_pct_s.notna().to_numpy()
    warm_doi_arr = warm_doi.to_numpy(dtype=bool)
    warm_fut_arr = warm_fut.to_numpy(dtype=bool)
    range_ratio_arr = range_ratio_s.to_numpy(dtype=np.float64)
    atr_arr = atr_s.to_numpy(dtype=np.float64)
    atr_prev_arr = atr_prev_s.to_numpy(dtype=np.float64)
    multi_doi_arr = multi_doi_s.to_numpy(dtype=np.float64)
    multi_delta_arr = multi_delta_s.to_numpy(dtype=np.float64)
    z_multi_doi_arr = z_multi_doi_s.to_numpy(dtype=np.float64)
    z_multi_delta_arr = z_multi_delta_s.to_numpy(dtype=np.float64)
    multi_persist_arr = multi_persist_s.to_numpy(dtype=bool)
    exchange_arrays: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {
        ex: (
            _frame_column(f"delta_oi_{ex}"),
            _frame_column(f"oi_{ex}_start"),
            _frame_column(f"oi_{ex}_end"),
        )
        for ex in active_exchanges
    }

    bars_full: list[CandleBar] = []
    last_closed_atr: float | None = None
    for pos in range(row_count):
        ts = int(timestamps[pos])
        z_doi_val = _opt_float(z_doi_arr[pos])
        z_fut_val = _opt_float(z_fut_arr[pos])
        z_spot_val = _opt_float(z_spot_arr[pos])
        delta_total = _opt_float(delta_total_arr[pos])
        delta_by_exchange: dict[str, float] = {}
        oi_start_by_exchange: dict[str, float] = {}
        oi_end_by_exchange: dict[str, float] = {}
        for ex, (ex_delta_arr, ex_start_arr, ex_end_arr) in exchange_arrays.items():
            ex_delta = _opt_float(ex_delta_arr[pos])
            if ex_delta is not None:
                delta_by_exchange[ex] = ex_delta
            ex_start = _opt_float(ex_start_arr[pos])
            if ex_start is not None:
                oi_start_by_exchange[ex] = ex_start
            ex_end = _opt_float(ex_end_arr[pos])
            if ex_end is not None:
                oi_end_by_exchange[ex] = ex_end
        delta_pct = _opt_float(frame_pct_arr[pos]) if frame_pct_arr is not None else None
        if delta_pct is None:
            delta_pct = _opt_float(delta_pct_arr[pos])
        spot_delta = _opt_float(spot_delta_arr[pos])
        spot_available = bool(spot_avail_arr[pos]) and spot_delta is not None
        is_live = bool(live_arr[pos])
        is_warmup = bool(warm_doi_arr[pos] or warm_fut_arr[pos])
        fut_delta = _opt_float(fut_arr[pos])
        range_ratio = _opt_float(range_ratio_arr[pos])
        # Шкала, в которой посчитан z_doi: %ΔOI или абсолютный ΔOI (fallback).
        z_doi_source: str | None = None
        if z_doi_val is not None:
            z_doi_source = "pct" if bool(pct_valid_arr[pos]) else "abs"

        regime_key: str | None = None
        regime_label: str | None = None
        marker: str | None = None
        color: str | None = None
        strength_ok = (
            not is_warmup
            and z_doi_val is not None
            and z_fut_val is not None
            and abs(z_doi_val) >= params.threshold_oi
            and abs(z_fut_val) >= params.threshold_delta
        )
        # Квадрант режима определяется фактическими знаками ΔOI и дельты,
        # а не знаками Z-score (Z может быть отрицательным при слабом росте).
        doi_sign = _sign(delta_total)
        fut_sign = _sign(fut_delta)
        z_doi_sign = _sign(z_doi_val)
        z_fut_sign = _sign(z_fut_val)
        signs_match = (
            doi_sign != 0
            and fut_sign != 0
            and doi_sign == z_doi_sign
            and fut_sign == z_fut_sign
        )
        is_anomaly = bool(strength_ok and signs_match)
        if is_anomaly:
            if fut_sign > 0 and doi_sign > 0:
                regime_key = "LONG_BUILD"
            elif fut_sign < 0 and doi_sign < 0:
                regime_key = "LONG_CLOSE"
            elif fut_sign > 0 and doi_sign < 0:
                regime_key = "SHORT_CLOSE"
            elif fut_sign < 0 and doi_sign > 0:
                regime_key = "SHORT_BUILD"
            if regime_key is not None:
                regime_label, marker, color = REGIME_META[regime_key]

        bar_open = float(open_arr[pos])
        bar_high = float(high_arr[pos])
        bar_low = float(low_arr[pos])
        bar_close = float(close_arr[pos])

        # ---- Wilder ATR(14): по закрытым свечам, LIVE наследует последний ATR ----
        bar_range = max(0.0, bar_high - bar_low)
        atr14_val: float | None
        range_atr_val: float | None = None
        if is_live:
            atr14_val = last_closed_atr
            if atr14_val is not None and atr14_val > _EPS:
                range_atr_val = bar_range / atr14_val
        else:
            atr14_val = _opt_float(atr_arr[pos])
            prev_atr_val = _opt_float(atr_prev_arr[pos])
            if prev_atr_val is not None and prev_atr_val > _EPS:
                range_atr_val = bar_range / prev_atr_val
            if atr14_val is not None:
                last_closed_atr = atr14_val
        atr14_pct_val = (
            atr14_val / bar_close * 100.0
            if atr14_val is not None and bar_close > _EPS
            else None
        )

        if use_absorption_v2:
            is_absorption, absorption_side, absorption_reason, absorption_kind = _absorption_v2(
                bar_open,
                bar_close,
                bar_high,
                bar_low,
                z_fut_val,
                z_doi_val,
                range_atr_val,
                atr14_val,
                regime_key,
                params,
                vol_ratio=_opt_float(vol_ratio_arr[pos]),
                is_live=is_live,
                prev_open=_opt_float(open_arr[pos - 1]) if pos > 0 else None,
                prev_close=_opt_float(close_arr[pos - 1]) if pos > 0 else None,
                prev_live=bool(live_arr[pos - 1]) if pos > 0 else True,
                delta2=_opt_float(delta2_arr[pos]),
                z_delta2=_opt_float(z_delta2_arr[pos]),
                prev_z_fut=_opt_float(z_fut_arr[pos - 1]) if pos > 0 else None,
                prev_z_doi=_opt_float(z_doi_arr[pos - 1]) if pos > 0 else None,
                prev_vol_ratio=_opt_float(vol_ratio_arr[pos - 1]) if pos > 0 else None,
            )
        else:
            is_absorption, absorption_side, absorption_reason, absorption_kind = _absorption(
                bar_open,
                bar_close,
                bar_high,
                bar_low,
                z_fut_val,
                range_ratio,
                regime_key,
                params,
            )
        spot_status = _spot_status(
            z_spot_val, z_fut_val, z_doi_val, spot_available, params
        )

        # ---- Доминирование одной биржи в ΔOI ----
        dominant_exchange: str | None = None
        dominant_share: float | None = None
        is_single_exchange_led = False
        if len(delta_by_exchange) >= 2:
            abs_values = {ex: abs(value) for ex, value in delta_by_exchange.items()}
            total_abs = float(sum(abs_values.values()))
            if total_abs > _EPS:
                dominant_exchange = max(abs_values, key=abs_values.__getitem__)
                dominant_share = abs_values[dominant_exchange] / total_abs
                threshold = 0.70 if len(delta_by_exchange) >= 3 else 0.75
                is_single_exchange_led = bool(
                    dominant_share >= threshold and abs_values[dominant_exchange] > _EPS
                )

        live_progress = 1.0
        if is_live:
            live_progress = _clamp01(
                (int(fetched_at_ms) - ts) / max(1, step_ms)
            )

        multi_doi_val = _opt_float(multi_doi_arr[pos])
        multi_delta_val = _opt_float(multi_delta_arr[pos])
        z_multi_doi_val = _opt_float(z_multi_doi_arr[pos])
        z_multi_delta_val = _opt_float(z_multi_delta_arr[pos])
        multi_regime_key: str | None = None
        if (
            multi_doi_val is not None
            and multi_delta_val is not None
            and z_multi_doi_val is not None
            and z_multi_delta_val is not None
            and abs(z_multi_doi_val) >= params.multi_bar_threshold_oi
            and abs(z_multi_delta_val) >= params.multi_bar_threshold_delta
            and _sign(multi_doi_val) == _sign(z_multi_doi_val) != 0
            and _sign(multi_delta_val) == _sign(z_multi_delta_val) != 0
            and bool(multi_persist_arr[pos])
        ):
            if multi_delta_val > 0 and multi_doi_val > 0:
                multi_regime_key = "LONG_BUILD"
            elif multi_delta_val < 0 and multi_doi_val < 0:
                multi_regime_key = "LONG_CLOSE"
            elif multi_delta_val > 0 and multi_doi_val < 0:
                multi_regime_key = "SHORT_CLOSE"
            elif multi_delta_val < 0 and multi_doi_val > 0:
                multi_regime_key = "SHORT_BUILD"

        close_time_val = _opt_float(close_time_arr[pos])
        bars_full.append(
            CandleBar(
                open_time_ms=ts,
                close_time_ms=(
                    int(close_time_val)
                    if close_time_val is not None
                    else ts + step_ms - 1
                ),
                open=bar_open,
                high=bar_high,
                low=bar_low,
                close=bar_close,
                volume_base=float(volume_arr[pos]),
                taker_buy_base=float(taker_arr[pos]),
                fut_delta=float(fut_delta or 0.0),
                spot_available=spot_available,
                spot_delta=spot_delta,
                delta_oi_total=delta_total,
                is_live=is_live,
                live_start_estimated=bool(live_est_arr[pos]),
                is_warmup=is_warmup,
                has_oi=delta_total is not None,
                z_doi=z_doi_val,
                z_fut_delta=z_fut_val,
                z_spot_delta=z_spot_val,
                regime_key=regime_key,
                regime_label=regime_label,
                marker=marker,
                color=color,
                is_anomaly=bool(is_anomaly and regime_key is not None),
                is_absorption=is_absorption,
                absorption_side=absorption_side,
                absorption_reason=absorption_reason,
                spot_status=spot_status,
                delta_oi_pct=delta_pct,
                delta_oi_by_exchange=delta_by_exchange,
                oi_start_by_exchange=oi_start_by_exchange,
                oi_end_by_exchange=oi_end_by_exchange,
                dominant_exchange=dominant_exchange,
                dominant_share=dominant_share,
                is_single_exchange_led=is_single_exchange_led,
                live_progress=live_progress,
                range_ratio=range_ratio,
                is_standalone_absorption=bool(
                    is_absorption and not is_anomaly and not is_warmup
                ),
                absorption_kind=absorption_kind,
                basis_pct=_opt_float(basis_arr[pos]),
                funding_rate=_opt_float(funding_arr[pos]),
                multi_regime_key=multi_regime_key,
                z_multi_doi=z_multi_doi_val,
                z_multi_delta=z_multi_delta_val,
                atr14=atr14_val,
                atr14_pct=atr14_pct_val,
                range_atr=range_atr_val,
                z_doi_source=z_doi_source,
            )
        )

    return bars_full


def analyze_frame(
    aligned: AlignedRegimeData,
    params: RegimeParams,
    symbol: str,
    *,
    fetched_at_ms: int,
    step_ms: int,
    stats_filters: tuple[bool, bool, bool] = (False, False, False),
) -> RegimeBundle:
    """Считает Z-score, режимы, теги и собирает видимый bundle."""
    frame = aligned.frame
    if frame is None or frame.empty:
        raise RuntimeError("Нет данных для расчёта OI & Delta Regime")
    active_exchanges: list[str] = list(aligned.active_exchanges or ["binance"])
    bars_full = _compute_bars_full(
        frame,
        active_exchanges,
        params,
        fetched_at_ms=fetched_at_ms,
        step_ms=step_ms,
    )
    return _assemble_bundle(
        bars_full,
        aligned,
        params,
        symbol,
        fetched_at_ms=fetched_at_ms,
        step_ms=step_ms,
        stats_filters=stats_filters,
    )


def _assemble_bundle(
    bars_full: list[CandleBar],
    aligned: AlignedRegimeData,
    params: RegimeParams,
    symbol: str,
    *,
    fetched_at_ms: int,
    step_ms: int,
    outcome_stats: OutcomeStats | None = None,
    setup_stats: SetupStats | None = None,
    archive_coverage: ArchiveCoverage | None = None,
    cache_hit: bool = False,
    stats_filters: tuple[bool, bool, bool] = (False, False, False),
) -> RegimeBundle:
    """Собирает видимый хвост графика, события, зоны и статистику из bars_full."""
    active_exchanges: list[str] = list(aligned.active_exchanges or ["binance"])
    horizons = _outcome_horizons(params)
    filters_key = tuple(bool(v) for v in stats_filters)
    if outcome_stats is None:
        outcome_stats = _outcome_stats(bars_full, horizons)
    if setup_stats is None:
        setup_stats = compute_setup_stats(
            bars_full,
            params,
            horizons,
            only_absorption=filters_key[0],
            hide_weak_spot=filters_key[1],
            hide_closes=filters_key[2],
        )
    if archive_coverage is None:
        archive_coverage = coverage_from_bars(bars_full)
    visible = bars_full[-max(1, int(params.visible_bars)) :]
    multi_zones = _multi_bar_zones(
        bars_full, len(bars_full) - len(visible), params
    )
    events: list[AnomalyEvent] = []
    for index, bar in enumerate(visible):
        if not bar.is_anomaly or bar.regime_key is None:
            continue
        events.append(
            AnomalyEvent(
                bar_index=index,
                open_time_ms=bar.open_time_ms,
                timeframe=params.timeframe,
                regime_key=bar.regime_key,
                regime_label=bar.regime_label or "",
                marker=bar.marker or "",
                color=bar.color or "#64748B",
                z_doi=bar.z_doi or 0.0,
                z_fut_delta=bar.z_fut_delta or 0.0,
                z_spot_delta=bar.z_spot_delta,
                fut_delta=bar.fut_delta,
                spot_delta=bar.spot_delta,
                delta_oi_total=bar.delta_oi_total,
                spot_status=bar.spot_status,
                is_absorption=bar.is_absorption,
                absorption_reason=bar.absorption_reason,
                is_live=bar.is_live,
                delta_oi_pct=bar.delta_oi_pct,
                delta_oi_by_exchange=dict(bar.delta_oi_by_exchange),
                dominant_exchange=bar.dominant_exchange,
                dominant_share=bar.dominant_share,
                is_single_exchange_led=bar.is_single_exchange_led,
                live_progress=bar.live_progress,
                basis_pct=bar.basis_pct,
                funding_rate=bar.funding_rate,
                is_standalone_absorption=bar.is_standalone_absorption,
                atr14=bar.atr14,
                range_atr=bar.range_atr,
            )
        )
    events.reverse()

    display_time = datetime.fromtimestamp(
        max(0, int(fetched_at_ms)) / 1000.0, tz=timezone.utc
    ) + timedelta(hours=int(params.tz_offset_hours))
    live_open = next((bar.open_time_ms for bar in visible if bar.is_live), None)
    oi_unavailable_before: int | None = None
    for index, bar in enumerate(visible):
        if bar.has_oi:
            if index > 0:
                oi_unavailable_before = index
            break

    current_atr14: float | None = None
    current_atr14_pct: float | None = None
    for bar in reversed(visible):
        if not bar.is_live and bar.atr14 is not None:
            current_atr14 = bar.atr14
            current_atr14_pct = bar.atr14_pct
            break

    secondary_active = [ex for ex in active_exchanges if ex != "binance"]
    if secondary_active:
        sources_label = "Binance + " + " + ".join(
            EXCHANGE_LABELS.get(ex, ex) for ex in secondary_active
        )
    else:
        sources_label = "Binance only"

    return RegimeBundle(
        symbol=str(symbol).strip().upper(),
        base_asset=base_asset(symbol),
        timeframe=params.timeframe,
        params=params,
        bars=visible,
        events=events,
        anomaly_count=len(events),
        warmup_rows=sum(1 for bar in visible if bar.is_warmup),
        spot_available=bool(aligned.spot_available)
        and any(bar.spot_delta is not None for bar in visible),
        active_exchanges=active_exchanges,
        sources_label=sources_label,
        current_atr14=current_atr14,
        current_atr14_pct=current_atr14_pct,
        warnings=list(aligned.warnings),
        updated_at=display_time.strftime("%H:%M:%S"),
        updated_at_ms=int(fetched_at_ms),
        step_ms=int(step_ms),
        live_open_time_ms=live_open,
        trap_levels=_trap_levels(visible, params),
        multi_zones=multi_zones,
        outcome_stats=outcome_stats,
        oi_unavailable_before_index=oi_unavailable_before,
        setup_stats=setup_stats,
        archive_coverage=archive_coverage,
        analytics_cache_hit=bool(cache_hit),
        stats_filters=filters_key,
    )


def build_bundle(
    raw: RawRegimeData,
    params: RegimeParams,
    symbol: str,
    now_ms: int | None = None,
    stats_filters: tuple[bool, bool, bool] = (False, False, False),
) -> RegimeBundle:
    """Полный конвейер: выравнивание сырых данных + расчёт матрицы."""
    aligned = align_raw(raw, params, now_ms=now_ms)
    return analyze_frame(
        aligned,
        params,
        symbol,
        fetched_at_ms=raw.fetched_at_ms,
        step_ms=raw.step_ms,
        stats_filters=stats_filters,
    )

