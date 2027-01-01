"""Модели инструмента Altseason Detector (без зависимостей от Qt)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

import numpy as np
import pandas as pd


class AltseasonFetchError(RuntimeError):
    """Ошибка получения обязательных рыночных данных альтсезона."""


class AltseasonFetchCancelled(AltseasonFetchError):
    """Загрузка прервана по запросу вызывающей стороны."""


@dataclass(frozen=True)
class AltseasonParams:
    """Параметры загрузки и расчёта альтсезон-аналитики."""

    universe_size: int = 50          # 30 | 50 | 75 | 100
    window_days: int = 180           # 90 | 180 | 365
    volume_basis: str = "both"       # spot | fut | both
    include_macro: bool = True
    cache_enabled: bool = True
    force_refresh: bool = False      # ручное обновление: игнорировать TTL деривативов


class Regime(str, Enum):
    """Рыночный режим ротации."""

    ALTSEASON = "altseason"
    EARLY_ROTATION = "early_rotation"
    DEFENSIVE_ROTATION = "defensive_rotation"
    BTC_SEASON = "btc_season"
    RISK_OFF_DUMP = "risk_off_dump"
    NEUTRAL_CHOP = "neutral_chop"


class DerivativesHeat(str, Enum):
    """Оценка нагрева деривативов (фандинг + OI)."""

    HEALTHY_SPOT = "healthy_spot"
    ELEVATED_LEVERAGE = "elevated_leverage"
    OVERHEATED_SQUEEZE_RISK = "overheated_squeeze_risk"


class Quadrant(str, Enum):
    """Квадрант относительной силы монеты против BTC."""

    LEADER = "leader"
    STRENGTHENING = "strengthening"
    WEAKENING = "weakening"
    LAGGARD = "laggard"


REGIME_LABELS: dict[Regime, str] = {
    Regime.ALTSEASON: "Широкий альтсезон",
    Regime.EARLY_ROTATION: "Ранняя ротация в альты",
    Regime.DEFENSIVE_ROTATION: "Защитная ротация (BTC падает)",
    Regime.BTC_SEASON: "Биткоин-сезон",
    Regime.RISK_OFF_DUMP: "Risk-off / дамп альтов",
    Regime.NEUTRAL_CHOP: "Нейтральный рынок",
}

HEAT_LABELS: dict[DerivativesHeat, str] = {
    DerivativesHeat.HEALTHY_SPOT: "Здоровый спот-спрос",
    DerivativesHeat.ELEVATED_LEVERAGE: "Повышенный леверидж",
    DerivativesHeat.OVERHEATED_SQUEEZE_RISK: "Перегрев / риск сквиза",
}

QUADRANT_LABELS: dict[Quadrant, str] = {
    Quadrant.LEADER: "Лидер",
    Quadrant.STRENGTHENING: "Набирает силу",
    Quadrant.WEAKENING: "Слабеет",
    Quadrant.LAGGARD: "Аутсайдер",
}


@dataclass(frozen=True)
class UniverseCoin:
    """Одна монета чистого альт-универсума."""

    symbol: str
    base_asset: str
    rank: int
    tier: str                       # "benchmark" | "major" | "mid"
    market_cap_usd: float | None
    quote_volume_24h_usd: float
    has_spot: bool
    has_futures: bool
    rank_source: str                # "coingecko" | "binance_volume" | "cache"


@dataclass
class MacroSnapshot:
    """Макро-слой ликвидности (опциональный, graceful degradation)."""

    btc_dominance: float | None = None
    eth_dominance: float | None = None
    btc_dominance_ex_stables: float | None = None
    btc_market_cap_usd: float | None = None
    total_market_cap_usd: float | None = None
    stablecoin_mcap: pd.Series | None = None   # index=day_ms(int64), total USD
    global_updated_at_ms: int | None = None
    stablecoins_updated_at_ms: int | None = None
    sources: dict[str, bool] = field(default_factory=dict)


@dataclass
class DerivSnapshot:
    """Живой срез деривативов Binance Futures."""

    funding_rate_pct: dict[str, float] = field(default_factory=dict)
    mark_price: dict[str, float] = field(default_factory=dict)
    open_interest: dict[str, float] = field(default_factory=dict)
    open_interest_usd: dict[str, float] = field(default_factory=dict)
    fetched_at_ms: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.funding_rate_pct and not self.open_interest


@dataclass
class AltseasonRaw:
    """Сырые данные, пригодные для повторного расчёта без сети."""

    params: AltseasonParams
    universe: list[UniverseCoin] = field(default_factory=list)
    spot_klines: dict[str, pd.DataFrame] = field(default_factory=dict)
    fut_klines: dict[str, pd.DataFrame] = field(default_factory=dict)
    deriv: DerivSnapshot | None = None
    macro: MacroSnapshot | None = None
    deriv_history: pd.DataFrame | None = None   # index day_ms, дневные снимки деривативов
    macro_history: pd.DataFrame | None = None   # index day_ms, дневные снимки BTC.D
    warnings: list[str] = field(default_factory=list)
    fetched_at_ms: int = 0
    cache_info: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CoinRotationRow:
    """Строка таблицы ротации монет."""

    symbol: str
    base_asset: str
    tier: str
    rank: int
    ret_7d_usd: float | None
    ret_30d_usd: float | None
    ret_90d_usd: float | None
    ret_7d_btc: float | None
    ret_30d_btc: float | None
    ret_90d_btc: float | None
    above_sma20: bool | None
    above_sma50: bool | None
    volume_7d_usd: float | None
    volume_accel: float | None
    funding_apr_pct: float | None
    oi_usd: float | None
    quadrant: Quadrant


@dataclass
class AltseasonSeries:
    """Исторические дневные ряды (все массивы длины len(dates_ms))."""

    dates_ms: np.ndarray
    composite: np.ndarray
    asi_90d: np.ndarray
    asi_30d: np.ndarray
    pct_above_sma20: np.ndarray
    pct_above_sma50: np.ndarray
    median_alt_btc_30d: np.ndarray
    mean_alt_btc_30d: np.ndarray
    btc_vol_share_spot_7d: np.ndarray
    btc_vol_share_fut_7d: np.ndarray
    btc_vol_share_spot_1d: np.ndarray
    btc_vol_share_fut_1d: np.ndarray
    alt_vol_share_zscore_60d: np.ndarray
    spot_vs_fut_vol_ratio: np.ndarray
    eth_btc_index: np.ndarray
    majors_btc_index: np.ndarray
    midcaps_btc_index: np.ndarray
    btc_close: np.ndarray
    regime_series: list[str]
    sub_breadth: np.ndarray
    sub_rs: np.ndarray
    sub_volume: np.ndarray
    sub_macro_deriv: np.ndarray
    valid_coin_count: np.ndarray


@dataclass
class AltseasonBundle:
    """Полный результат расчёта, готовый для отрисовки."""

    params: AltseasonParams
    universe: list[UniverseCoin]
    series: AltseasonSeries
    rows: list[CoinRotationRow]
    # ---- KPI последнего дня ----
    composite_score: float | None = None
    sub_scores: dict[str, float | None] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    regime: Regime = Regime.NEUTRAL_CHOP
    regime_label: str = REGIME_LABELS[Regime.NEUTRAL_CHOP]
    derivatives_heat: DerivativesHeat | None = None
    heat_label: str = "нет данных"
    asi_90d: float | None = None
    asi_30d: float | None = None
    pct_above_sma20: float | None = None
    pct_above_sma50: float | None = None
    btc_vol_share_spot_7d: float | None = None
    btc_vol_share_fut_7d: float | None = None
    btc_vol_share_7d: float | None = None
    alt_vol_share_zscore_60d: float | None = None
    spot_vs_fut_vol_ratio: float | None = None
    btc_dominance: float | None = None
    btc_dominance_ex_stables: float | None = None
    stablecoin_inflow_7d_pct: float | None = None
    stablecoin_inflow_30d_pct: float | None = None
    alt_funding_apr_median: float | None = None
    btc_funding_apr: float | None = None
    alt_funding_spread_apr: float | None = None
    alt_funding_high_pct: float | None = None
    alt_oi_share: float | None = None
    macro_available: dict[str, bool] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    updated_at: str = ""
    updated_at_ms: int = 0
    sources_label: str = "Binance"
    cache_info: dict[str, object] = field(default_factory=dict)

    @property
    def alt_count(self) -> int:
        return sum(1 for coin in self.universe if coin.tier != "benchmark")
