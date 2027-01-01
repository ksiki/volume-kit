"""Количественное ядро Altseason Detector (чистые NumPy/Pandas, без Qt)."""

from __future__ import annotations

import logging
import math
import time
import warnings as _warnings
from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.services.altseason.models import (
    HEAT_LABELS,
    REGIME_LABELS,
    AltseasonBundle,
    AltseasonFetchError,
    AltseasonParams,
    AltseasonRaw,
    AltseasonSeries,
    CoinRotationRow,
    DerivativesHeat,
    DerivSnapshot,
    Quadrant,
    Regime,
    UniverseCoin,
)

log = logging.getLogger(__name__)

DAY_MS = 86_400_000
LOOKBACK_DAYS = 95  # буфер под 90D rolling-метрики

BASE_WEIGHTS: dict[str, float] = {
    "breadth": 0.35,
    "rs": 0.25,
    "volume": 0.25,
    "macro_deriv": 0.15,
}

HEAT_SCORES: dict[DerivativesHeat, float] = {
    DerivativesHeat.HEALTHY_SPOT: 80.0,
    DerivativesHeat.ELEVATED_LEVERAGE: 55.0,
    DerivativesHeat.OVERHEATED_SQUEEZE_RISK: 25.0,
}

FUNDING_PERIODS_PER_DAY = 3.0   # стандарт Binance: 8ч
DAYS_PER_YEAR = 365.0
HIGH_FUNDING_APR_PCT = 30.0


# ==================== ЧИСТЫЕ ХЕЛПЕРЫ ====================


