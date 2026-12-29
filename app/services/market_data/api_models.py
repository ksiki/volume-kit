"""Модели ответов общего REST-слоя рыночных данных (без Qt)."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


class MarketDataError(RuntimeError):
    """Ошибка получения обязательных рыночных данных."""


class MarketDataCancelled(MarketDataError):
    """Загрузка прервана по запросу вызывающей стороны."""


@dataclass(frozen=True)
class PremiumIndex:
    """Текущий premium index Binance Futures.

    ``last_funding_rate_pct`` и ``basis_pct`` уже переведены в проценты
    (Binance отдаёт десятичную дробь: 0.0001 = 0.01%).
    """

    mark_price: float | None = None
    index_price: float | None = None
    basis_pct: float | None = None
    last_funding_rate_pct: float | None = None
    next_funding_time_ms: int | None = None


@dataclass(frozen=True)
class SpotKlinesResult:
    """Результат загрузки спотовых свечей с резолвингом фактического тикера."""

    frame: pd.DataFrame | None
    spot_symbol: str | None
    error: str | None = None


@dataclass(frozen=True)
class OIHistoryResult:
    """История OI одной биржи (coin-серия + опциональный USD-ноционал).

    ``exhausted`` — True, только когда биржа реально перестала отдавать более
    старые страницы (короткая страница/пустой курсор/достигнут desired_start
    или retention-лимит), а НЕ когда исчерпан лимит ``max_pages``.
    """

    series: pd.Series
    available: bool
    limited_before_ms: int | None = None
    error: str | None = None
    usd_series: pd.Series | None = None
    exhausted: bool = False


@dataclass(frozen=True)
class OIHistoryFetchResult:
    """Низкоуровневый результат клиента OI: серия + признак исчерпания истории."""

    series: pd.Series
    exhausted: bool = False
    usd_series: pd.Series | None = None


@dataclass(frozen=True)
class ExchangeInfoLite:
    """Лёгкий кэш спотовых пар Binance (только активные символы)."""

    symbols: frozenset[str]
    error: str | None = None


@dataclass(frozen=True)
class LiveOIValue:
    """Текущий OI с отметкой времени (для OKX время отдаёт биржа)."""

    timestamp_ms: int
    value: float
    usd_value: float | None = None
