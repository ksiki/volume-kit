"""Модели инструмента CVD & OI Flow (без зависимостей от Qt)."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from app.services.market_data.api_models import PremiumIndex


class DashboardFetchError(RuntimeError):
    """Ошибка получения обязательных рыночных данных."""


class DashboardFetchCancelled(DashboardFetchError):
    """Загрузка прервана по запросу вызывающей стороны."""


@dataclass(frozen=True)
class DashboardParams:
    """Параметры загрузки и расчёта панелей."""

    timeframe: str = "1h"
    visible_bars: int = 200
    cvd_mode: str = "window"  # window | visible | utc | week
    use_bybit: bool = True
    use_okx: bool = True
    tz_offset_hours: int = 0
    history_bars: int = 5000


@dataclass
class DashboardBar:
    """Один бар с ценами, CVD в USDT, OI и служебными флагами."""

    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    taker_buy: float
    taker_buy_quote: float
    fut_delta_usd: float
    spot_delta_usd: float | None
    fut_cvd_usd: float | None
    spot_cvd_usd: float | None
    fut_cvd_break_before: bool
    spot_cvd_break_before: bool
    oi_total: float | None
    oi_by_exchange: dict[str, float | None] = field(default_factory=dict)
    is_live: bool = False
    live_progress: float = 1.0


@dataclass(frozen=True)
class FundingEvent:
    """Реальная выплата финансирования (ставка в процентах)."""

    funding_time_ms: int
    rate_pct: float


@dataclass
class DashboardRaw:
    """Сырые данные, пригодные для повторного расчёта без сети."""

    symbol: str
    timeframe: str
    step_ms: int
    fut_klines: pd.DataFrame
    spot_klines: pd.DataFrame | None
    spot_available: bool
    spot_symbol: str | None
    oi_by_exchange: dict[str, pd.Series] = field(default_factory=dict)
    oi_available: dict[str, bool] = field(default_factory=dict)
    oi_limited_before_ms: dict[str, int | None] = field(default_factory=dict)
    live_oi_by_exchange: dict[str, float | None] = field(default_factory=dict)
    funding_series: pd.Series | None = None
    premium: PremiumIndex | None = None
    enabled_exchanges: tuple[str, ...] = ("binance",)
    warnings: list[str] = field(default_factory=list)
    fetched_at_ms: int = 0
    oi_usd_by_exchange: dict[str, pd.Series] = field(default_factory=dict)
    live_oi_usd_by_exchange: dict[str, float | None] = field(default_factory=dict)
    premium_klines: pd.DataFrame | None = None
    anchor_open_ms: int | None = None
    cache_info: dict[str, object] = field(default_factory=dict)


@dataclass
class DashboardBundle:
    """Полный результат расчёта, готовый для отрисовки."""

    symbol: str
    base_asset: str
    timeframe: str
    params: DashboardParams
    bars: list[DashboardBar] = field(default_factory=list)
    bar_count: int = 0
    step_ms: int = 3_600_000
    spot_available: bool = False
    spot_symbol: str | None = None
    spot_cvd_available: bool = False
    oi_available: bool = False
    oi_available_from_ms: int | None = None
    oi_active_exchanges: list[str] = field(default_factory=list)
    oi_series_by_exchange: dict[str, pd.Series] = field(default_factory=dict)
    oi_total_series: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    funding_events: list[FundingEvent] = field(default_factory=list)
    funding_available: bool = False
    live_funding_rate_pct: float | None = None
    next_funding_time_ms: int | None = None
    mark_price: float | None = None
    index_price: float | None = None
    warnings: list[str] = field(default_factory=list)
    updated_at: str = ""
    updated_at_ms: int = 0
    live_open_time_ms: int | None = None
    sources_label: str = "Binance"
    # ---- Векторизованные колоночные представления (Stage 1) ----
    times_ms: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    open_arr: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    high_arr: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    low_arr: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    close_arr: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    volume_arr: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    quote_volume_arr: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    fut_delta_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    spot_delta_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    fut_cvd_usd: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    spot_cvd_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    fut_cvd_breaks: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    spot_cvd_breaks: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    oi_total: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    oi_delta: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.float64))
    oi_usd_total: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    oi_delta_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    oi_by_exchange: dict[str, np.ndarray] = field(default_factory=dict)
    oi_usd_by_exchange: dict[str, np.ndarray] = field(default_factory=dict)
    oi_usd_active_exchanges: list[str] = field(default_factory=list)
    oi_coverage_count: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.uint8)
    )
    oi_partial_before_ms: int | None = None
    oi_exchange_from_ms: dict[str, int] = field(default_factory=dict)
    funding_times_ms: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.int64)
    )
    funding_rates_pct: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    anchor_open_ms: int | None = None
    premium_basis_pct: np.ndarray | None = None
    basis_available: bool = False

    def __len__(self) -> int:
        if self.bar_count:
            return int(self.bar_count)
        if self.times_ms.size:
            return int(self.times_ms.size)
        return len(self.bars)

    @property
    def last_price(self) -> float | None:
        if self.close_arr.size:
            return float(self.close_arr[-1])
        return self.bars[-1].close if self.bars else None

    def funding_rate_asof(self, ts_ms: int) -> float | None:
        """Ставка funding, действующая на момент ``ts_ms`` (последнее событие <= ts)."""
        if self.funding_times_ms.size == 0:
            return None
        idx = int(np.searchsorted(self.funding_times_ms, int(ts_ms), side="right")) - 1
        if idx < 0 or idx >= self.funding_rates_pct.size:
            return None
        return float(self.funding_rates_pct[idx])
