"""Публичный интерфейс сервиса рыночных данных."""

from app.services.market_data.api_models import (
    ExchangeInfoLite,
    LiveOIValue,
    MarketDataCancelled,
    MarketDataError,
    OIHistoryResult,
    PremiumIndex,
    SpotKlinesResult,
)
from app.services.market_data.api_service import (
    MarketDataService,
    get_market_data_service,
    shutdown_market_data_service,
)
from app.services.market_data.atr import calc_robust_atr
from app.services.market_data.binance import get_binance_spot_tick_size
from app.services.market_data.bybit import get_bybit_futures_tick_size
from app.services.market_data.models import MarketScaleInfo
from app.services.market_data.scale import compute_scale_info, round_scale

__all__ = [
    "ExchangeInfoLite",
    "LiveOIValue",
    "MarketDataCancelled",
    "MarketDataError",
    "MarketDataService",
    "MarketScaleInfo",
    "OIHistoryResult",
    "PremiumIndex",
    "SpotKlinesResult",
    "calc_robust_atr",
    "compute_scale_info",
    "get_binance_spot_tick_size",
    "get_bybit_futures_tick_size",
    "get_market_data_service",
    "round_scale",
    "shutdown_market_data_service",
]