def _finite_or_none(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _array_last(series: pd.Series) -> float | None:
    if series is None or len(series) == 0:
        return None
    return _finite_or_none(series.iloc[-1])


def _min_valid(total: int) -> int:
    """Минимальное число валидных монет для расчёта breadth-метрики."""
    if total <= 0:
        return 1
    return max(2, math.ceil(0.3 * total))


def _linear_scale(value: float, low: float, high: float) -> float:
    """Линейная шкала [low, high] -> [0, 100] с клипом."""
    if high <= low:
        return 50.0
    return float(min(100.0, max(0.0, (value - low) / (high - low) * 100.0)))


def _scaled_relative(move: float) -> float:
    """Относительный ход (доля, 0.10 = 10%) -> 0..100 через tanh."""
    return float(min(100.0, max(0.0, 50.0 + 50.0 * math.tanh(move / 0.10))))


def _renormalize(
    sub_scores: np.ndarray,
    weights: np.ndarray,
) -> np.ndarray:
    """Композит по колонкам (дни) с ренормализацией весов на конечные компоненты."""
    finite = np.isfinite(sub_scores)
    w_eff = np.where(finite, weights[:, None], 0.0)
    denom = w_eff.sum(axis=0)
    values = np.where(finite, sub_scores, 0.0)
    weighted = (values * w_eff).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(denom > 0.0, weighted / denom, np.nan)


def _weights_for_latest(sub_scores: dict[str, float | None]) -> dict[str, float]:
    """Фактические веса последнего дня после ренормализации."""
    available = {
        key: float(BASE_WEIGHTS[key])
        for key, value in sub_scores.items()
        if value is not None and key in BASE_WEIGHTS
    }
    total = sum(available.values())
    if total <= 0.0:
        return {}
    return {key: round(weight / total, 6) for key, weight in available.items()}


BTC_DRAWDOWN_30D_GUARD = -0.05  # десятичная доля: -5% за 30 дней


def classify_regime_point(
    *,
    asi_90d: float | None,
    asi_30d: float | None,
    btc_ret_30d: float | None,
    alt_vol_share_zscore: float | None,
    majors_rs_30d: float | None,
    midcaps_rs_30d: float | None,
) -> Regime:
    """Режим ротации на один день по адаптивным порогам.

    ``btc_ret_30d`` — десятичная доля (``-0.15`` = -15% за 30 дней).
    При значимой просадке BTC (< -5% за 30D) широкий альтсезон и ранняя
    ротация запрещены: если при этом альты всё равно обгоняют BTC (breadth
    высокий, корзины растут), режим помечается как ``DEFENSIVE_ROTATION``.
    """
    def _f(value: float | None) -> float | None:
        if value is None:
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    a90 = _f(asi_90d)
    a30 = _f(asi_30d)
    btc30 = _f(btc_ret_30d)
    z = _f(alt_vol_share_zscore)
    majors = _f(majors_rs_30d)
    mids = _f(midcaps_rs_30d)

    if a30 is not None and btc30 is not None and a30 <= 30.0 and btc30 < 0.0:
        return Regime.RISK_OFF_DUMP
    btc_drawdown = btc30 is not None and btc30 < BTC_DRAWDOWN_30D_GUARD
    rotation_lead = (majors is not None and majors > 0.0) or (
        mids is not None and mids > 0.0
    )
    if btc_drawdown:
        # BTC падает: ALTSEASON/EARLY_ROTATION запрещены, только защитная ротация
        if a30 is not None and a30 >= 55.0 and rotation_lead:
            return Regime.DEFENSIVE_ROTATION
        return Regime.NEUTRAL_CHOP
    if a90 is not None and a30 is not None and a90 >= 75.0 and a30 >= 65.0:
        return Regime.ALTSEASON
    if a30 is not None and a30 >= 55.0 and rotation_lead:
        return Regime.EARLY_ROTATION
    if btc30 is not None and a30 is not None and btc30 > 0.0 and a30 <= 45.0 and (
        (z is not None and z <= 0.0) or a30 <= 35.0
    ):
        return Regime.BTC_SEASON
    return Regime.NEUTRAL_CHOP


def classify_derivatives_heat(
    *,
    funding_spread_apr: float | None,
    high_funding_pct: float | None,
    alt_oi_share: float | None,
) -> DerivativesHeat | None:
    """Оценка нагрева деривативов; None — данных нет."""
    spread = _finite_or_none(funding_spread_apr)
    high = _finite_or_none(high_funding_pct)
    oi_share = _finite_or_none(alt_oi_share)
    if spread is None and high is None and oi_share is None:
        return None
    if (
        (spread is not None and high is not None and spread > 25.0 and high >= 50.0)
        or (
            spread is not None
            and oi_share is not None
            and oi_share >= 0.55
            and spread > 15.0
        )
    ):
        return DerivativesHeat.OVERHEATED_SQUEEZE_RISK
    if (
        (spread is not None and spread > 10.0)
        or (high is not None and high >= 40.0)
        or (oi_share is not None and oi_share >= 0.45)
    ):
        return DerivativesHeat.ELEVATED_LEVERAGE
    return DerivativesHeat.HEALTHY_SPOT


def classify_quadrant(
    ret_7d_btc: float | None, ret_30d_btc: float | None
) -> Quadrant:
    """Квадрант относительной силы против BTC."""
    r7 = _finite_or_none(ret_7d_btc)
    r30 = _finite_or_none(ret_30d_btc)
    if r7 is None or r30 is None:
        return Quadrant.LAGGARD
    if r7 > 0.0 and r30 > 0.0:
        return Quadrant.LEADER
    if r7 > 0.0:
        return Quadrant.STRENGTHENING
    if r30 > 0.0:
        return Quadrant.WEAKENING
    return Quadrant.LAGGARD


# ==================== ВЫРАВНИВАНИЕ РЯДОВ ====================


@dataclass
class _Market:
    """Выровненный по дневной сетке рынок."""

    dates: pd.Index
    close: pd.DataFrame
    qv_spot: pd.DataFrame
    qv_fut: pd.DataFrame
    alt_bases: list[str]
    major_bases: list[str]
    mid_bases: list[str]
    coins_by_base: dict[str, UniverseCoin]


def _close_series(frame: pd.DataFrame | None) -> pd.Series | None:
    if frame is None or frame.empty or "close" not in frame.columns:
        return None
    series = pd.to_numeric(frame["close"], errors="coerce")
    series.index = pd.to_numeric(pd.Series(frame.index), errors="coerce").astype("int64")
    series = series[~series.index.duplicated(keep="last")].sort_index()
    series = series[np.isfinite(series.to_numpy(dtype=np.float64, na_value=np.nan))]
    return series if len(series) else None


def _qv_series(frame: pd.DataFrame | None) -> pd.Series | None:
    if frame is None or frame.empty or "quote_volume" not in frame.columns:
        return None
    series = pd.to_numeric(frame["quote_volume"], errors="coerce")
    series.index = pd.to_numeric(pd.Series(frame.index), errors="coerce").astype("int64")
    series = series[~series.index.duplicated(keep="last")].sort_index()
    series = series[np.isfinite(series.to_numpy(dtype=np.float64, na_value=np.nan))]
    return series if len(series) else None


def _build_matrix(
    mapping: dict[str, pd.Series],
    columns: list[str],
    dates: pd.Index,
) -> pd.DataFrame:
    data: dict[str, np.ndarray] = {}
    for col in columns:
        series = mapping.get(col)
        if series is None:
            data[col] = np.full(len(dates), np.nan, dtype=np.float64)
        else:
            data[col] = series.reindex(dates).to_numpy(dtype=np.float64, na_value=np.nan)
    return pd.DataFrame(data, index=dates)


def _align_market(raw: AltseasonRaw, params: AltseasonParams) -> _Market:
    """Строит общую дневную сетку (последние window_days + буфер) и матрицы."""
    now = int(raw.fetched_at_ms) or int(time.time() * 1000)
    coins = list(raw.universe)
    btc_coin = next(
        (c for c in coins if c.tier == "benchmark" or c.base_asset.upper() == "BTC"),
        None,
    )
    if btc_coin is None:
        raise AltseasonFetchError("В универсуме отсутствует BTCUSDT")
    alts = [c for c in coins if c is not btc_coin and c.tier != "benchmark"]

    price_map: dict[str, pd.Series] = {}
    qv_spot_map: dict[str, pd.Series] = {}
    qv_fut_map: dict[str, pd.Series] = {}
    coins_by_base: dict[str, UniverseCoin] = {}
    alt_bases: list[str] = []
    major_bases: list[str] = []
    mid_bases: list[str] = []

    ordered_coins = [btc_coin] + alts
    for coin in ordered_coins:
        base = coin.base_asset.upper()
        spot = _close_series(raw.spot_klines.get(coin.symbol))
        fut = _close_series(raw.fut_klines.get(coin.symbol))
        price = spot if spot is not None else fut
        if price is None:
            continue
        price_map[base] = price
        qv_spot = _qv_series(raw.spot_klines.get(coin.symbol))
        qv_fut = _qv_series(raw.fut_klines.get(coin.symbol))
        if qv_spot is not None:
            qv_spot_map[base] = qv_spot
        if qv_fut is not None:
            qv_fut_map[base] = qv_fut
        coins_by_base[base] = coin
        if base == "BTC" and coin is btc_coin:
            continue
        alt_bases.append(base)
        if coin.tier == "major":
            major_bases.append(base)
        elif coin.tier == "mid":
            mid_bases.append(base)

    if "BTC" not in price_map:
        raise AltseasonFetchError("Нет дневных свечей BTCUSDT для расчёта альтсезона")

    union = sorted(
        {int(t) for series in price_map.values() for t in series.index.to_numpy()}
    )
    closed = [t for t in union if t + DAY_MS <= now]
    needed = int(params.window_days) + LOOKBACK_DAYS
    if needed > 0:
        closed = closed[-needed:]
    dates = pd.Index(np.asarray(closed, dtype=np.int64), name="ts_ms")
    columns = ["BTC"] + alt_bases
    close_df = _build_matrix(price_map, columns, dates)
    qv_spot_df = _build_matrix(qv_spot_map, columns, dates)
    qv_fut_df = _build_matrix(qv_fut_map, columns, dates)
    return _Market(
        dates=dates,
        close=close_df,
        qv_spot=qv_spot_df,
        qv_fut=qv_fut_df,
        alt_bases=alt_bases,
        major_bases=major_bases,
        mid_bases=mid_bases,
        coins_by_base=coins_by_base,
    )


# ==================== ЯДРО МЕТРИК ====================


@dataclass
class _CoreMetrics:
    ratio: pd.DataFrame
    sma20: pd.DataFrame
    sma50: pd.DataFrame
    ret: dict[int, pd.DataFrame]
    rel: dict[int, pd.DataFrame]
    asi_90d: pd.Series
    asi_30d: pd.Series
    pct_above_sma20: pd.Series
    pct_above_sma50: pd.Series
    median_alt_btc_30d: pd.Series
    mean_alt_btc_30d: pd.Series
    btc_vol_share_spot_7d: pd.Series
    btc_vol_share_fut_7d: pd.Series
    btc_vol_share_spot_1d: pd.Series
    btc_vol_share_fut_1d: pd.Series
    alt_share_spot_7d: pd.Series
    alt_share_fut_7d: pd.Series
    alt_share_active: pd.Series
    btc_share_active: pd.Series
    alt_vol_share_zscore_60d: pd.Series
    spot_vs_fut_vol_ratio: pd.Series
    eth_btc_index: pd.Series
    majors_btc_index: pd.Series
    midcaps_btc_index: pd.Series
    eth_rs_30d: pd.Series
    majors_rs_30d: pd.Series
    midcaps_rs_30d: pd.Series
    btc_close: pd.Series
    btc_ret_30d: pd.Series
    valid_alt_count: pd.Series


def _nan_stat(frame: pd.DataFrame, fn: str, min_valid: int) -> pd.Series:
    """nanmedian/nanmean по строкам с порогом покрытия."""
    arr = frame.to_numpy(dtype=np.float64, na_value=np.nan)
    if arr.size == 0:
        return pd.Series(np.nan, index=frame.index, dtype=float)
    count = np.isfinite(arr).sum(axis=1)
    with _warnings.catch_warnings():
        _warnings.simplefilter("ignore", RuntimeWarning)
        if fn == "median":
            values = np.nanmedian(arr, axis=1)
        else:
            values = np.nanmean(arr, axis=1)
    values = np.where(count >= min_valid, values, np.nan)
    return pd.Series(values, index=frame.index, dtype=float)


def _breadth_share(frame: pd.DataFrame, min_valid: int) -> pd.Series:
    """Доля положительных значений в строке (%) с порогом покрытия."""
    valid = frame.notna().sum(axis=1)
    positive = (frame > 0).sum(axis=1)
    return 100.0 * positive / valid.where(valid >= min_valid)


def _pct_above(ratio: pd.DataFrame, sma: pd.DataFrame, min_valid: int) -> pd.Series:
    mask = ratio.notna() & sma.notna()
    count = mask.sum(axis=1)
    above = ((ratio > sma) & mask).sum(axis=1)
    return 100.0 * above / count.where(count >= min_valid)


def _basket_index(sub: pd.DataFrame) -> pd.Series:
    """Индекс корзины ALT/BTC на цепных медианных дневных доходностях (база 100).

    Медиана по монетам тира нейтрализует одиночные выбросы (например, +1000%
    у одной монеты) и не даёт ступенчатых скачков при появлении новых листингов
    (используются доходности, а не уровни). Дни без покрытия дают 0.0 (плоский
    шаг цепочки); до появления первых валидных данных индекс = NaN.
    """
    if sub.shape[1] == 0:
        return pd.Series(np.nan, index=sub.index, dtype=float)
    rets = sub.pct_change(fill_method=None)
    arr = rets.to_numpy(dtype=np.float64, na_value=np.nan)
    if arr.size == 0:
        return pd.Series(np.nan, index=sub.index, dtype=float)
    valid_count = np.isfinite(arr).sum(axis=1)
    coverage = max(1, math.ceil(0.3 * sub.shape[1]))
    with _warnings.catch_warnings():
        _warnings.simplefilter("ignore", RuntimeWarning)
        median_ret = np.nanmedian(arr, axis=1)
    ok = valid_count >= coverage
    daily = np.where(ok, median_ret, 0.0)
    # Патологический дневной медианный ход (> ±100% за день) обрезаем
    daily = np.clip(daily, -1.0, 1.0)
    index = (1.0 + daily).cumprod() * 100.0
    has_any = valid_count > 0
    return pd.Series(index, index=sub.index, dtype=float).where(has_any)


def _volume_share(btc_qv: pd.Series, alt_qv: pd.Series, window: int) -> pd.Series:
    b = btc_qv.rolling(window, min_periods=window).sum()
    a = alt_qv.rolling(window, min_periods=window).sum()
    total = b + a
    return 100.0 * b / total.where(total > 0.0)


def _compute_core(market: _Market, params: AltseasonParams) -> _CoreMetrics:
    close = market.close
    alts = market.alt_bases
    min_valid = _min_valid(len(alts))
    valid_alt_count = close[alts].notna().sum(axis=1) if alts else pd.Series(
        0, index=close.index
    )

    ret: dict[int, pd.DataFrame] = {}
    rel: dict[int, pd.DataFrame] = {}
    ratio_all = (
        close[alts].div(close["BTC"], axis=0)
        if alts
        else pd.DataFrame(index=close.index, dtype=float)
    )
    for window in (7, 30, 90):
        ret[window] = close / close.shift(window) - 1.0
        if alts:
            # Точная парная доходность ALT/BTC: ratio_t / ratio_{t-n} - 1
            # (эквивалентно (1+ret_alt)/(1+ret_btc) - 1, но без ошибок округления).
            base = ratio_all.shift(window)
            rel[window] = ratio_all / base.where(base > 0.0) - 1.0
        else:
            rel[window] = pd.DataFrame(index=close.index, dtype=float)

    asi_90d = _breadth_share(rel[90], min_valid)
    asi_30d = _breadth_share(rel[30], min_valid)

    ratio = close[alts].div(close["BTC"], axis=0) if alts else pd.DataFrame(
        index=close.index, dtype=float
    )
    sma20 = ratio.rolling(20, min_periods=20).mean()
    sma50 = ratio.rolling(50, min_periods=50).mean()
    pct_above_sma20 = _pct_above(ratio, sma20, min_valid)
    pct_above_sma50 = _pct_above(ratio, sma50, min_valid)
    # Проценты: десятичные доли относительного хода -> процентные пункты
    median_alt_btc_30d = 100.0 * _nan_stat(rel[30], "median", min_valid)
    mean_alt_btc_30d = 100.0 * _nan_stat(rel[30], "mean", min_valid)

    nan_series = pd.Series(np.nan, index=close.index, dtype=float)
    btc_spot = market.qv_spot["BTC"]
    alt_spot = (
        market.qv_spot[alts].sum(axis=1, min_count=1) if alts else nan_series
    )
    btc_fut = market.qv_fut["BTC"]
    alt_fut = market.qv_fut[alts].sum(axis=1, min_count=1) if alts else nan_series
    share_spot_7d = _volume_share(btc_spot, alt_spot, 7)
    share_fut_7d = _volume_share(btc_fut, alt_fut, 7)
    share_spot_1d = _volume_share(btc_spot, alt_spot, 1)
    share_fut_1d = _volume_share(btc_fut, alt_fut, 1)
    alt_share_spot_7d = 100.0 - share_spot_7d
    alt_share_fut_7d = 100.0 - share_fut_7d

    # Смешивание: equal-weight 50/50 (fallback на единственное конечное).
    alt_spot_arr = alt_share_spot_7d.to_numpy(dtype=np.float64, na_value=np.nan)
    alt_fut_arr = alt_share_fut_7d.to_numpy(dtype=np.float64, na_value=np.nan)
    spot_ok = np.isfinite(alt_spot_arr)
    fut_ok = np.isfinite(alt_fut_arr)
    blended = np.full(len(close), np.nan, dtype=np.float64)
    both = spot_ok & fut_ok
    blended[both] = (alt_spot_arr[both] + alt_fut_arr[both]) / 2.0
    blended[spot_ok & ~fut_ok] = alt_spot_arr[spot_ok & ~fut_ok]
    blended[~spot_ok & fut_ok] = alt_fut_arr[~spot_ok & fut_ok]
    alt_share_both = pd.Series(blended, index=close.index, dtype=float)

    basis = str(params.volume_basis or "both").strip().lower()
    if basis == "spot":
        alt_share_active = alt_share_spot_7d
    elif basis == "fut":
        alt_share_active = alt_share_fut_7d
    else:
        alt_share_active = alt_share_both
    btc_share_active = 100.0 - alt_share_active

    mean60 = alt_share_active.rolling(60, min_periods=20).mean()
    std60 = alt_share_active.rolling(60, min_periods=20).std(ddof=0)
    zscore = (alt_share_active - mean60) / std60.where(std60 > 1e-9)
    zscore = zscore.mask(std60.notna() & (std60 <= 1e-9), 0.0)
    zscore = zscore.where(std60.notna())
    spot_vs_fut = alt_share_spot_7d / alt_share_fut_7d.where(alt_share_fut_7d > 1e-9)

    eth_btc_index = (
        _basket_index(ratio[["ETH"]])
        if "ETH" in ratio.columns
        else nan_series
    )
    majors_btc_index = _basket_index(ratio[market.major_bases])
    midcaps_btc_index = _basket_index(ratio[market.mid_bases])

    def _change30(index: pd.Series) -> pd.Series:
        return index / index.shift(30) - 1.0

    return _CoreMetrics(
        ratio=ratio,
        sma20=sma20,
        sma50=sma50,
        ret=ret,
        rel=rel,
        asi_90d=asi_90d,
        asi_30d=asi_30d,
        pct_above_sma20=pct_above_sma20,
        pct_above_sma50=pct_above_sma50,
        median_alt_btc_30d=median_alt_btc_30d,
        mean_alt_btc_30d=mean_alt_btc_30d,
        btc_vol_share_spot_7d=share_spot_7d,
        btc_vol_share_fut_7d=share_fut_7d,
        btc_vol_share_spot_1d=share_spot_1d,
        btc_vol_share_fut_1d=share_fut_1d,
        alt_share_spot_7d=alt_share_spot_7d,
        alt_share_fut_7d=alt_share_fut_7d,
        alt_share_active=alt_share_active,
        btc_share_active=btc_share_active,
        alt_vol_share_zscore_60d=zscore,
        spot_vs_fut_vol_ratio=spot_vs_fut,
        eth_btc_index=eth_btc_index,
        majors_btc_index=majors_btc_index,
        midcaps_btc_index=midcaps_btc_index,
        eth_rs_30d=_change30(eth_btc_index),
        majors_rs_30d=_change30(majors_btc_index),
        midcaps_rs_30d=_change30(midcaps_btc_index),
        btc_close=close["BTC"],
        btc_ret_30d=ret[30]["BTC"],
        valid_alt_count=valid_alt_count,
    )


# ==================== ДЕРИВАТИВЫ / МАКРО ====================


@dataclass
class _DerivMetrics:
    btc_funding_apr: float | None = None
    alt_funding_apr_median: float | None = None
    alt_funding_high_pct: float | None = None
    btc_oi_usd: float | None = None
    alt_oi_usd: float | None = None
    alt_oi_share: float | None = None
    funding_spread_apr: float | None = None
    heat: DerivativesHeat | None = None


def _funding_apr(rate_pct: float) -> float:
    """Ставка за период (обычно 8ч) в % -> годовая APR в %."""
    return float(rate_pct) * FUNDING_PERIODS_PER_DAY * DAYS_PER_YEAR


def _sym_lookup(mapping: dict[str, float], coin: UniverseCoin) -> float | None:
    for key in (
        coin.symbol,
        f"{coin.base_asset.upper()}USDT",
        coin.base_asset.upper(),
    ):
        if key in mapping:
            return _finite_or_none(mapping[key])
    return None


def deriv_metrics(
    deriv: DerivSnapshot | None, btc_coin: UniverseCoin, alt_coins: list[UniverseCoin]
) -> _DerivMetrics:
    """Агрегаты деривативов: фандинг-спред Alt-vs-BTC, high funding %, Alt OI Share."""
    if deriv is None or deriv.is_empty:
        return _DerivMetrics()
    btc_rate = _sym_lookup(deriv.funding_rate_pct, btc_coin)
    btc_apr = _funding_apr(btc_rate) if btc_rate is not None else None
    alt_aprs: list[float] = []
    for coin in alt_coins:
        rate = _sym_lookup(deriv.funding_rate_pct, coin)
        if rate is not None:
            alt_aprs.append(_funding_apr(rate))
    alt_median = float(np.median(alt_aprs)) if alt_aprs else None
    alt_high = (
        100.0
        * sum(1 for value in alt_aprs if value > HIGH_FUNDING_APR_PCT)
        / len(alt_aprs)
        if alt_aprs
        else None
    )
    btc_oi = _sym_lookup(deriv.open_interest_usd, btc_coin)
    alt_oi_values = [
        value
        for coin in alt_coins
        if (value := _sym_lookup(deriv.open_interest_usd, coin)) is not None
        and value > 0
    ]
    alt_oi = float(sum(alt_oi_values)) if alt_oi_values else None
    oi_share = (
        alt_oi / (alt_oi + btc_oi)
        if alt_oi is not None and btc_oi is not None and btc_oi > 0
        else None
    )
    spread = (
        alt_median - btc_apr
        if alt_median is not None and btc_apr is not None
        else None
    )
    heat = classify_derivatives_heat(
        funding_spread_apr=spread,
        high_funding_pct=alt_high,
        alt_oi_share=oi_share,
    )
    return _DerivMetrics(
        btc_funding_apr=btc_apr,
        alt_funding_apr_median=alt_median,
        alt_funding_high_pct=alt_high,
        btc_oi_usd=btc_oi,
        alt_oi_usd=alt_oi,
        alt_oi_share=oi_share,
        funding_spread_apr=spread,
        heat=heat,
    )


def deriv_metrics_for_universe(
    universe: list[UniverseCoin], deriv: DerivSnapshot | None
) -> _DerivMetrics:
    """Агрегаты деривативов по универсуму (для дневного снимка в store)."""
    btc_coin = next(
        (
            coin
            for coin in universe
            if coin.tier == "benchmark" or coin.base_asset.upper() == "BTC"
        ),
        None,
    )
    if btc_coin is None:
        return _DerivMetrics()
    alt_coins = [
        coin
        for coin in universe
        if coin is not btc_coin and coin.tier != "benchmark"
    ]
    return deriv_metrics(deriv, btc_coin, alt_coins)


def _history_column(
    history: pd.DataFrame | None, column: str, dates: pd.Index
) -> pd.Series:
    if history is None or history.empty or column not in history.columns:
        return pd.Series(np.nan, index=dates, dtype=float)
    series = pd.to_numeric(history[column], errors="coerce")
    return series.reindex(dates).astype(float)


def _deriv_part_series(
    raw: AltseasonRaw,
    dates: pd.Index,
    live: _DerivMetrics,
) -> np.ndarray:
    """0..100 по дням из накопленных снимков деривативов (+ живой срез в последний день)."""
    history = raw.deriv_history
    spread_series = _history_column(history, "alt_funding_apr_median", dates) - (
        _history_column(history, "btc_funding_apr", dates)
    )
    high_series = _history_column(history, "alt_funding_high_pct", dates)
    oi_series = _history_column(history, "alt_oi_share", dates)
    values = np.full(len(dates), np.nan, dtype=np.float64)
    for i in range(len(dates)):
        heat = classify_derivatives_heat(
            funding_spread_apr=_finite_or_none(spread_series.iloc[i]),
            high_funding_pct=_finite_or_none(high_series.iloc[i]),
            alt_oi_share=_finite_or_none(oi_series.iloc[i]),
        )
        if heat is not None:
            values[i] = HEAT_SCORES[heat]
    if len(values) and live.heat is not None:
        values[-1] = HEAT_SCORES[live.heat]
    return values


def _aligned_stablecoins(raw: AltseasonRaw, dates: pd.Index) -> pd.Series:
    """Дневной ряд капитализации стейблкоинов, выровненный на сетку (ffill)."""
    series: pd.Series | None = None
    if raw.macro is not None and raw.macro.stablecoin_mcap is not None:
        candidate = raw.macro.stablecoin_mcap
        if len(candidate) > 0:
            series = pd.to_numeric(candidate, errors="coerce").sort_index()
    if series is None or series.empty:
        return pd.Series(np.nan, index=dates, dtype=float)
    combined = series.reindex(series.index.union(dates)).sort_index().ffill()
    return combined.reindex(dates).astype(float)


def _pct_change_n(series: pd.Series, days: int) -> pd.Series:
    base = series.shift(days)
    return (series / base.where(base > 0.0) - 1.0) * 100.0


def _btc_d_ex_stables_latest(raw: AltseasonRaw, dates: pd.Index) -> float | None:
    """BTC.D без стейблов: btc_mcap / (total_mcap - stablecoin_mcap) * 100."""
    macro = raw.macro
    if macro is None:
        return None
    if macro.btc_dominance_ex_stables is not None:
        return _finite_or_none(macro.btc_dominance_ex_stables)
    total = _finite_or_none(macro.total_market_cap_usd)
    stables = _aligned_stablecoins(raw, dates)
    last_stable = _array_last(stables)
    if last_stable is None and macro.stablecoin_mcap is not None:
        last_stable = _array_last(macro.stablecoin_mcap.sort_index())
    btc_mcap = _finite_or_none(macro.btc_market_cap_usd)
    btc_d = _finite_or_none(macro.btc_dominance)
    if btc_mcap is None and total is not None and btc_d is not None:
        btc_mcap = total * btc_d / 100.0
    if total is None or btc_mcap is None or last_stable is None:
        return None
    denom = total - last_stable
    if denom <= 0.0:
        return None
    value = btc_mcap / denom * 100.0
    return value if math.isfinite(value) and 0.0 < value <= 100.0 else None


def _macro_part_series(
    raw: AltseasonRaw, dates: pd.Index, inflow30: pd.Series
) -> np.ndarray:
    """0..100 по дням: стабильный приток (30D) + падение BTC.D ex-stables (30D)."""
    ex_series = _history_column(raw.macro_history, "btc_d_ex_stables", dates)
    ex_change_30 = _pct_change_n(ex_series, 30)
    values = np.full(len(dates), np.nan, dtype=np.float64)
    inflow_arr = inflow30.to_numpy(dtype=np.float64, na_value=np.nan)
    ex_arr = ex_change_30.to_numpy(dtype=np.float64, na_value=np.nan)
    for i in range(len(dates)):
        parts: list[float] = []
        if math.isfinite(inflow_arr[i]):
            parts.append(_linear_scale(float(inflow_arr[i]), -2.0, 2.0))
        if math.isfinite(ex_arr[i]):
            parts.append(_linear_scale(-float(ex_arr[i]), -2.0, 2.0))
        if parts:
            values[i] = float(sum(parts) / len(parts))
    return values


def _scaled_relative_arr(moves: pd.Series) -> np.ndarray:
    arr = moves.to_numpy(dtype=np.float64, na_value=np.nan)
    out = np.full(len(arr), np.nan, dtype=np.float64)
    finite = np.isfinite(arr)
    out[finite] = np.clip(50.0 + 50.0 * np.tanh(arr[finite] / 0.10), 0.0, 100.0)
    return out


def _weighted_available(
    components: list[tuple[np.ndarray, float]]
) -> np.ndarray:
    if not components:
        return np.empty(0, dtype=np.float64)
    values = np.vstack([np.asarray(values, dtype=np.float64) for values, _ in components])
    weights = np.array([weight for _, weight in components], dtype=np.float64)
    return _renormalize(values, weights)


def _combine_avg(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    fa = np.isfinite(a)
    fb = np.isfinite(b)
    out = np.full(len(a), np.nan, dtype=np.float64)
    both = fa & fb
    out[both] = (a[both] + b[both]) / 2.0
    out[fa & ~fb] = a[fa & ~fb]
    out[~fa & fb] = b[~fa & fb]
    return out


# ==================== ТАБЛИЦА РОТАЦИИ ====================


def _active_volume_matrix(market: _Market, basis: str) -> pd.DataFrame:
    if basis == "spot":
        return market.qv_spot
    if basis == "fut":
        return market.qv_fut
    return market.qv_spot.add(market.qv_fut, fill_value=0.0)


def _last(series: pd.Series | None) -> float | None:
    if series is None or len(series) == 0:
        return None
    return _finite_or_none(series.iloc[-1])


def _build_rows(
    market: _Market, core: _CoreMetrics, raw: AltseasonRaw, params: AltseasonParams
) -> list[CoinRotationRow]:
    basis = str(params.volume_basis or "both").strip().lower()
    volume = _active_volume_matrix(market, basis)
    deriv = raw.deriv
    rows: list[CoinRotationRow] = []
    def _pct(value: float | None) -> float | None:
        """Десятичная доходность -> процентные пункты (0.25 -> 25.0)."""
        return None if value is None else value * 100.0

    for base in market.alt_bases:
        coin = market.coins_by_base[base]
        ret_7d_usd = _pct(_last(core.ret[7][base]))
        ret_30d_usd = _pct(_last(core.ret[30][base]))
        ret_90d_usd = _pct(_last(core.ret[90][base]))
        ret_7d_btc = _pct(_last(core.rel[7][base]))
        ret_30d_btc = _pct(_last(core.rel[30][base]))
        ret_90d_btc = _pct(_last(core.rel[90][base]))

        ratio_last = _last(core.ratio[base])
        sma20_last = _last(core.sma20[base])
        sma50_last = _last(core.sma50[base])
        above20 = (
            bool(ratio_last > sma20_last)
            if ratio_last is not None and sma20_last is not None
            else None
        )
        above50 = (
            bool(ratio_last > sma50_last)
            if ratio_last is not None and sma50_last is not None
            else None
        )

        vol_series = volume[base] if base in volume.columns else None
        volume_7d: float | None = None
        volume_accel: float | None = None
        if vol_series is not None and len(vol_series) > 0:
            last7 = vol_series.iloc[-7:]
            last30 = vol_series.iloc[-30:]
            sum7 = last7.sum(min_count=1)
            volume_7d = _finite_or_none(sum7)
            avg7 = _finite_or_none(last7.mean())
            avg30 = _finite_or_none(last30.mean())
            if avg7 is not None and avg30 is not None and avg30 > 0.0:
                volume_accel = avg7 / avg30

        funding_apr: float | None = None
        oi_usd: float | None = None
        if deriv is not None and not deriv.is_empty:
            rate = _sym_lookup(deriv.funding_rate_pct, coin)
            if rate is not None:
                funding_apr = _funding_apr(rate)
            oi_usd = _sym_lookup(deriv.open_interest_usd, coin)

        rows.append(
            CoinRotationRow(
                symbol=coin.symbol,
                base_asset=base,
                tier=coin.tier,
                rank=coin.rank,
                ret_7d_usd=ret_7d_usd,
                ret_30d_usd=ret_30d_usd,
                ret_90d_usd=ret_90d_usd,
                ret_7d_btc=ret_7d_btc,
                ret_30d_btc=ret_30d_btc,
                ret_90d_btc=ret_90d_btc,
                above_sma20=above20,
                above_sma50=above50,
                volume_7d_usd=volume_7d,
                volume_accel=volume_accel,
                funding_apr_pct=funding_apr,
                oi_usd=oi_usd,
                quadrant=classify_quadrant(ret_7d_btc, ret_30d_btc),
            )
        )
    rows.sort(
        key=lambda row: (
            row.ret_30d_btc is None,
            -(row.ret_30d_btc if row.ret_30d_btc is not None else 0.0),
            row.symbol,
        )
    )
    return rows


# ==================== СБОРКА BUNDLE ====================


def _empty_series() -> AltseasonSeries:
    def arr() -> np.ndarray:
        return np.empty(0, dtype=np.float64)

    return AltseasonSeries(
        dates_ms=np.empty(0, dtype=np.int64),
        composite=arr(),
        asi_90d=arr(),
        asi_30d=arr(),
        pct_above_sma20=arr(),
        pct_above_sma50=arr(),
        median_alt_btc_30d=arr(),
        mean_alt_btc_30d=arr(),
        btc_vol_share_spot_7d=arr(),
        btc_vol_share_fut_7d=arr(),
        btc_vol_share_spot_1d=arr(),
        btc_vol_share_fut_1d=arr(),
        alt_vol_share_zscore_60d=arr(),
        spot_vs_fut_vol_ratio=arr(),
        eth_btc_index=arr(),
        majors_btc_index=arr(),
        midcaps_btc_index=arr(),
        btc_close=arr(),
        regime_series=[],
        sub_breadth=arr(),
        sub_rs=arr(),
        sub_volume=arr(),
        sub_macro_deriv=arr(),
        valid_coin_count=arr(),
    )


def _arr(series: pd.Series, start: int) -> np.ndarray:
    return series.iloc[start:].to_numpy(dtype=np.float64, na_value=np.nan)


def _rebase_to_100(values: np.ndarray) -> np.ndarray:
    """Ребазирует индекс к 100.0 на первом валидном дне отображаемого окна."""
    out = np.array(values, dtype=np.float64, copy=True)
    finite = np.isfinite(out)
    if not finite.any():
        return out
    base = float(out[finite][0])
    if base <= 0.0:
        return out
    out[finite] = out[finite] / base * 100.0
    return out


def _sources_label(raw: AltseasonRaw) -> str:
    parts = ["Binance"]
    macro = raw.macro
    if macro is not None:
        if macro.sources.get("coingecko") and macro.btc_dominance is not None:
            parts.append("CoinGecko")
        if macro.sources.get("defillama") and macro.stablecoin_mcap is not None:
            parts.append("DeFiLlama")
    return " + ".join(parts)


def build_altseason_bundle(
    raw: AltseasonRaw, params: AltseasonParams
) -> AltseasonBundle:
    """Полный расчёт: выравнивание, метрики, режим, композит, таблица ротации."""
    market = _align_market(raw, params)
    core = _compute_core(market, params)
    dates = market.dates
    now = int(raw.fetched_at_ms) or int(time.time() * 1000)
    warnings = list(raw.warnings)

    btc_coin = market.coins_by_base["BTC"]
    alt_coins = [market.coins_by_base[base] for base in market.alt_bases]
    deriv_live = deriv_metrics(raw.deriv, btc_coin, alt_coins)

    if len(dates) == 0:
        warnings.append("Нет закрытых дневных свечей для расчёта альтсезона")
        return AltseasonBundle(
            params=params,
            universe=list(raw.universe),
            series=_empty_series(),
            rows=[],
            warnings=warnings,
            updated_at=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now / 1000)),
            updated_at_ms=now,
            sources_label=_sources_label(raw),
            cache_info=dict(raw.cache_info),
        )

    stables = _aligned_stablecoins(raw, dates)
    inflow30 = _pct_change_n(stables, 30)
    inflow7 = _pct_change_n(stables, 7)

    above_avg = _combine_avg(
        core.pct_above_sma20.to_numpy(dtype=np.float64, na_value=np.nan),
        core.pct_above_sma50.to_numpy(dtype=np.float64, na_value=np.nan),
    )
    sub_breadth_full = _weighted_available(
        [
            (core.asi_90d.to_numpy(dtype=np.float64, na_value=np.nan), 0.45),
            (core.asi_30d.to_numpy(dtype=np.float64, na_value=np.nan), 0.35),
            (above_avg, 0.20),
        ]
    )
    sub_rs_full = _weighted_available(
        [
            (_scaled_relative_arr(core.midcaps_rs_30d), 0.50),
            (_scaled_relative_arr(core.majors_rs_30d), 0.30),
            (_scaled_relative_arr(core.eth_rs_30d), 0.20),
        ]
    )

    z_arr = core.alt_vol_share_zscore_60d.to_numpy(dtype=np.float64, na_value=np.nan)
    z_part = np.full(len(dates), np.nan, dtype=np.float64)
    z_finite = np.isfinite(z_arr)
    z_part[z_finite] = np.clip(
        50.0 + 50.0 * np.tanh(z_arr[z_finite] / 1.5), 0.0, 100.0
    )
    spot_arr = core.alt_share_spot_7d.to_numpy(dtype=np.float64, na_value=np.nan)
    fut_arr = core.alt_share_fut_7d.to_numpy(dtype=np.float64, na_value=np.nan)
    svf_part = np.full(len(dates), np.nan, dtype=np.float64)
    svf_valid = np.isfinite(spot_arr) & np.isfinite(fut_arr)
    svf_part[svf_valid] = np.where(spot_arr[svf_valid] >= fut_arr[svf_valid], 100.0, 40.0)
    sub_volume_full = _weighted_available([(z_part, 0.75), (svf_part, 0.25)])

    deriv_part = _deriv_part_series(raw, dates, deriv_live)
    macro_part = _macro_part_series(raw, dates, inflow30)
    sub_macro_deriv_full = _weighted_available(
        [(macro_part, 0.50), (deriv_part, 0.50)]
    )
    composite_full = _weighted_available(
        [
            (sub_breadth_full, BASE_WEIGHTS["breadth"]),
            (sub_rs_full, BASE_WEIGHTS["rs"]),
            (sub_volume_full, BASE_WEIGHTS["volume"]),
            (sub_macro_deriv_full, BASE_WEIGHTS["macro_deriv"]),
        ]
    )

    window = max(1, int(params.window_days))
    start = max(0, len(dates) - window)
    sliced_dates = dates[start:]
    n = len(sliced_dates)

    asi90_s = _arr(core.asi_90d, start)
    asi30_s = _arr(core.asi_30d, start)
    pct20_s = _arr(core.pct_above_sma20, start)
    pct50_s = _arr(core.pct_above_sma50, start)
    median30_s = _arr(core.median_alt_btc_30d, start)
    mean30_s = _arr(core.mean_alt_btc_30d, start)
    share_spot_s = _arr(core.btc_vol_share_spot_7d, start)
    share_fut_s = _arr(core.btc_vol_share_fut_7d, start)
    share_spot_1d_s = _arr(core.btc_vol_share_spot_1d, start)
    share_fut_1d_s = _arr(core.btc_vol_share_fut_1d, start)
    zscore_s = _arr(core.alt_vol_share_zscore_60d, start)
    svf_s = _arr(core.spot_vs_fut_vol_ratio, start)
    eth_s = _rebase_to_100(_arr(core.eth_btc_index, start))
    majors_s = _rebase_to_100(_arr(core.majors_btc_index, start))
    midcaps_s = _rebase_to_100(_arr(core.midcaps_btc_index, start))
    btc_close_s = _arr(core.btc_close, start)
    btc_ret30_s = _arr(core.btc_ret_30d, start)
    majors_rs_s = _arr(core.majors_rs_30d, start)
    midcaps_rs_s = _arr(core.midcaps_rs_30d, start)
    valid_count_s = _arr(core.valid_alt_count, start)
    composite_s = composite_full[start:]
    sub_breadth_s = sub_breadth_full[start:]
    sub_rs_s = sub_rs_full[start:]
    sub_volume_s = sub_volume_full[start:]
    sub_macro_deriv_s = sub_macro_deriv_full[start:]

    regime_values: list[str] = []
    for i in range(n):
        regime = classify_regime_point(
            asi_90d=_finite_or_none(asi90_s[i]),
            asi_30d=_finite_or_none(asi30_s[i]),
            btc_ret_30d=_finite_or_none(btc_ret30_s[i]),
            alt_vol_share_zscore=_finite_or_none(zscore_s[i]),
            majors_rs_30d=_finite_or_none(majors_rs_s[i]),
            midcaps_rs_30d=_finite_or_none(midcaps_rs_s[i]),
        )
        regime_values.append(regime.value)

    series = AltseasonSeries(
        dates_ms=sliced_dates.to_numpy(dtype=np.int64),
        composite=composite_s,
        asi_90d=asi90_s,
        asi_30d=asi30_s,
        pct_above_sma20=pct20_s,
        pct_above_sma50=pct50_s,
        median_alt_btc_30d=median30_s,
        mean_alt_btc_30d=mean30_s,
        btc_vol_share_spot_7d=share_spot_s,
        btc_vol_share_fut_7d=share_fut_s,
        btc_vol_share_spot_1d=share_spot_1d_s,
        btc_vol_share_fut_1d=share_fut_1d_s,
        alt_vol_share_zscore_60d=zscore_s,
        spot_vs_fut_vol_ratio=svf_s,
        eth_btc_index=eth_s,
        majors_btc_index=majors_s,
        midcaps_btc_index=midcaps_s,
        btc_close=btc_close_s,
        regime_series=regime_values,
        sub_breadth=sub_breadth_s,
        sub_rs=sub_rs_s,
        sub_volume=sub_volume_s,
        sub_macro_deriv=sub_macro_deriv_s,
        valid_coin_count=valid_count_s,
    )

    def _last_of(values: np.ndarray) -> float | None:
        return _finite_or_none(values[-1]) if len(values) else None

    sub_scores: dict[str, float | None] = {
        "breadth": _last_of(sub_breadth_s),
        "rs": _last_of(sub_rs_s),
        "volume": _last_of(sub_volume_s),
        "macro_deriv": _last_of(sub_macro_deriv_s),
    }
    weights = _weights_for_latest(sub_scores)
    composite_score = _last_of(composite_s)
    regime = Regime(regime_values[-1]) if regime_values else Regime.NEUTRAL_CHOP

    alt_funding_apr = deriv_live.alt_funding_apr_median
    btc_funding_apr = deriv_live.btc_funding_apr
    alt_funding_high = deriv_live.alt_funding_high_pct
    alt_oi_share = deriv_live.alt_oi_share
    heat = deriv_live.heat
    if heat is None and raw.deriv_history is not None and not raw.deriv_history.empty:
        last_row = raw.deriv_history.sort_index().iloc[-1]
        alt_funding_apr = _finite_or_none(last_row.get("alt_funding_apr_median"))
        btc_funding_apr = _finite_or_none(last_row.get("btc_funding_apr"))
        alt_funding_high = _finite_or_none(last_row.get("alt_funding_high_pct"))
        alt_oi_share = _finite_or_none(last_row.get("alt_oi_share"))
        spread_from_hist = (
            alt_funding_apr - btc_funding_apr
            if alt_funding_apr is not None and btc_funding_apr is not None
            else None
        )
        heat = classify_derivatives_heat(
            funding_spread_apr=spread_from_hist,
            high_funding_pct=alt_funding_high,
            alt_oi_share=alt_oi_share,
        )
    funding_spread = (
        alt_funding_apr - btc_funding_apr
        if alt_funding_apr is not None and btc_funding_apr is not None
        else None
    )

    btc_d: float | None = None
    if raw.macro is not None:
        btc_d = _finite_or_none(raw.macro.btc_dominance)
    if (
        btc_d is None
        and raw.macro_history is not None
        and not raw.macro_history.empty
        and "btc_d" in raw.macro_history.columns
    ):
        btc_d = _finite_or_none(
            raw.macro_history.sort_index().iloc[-1].get("btc_d")
        )
    btc_d_ex_stables = _btc_d_ex_stables_latest(raw, dates)
    stable_inflow_30 = _array_last(inflow30)
    stable_inflow_7 = _array_last(inflow7)
    stable_available = bool(stables.notna().any())
    macro_available = {
        "coingecko": btc_d is not None,
        "defillama": stable_available,
    }

    rows = _build_rows(market, core, raw, params)
    return AltseasonBundle(
        params=params,
        universe=list(raw.universe),
        series=series,
        rows=rows,
        composite_score=composite_score,
        sub_scores=sub_scores,
        weights=weights,
        regime=regime,
        regime_label=REGIME_LABELS.get(regime, regime.value),
        derivatives_heat=heat,
        heat_label=HEAT_LABELS.get(heat, "нет данных") if heat is not None else "нет данных",
        asi_90d=_last_of(asi90_s),
        asi_30d=_last_of(asi30_s),
        pct_above_sma20=_last_of(pct20_s),
        pct_above_sma50=_last_of(pct50_s),
        btc_vol_share_spot_7d=_last_of(share_spot_s),
        btc_vol_share_fut_7d=_last_of(share_fut_s),
        btc_vol_share_7d=_last_of(
            (100.0 - core.alt_share_active).to_numpy(dtype=np.float64, na_value=np.nan)[start:]
        ),
        alt_vol_share_zscore_60d=_last_of(zscore_s),
        spot_vs_fut_vol_ratio=_last_of(svf_s),
        btc_dominance=btc_d,
        btc_dominance_ex_stables=btc_d_ex_stables,
        stablecoin_inflow_7d_pct=stable_inflow_7,
        stablecoin_inflow_30d_pct=stable_inflow_30,
        alt_funding_apr_median=alt_funding_apr,
        btc_funding_apr=btc_funding_apr,
        alt_funding_spread_apr=funding_spread,
        alt_funding_high_pct=alt_funding_high,
        alt_oi_share=alt_oi_share,
        macro_available=macro_available,
        warnings=warnings,
        updated_at=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now / 1000)),
        updated_at_ms=now,
        sources_label=_sources_label(raw),
        cache_info=dict(raw.cache_info),
    )
