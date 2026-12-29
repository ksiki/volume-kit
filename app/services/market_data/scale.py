"""Масштаб цены кластеров и правила его округления."""

import logging
import math
from decimal import ROUND_HALF_UP, Decimal

from app.core.config import AppSettings
from app.services.market_data.atr import (
    _get_atr_klines_count,
    _timeframe_to_minutes,
    calc_robust_atr,
)
from app.services.market_data.binance import _fetch_binance_spot_klines
from app.services.market_data.bybit import _fetch_bybit_futures_klines
from app.services.market_data.models import MarketScaleInfo

log = logging.getLogger(__name__)


def _round_half_up_div(value: float, step: int) -> int:
    """Делит value на step и округляет половины вверх (не банковское округление).

    Пример: 7250 / 500 = 14.5 -> 15 (а не 14, как даёт встроенный round()).
    """
    ratio = Decimal(str(float(value))) / Decimal(int(step))
    return int(ratio.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def round_scale(value: float, settings: AppSettings) -> int:
    """Плавно округляет масштаб цены до ближайшего шага из SCALE_ROUNDING_RULES.

    Округление классическое «половина вверх» (ROUND_HALF_UP): масштаб — это
    множитель тика, и асимметрия банковского округления на полу-точках
    (14.5 -> 14 против 13.5 -> 14) давала бы скачки шага цены на 3-4%.
    """
    if value <= 0 or not math.isfinite(value):
        return 1
    for limit, step in settings.scale_rounding_rules:
        if value <= limit:
            return max(1, _round_half_up_div(value, step) * step)
    return max(1, _round_half_up_div(value, 1))


def compute_scale_info(
    exchange: str,
    symbol: str,
    timeframe: str,
    tick_size: float,
    target_clusters: int,
    settings: AppSettings,
) -> MarketScaleInfo:
    """Считает Robust ATR и Масштаб Цены по формуле: robust_ATR / tickSize / target_clusters."""
    tf_min = _timeframe_to_minutes(timeframe)
    total_bars = _get_atr_klines_count(tf_min, settings)

    if exchange == "binance_spot":
        ts, highs, lows, closes = _fetch_binance_spot_klines(symbol, timeframe, total_bars)
    elif exchange == "bybit_futures":
        ts, highs, lows, closes = _fetch_bybit_futures_klines(symbol, tf_min, total_bars)
    else:
        raise ValueError(f"Неизвестная биржа: {exchange}")

    atr = calc_robust_atr(ts, highs, lows, closes, timeframe_min=tf_min, settings=settings)
    raw_scale = atr / tick_size / target_clusters
    price_scale = round_scale(raw_scale, settings)
    price_step = round(tick_size * price_scale, 8)

    log.info(
        f"RobustATR ({len(closes):4d} баров) | {exchange:13s} {timeframe:3s} | "
        f"ATR={atr:7.2f} | raw={raw_scale:7.2f} -> Масштаб={price_scale} (шаг={price_step})"
    )

    return MarketScaleInfo(
        exchange=exchange,
        timeframe=timeframe,
        tick_size=tick_size,
        atr=atr,
        target_clusters=target_clusters,
        raw_scale=raw_scale,
        price_scale=price_scale,
        price_step=price_step,
        reference_price=float(closes[-1]),
    )
