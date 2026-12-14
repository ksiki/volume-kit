"""Модели инструмента CVD & OI Flow (без зависимостей от Qt)."""

from __future__ import annotations

from dataclasses import dataclass, field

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
    cvd_mode: str = "window"  # window | utc
    use_bybit: bool = True
    use_okx: bool = True
    tz_offset_hours: int = 0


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


@dataclass
class DashboardBundle:
    """Полный результат расчёта, готовый для отрисовки."""

    symbol: str
    base_asset: str
    timeframe: str
    params: DashboardParams
    bars: list[DashboardBar] = field(default_factory=list)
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

    @property
    def last_price(self) -> float | None:
        return self.bars[-1].close if self.bars else None
