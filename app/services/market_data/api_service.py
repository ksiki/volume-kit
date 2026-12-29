"""Публичный сервис рыночных данных с общим TTL-кэшем и дедупликацией."""

from __future__ import annotations

import threading
import time

import pandas as pd

from app.services.market_data.api_cache import CancelCheck, TTLCache
from app.services.market_data.api_client import MarketDataClient
from app.services.market_data.api_models import (
    ExchangeInfoLite,
    LiveOIValue,
    OIHistoryResult,
    PremiumIndex,
    SpotKlinesResult,
)
from app.services.market_data.api_utils import (
    BINANCE_OI_MAX_AGE_MS,
    EXCHANGE_ORDER,
    now_ms,
    spot_symbol_candidates,
    to_okx_swap_inst_id,
)

KLINES_LATEST_TTL = 2.0
KLINES_WINDOW_TTL = 30.0
BASIS_TTL = 20.0
FUNDING_TTL = 60.0
PREMIUM_TTL = 5.0
EXCHANGE_INFO_TTL = 24 * 60 * 60.0
OI_TTL = 20.0
OI_LATEST_TTL = 15.0
LIVE_OI_TTL = 3.0


def _bucket(seconds: float) -> int:
    return int(time.time() // max(0.1, seconds))


class MarketDataService:
    """Единая точка REST-загрузок для инструментов приложения."""

    def __init__(self, client: MarketDataClient | None = None) -> None:
        self._client = client or MarketDataClient()
        self._cache = TTLCache(max_entries=256)

    # -------------------- KLINES --------------------

    def get_klines_latest(
        self,
        market: str,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check: CancelCheck = None,
    ) -> pd.DataFrame:
        key = (
            "klines_latest",
            market,
            str(symbol).upper(),
            str(interval).lower(),
            int(limit),
            _bucket(KLINES_LATEST_TTL),
        )
        return self._cache.get_or_compute(
            key,
            KLINES_LATEST_TTL,
            lambda: self._client.get_klines_latest(
                market, symbol, interval, limit, cancel_check=cancel_check
            ),
            cancel_check=cancel_check,
        )

    def get_klines_window(
        self,
        market: str,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        *,
        limit_per_page: int = 1000,
        max_pages: int = 12,
        cancel_check: CancelCheck = None,
    ) -> pd.DataFrame:
        key = (
            "klines_window",
            market,
            str(symbol).upper(),
            str(interval).lower(),
            int(start_ms),
            int(end_ms),
            int(limit_per_page),
            int(max_pages),
        )
        return self._cache.get_or_compute(
            key,
            KLINES_WINDOW_TTL,
            lambda: self._client.get_klines_window(
                market,
                symbol,
                interval,
                start_ms,
                end_ms,
                limit_per_page=limit_per_page,
                max_pages=max_pages,
                cancel_check=cancel_check,
            ),
            cancel_check=cancel_check,
        )

    # -------------------- СПОТОВЫЕ ПАРЫ --------------------

    def get_spot_exchange_info(
        self, *, cancel_check: CancelCheck = None
    ) -> ExchangeInfoLite:
        key = ("spot_exchange_info",)
        info = self._cache.get_or_compute(
            key,
            EXCHANGE_INFO_TTL,
            lambda: self._client.get_spot_exchange_info(cancel_check=cancel_check),
            cancel_check=cancel_check,
        )
        if isinstance(info, ExchangeInfoLite) and info.error:
            # Негативный ответ не держим сутки: даём шанс восстановиться.
            self._cache.invalidate(key)
        return info

    def resolve_spot_symbol(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> str | None:
        """Резолвит спотовую пару через exchangeInfo, оставляя prefix fallback."""
        candidates = spot_symbol_candidates(symbol)
        info = self.get_spot_exchange_info(cancel_check=cancel_check)
        if info.symbols:
            for candidate in candidates:
                if candidate in info.symbols:
                    return candidate
            return None
        # Справочник недоступен — возвращаем первый кандидат старой эвристики.
        return candidates[0] if candidates else None

    def get_spot_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check: CancelCheck = None,
    ) -> SpotKlinesResult:
        candidates = spot_symbol_candidates(symbol)
        info = self.get_spot_exchange_info(cancel_check=cancel_check)
        if info.symbols:
            ordered = [c for c in candidates if c in info.symbols]
            if not ordered:
                return SpotKlinesResult(
                    frame=None,
                    spot_symbol=None,
                    error="спотовая пара не найдена в exchangeInfo",
                )
        else:
            ordered = candidates

        last_error: str | None = None
        for candidate in ordered:
            try:
                frame = self.get_klines_latest(
                    "spot", candidate, interval, limit, cancel_check=cancel_check
                )
            except Exception as exc:  # пробуем следующий вариант
                # Не проглатываем отмену: callback может бросить своё исключение.
                if cancel_check is not None and cancel_check():
                    from app.services.market_data.api_models import MarketDataCancelled

                    raise MarketDataCancelled(
                        "Загрузка рыночных данных отменена"
                    ) from exc
                last_error = str(exc)
                continue
            if frame is not None and not frame.empty:
                return SpotKlinesResult(
                    frame=frame, spot_symbol=candidate, error=None
                )
            last_error = "пустой ответ"
        return SpotKlinesResult(
            frame=None, spot_symbol=None, error=last_error or "пустой ответ"
        )

    def get_spot_klines_window(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        *,
        limit_per_page: int = 1000,
        max_pages: int = 12,
        cancel_check: CancelCheck = None,
    ) -> SpotKlinesResult:
        """Спотовые свечи за окно ``[start_ms, end_ms]`` с пагинацией."""
        candidates = spot_symbol_candidates(symbol)
        info = self.get_spot_exchange_info(cancel_check=cancel_check)
        if info.symbols:
            ordered = [c for c in candidates if c in info.symbols]
            if not ordered:
                return SpotKlinesResult(
                    frame=None,
                    spot_symbol=None,
                    error="спотовая пара не найдена в exchangeInfo",
                )
        else:
            ordered = candidates

        page_limit = max(1, min(int(limit_per_page), 1000))
        last_error: str | None = None
        for candidate in ordered:
            try:
                frame = self.get_klines_window(
                    "spot",
                    candidate,
                    interval,
                    start_ms,
                    end_ms,
                    limit_per_page=page_limit,
                    max_pages=max_pages,
                    cancel_check=cancel_check,
                )
            except Exception as exc:  # пробуем следующий вариант
                if cancel_check is not None and cancel_check():
                    from app.services.market_data.api_models import MarketDataCancelled

                    raise MarketDataCancelled(
                        "Загрузка рыночных данных отменена"
                    ) from exc
                last_error = str(exc)
                continue
            if frame is not None and not frame.empty:
                return SpotKlinesResult(
                    frame=frame, spot_symbol=candidate, error=None
                )
            last_error = "пустой ответ"
        return SpotKlinesResult(
            frame=None, spot_symbol=None, error=last_error or "пустой ответ"
        )


    # -------------------- ДЕРИВАТИВЫ --------------------

    def get_premium_index_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check: CancelCheck = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> pd.DataFrame:
        key = (
            "premium_index_klines",
            str(symbol).upper(),
            str(interval).lower(),
            int(limit),
            start_ms,
            end_ms,
            _bucket(BASIS_TTL),
        )
        return self._cache.get_or_compute(
            key,
            BASIS_TTL,
            lambda: self._client.get_premium_index_klines(
                symbol,
                interval,
                limit,
                cancel_check=cancel_check,
                start_ms=start_ms,
                end_ms=end_ms,
            ),
            cancel_check=cancel_check,
        )

    def get_funding_history(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        *,
        cancel_check: CancelCheck = None,
    ) -> pd.Series:
        key = ("funding", str(symbol).upper(), int(start_ms), int(end_ms))
        return self._cache.get_or_compute(
            key,
            FUNDING_TTL,
            lambda: self._client.get_funding_history(
                symbol, start_ms, end_ms, cancel_check=cancel_check
            ),
            cancel_check=cancel_check,
        )

    def get_premium_index(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> PremiumIndex:
        key = ("premium_index", str(symbol).upper(), _bucket(PREMIUM_TTL))
        return self._cache.get_or_compute(
            key,
            PREMIUM_TTL,
            lambda: self._client.get_premium_index(
                symbol, cancel_check=cancel_check
            ),
            cancel_check=cancel_check,
        )


    # -------------------- OI --------------------

    def get_oi_history(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        need_points: int,
        desired_start: int,
        now_ms_value: int,
        *,
        okx_inst_id: str | None = None,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check: CancelCheck = None,
    ) -> OIHistoryResult:
        ex = str(exchange).lower()
        if ex not in EXCHANGE_ORDER:
            return OIHistoryResult(
                series=pd.Series(dtype=float), available=False, error="неизвестная биржа"
            )
        key = (
            "oi_history",
            ex,
            str(symbol).upper(),
            str(interval).lower(),
            int(need_points),
            int(desired_start),
            int(now_ms_value),
            end_ms,
            max_pages,
            _bucket(OI_TTL),
        )

        def _load() -> OIHistoryResult:
            from app.services.market_data.api_utils import timeframe_config

            usd_series: pd.Series | None = None
            exhausted = False
            if ex == "binance":
                series, usd_series = self._client.get_binance_oi_history(
                    symbol,
                    interval,
                    need_points,
                    desired_start,
                    now_ms_value,
                    cancel_check=cancel_check,
                    return_usd=True,
                )
            elif ex == "bybit":
                bybit_result = self._client.get_bybit_oi_history_result(
                    symbol,
                    str(timeframe_config(interval)["bybit"]),
                    need_points,
                    desired_start,
                    end_ms=end_ms,
                    max_pages=max_pages,
                    cancel_check=cancel_check,
                )
                series = bybit_result.series
                exhausted = bool(bybit_result.exhausted)
            else:
                inst_id = okx_inst_id or to_okx_swap_inst_id(symbol)
                if inst_id is None:
                    return OIHistoryResult(
                        series=pd.Series(dtype=float),
                        available=False,
                        error="OKX не поддерживает тикер",
                    )
                okx_result = self._client.get_okx_oi_history_result(
                    inst_id,
                    str(timeframe_config(interval)["okx"]),
                    need_points,
                    desired_start,
                    end_ms=end_ms,
                    max_pages=max_pages,
                    cancel_check=cancel_check,
                    return_usd=True,
                )
                series = okx_result.series
                usd_series = okx_result.usd_series
                exhausted = bool(okx_result.exhausted)
            available = isinstance(series, pd.Series) and not series.empty
            limited_before = (
                now_ms_value - BINANCE_OI_MAX_AGE_MS if ex == "binance" else None
            )
            return OIHistoryResult(
                series=(
                    series
                    if isinstance(series, pd.Series)
                    else pd.Series(dtype=float)
                ),
                available=available,
                limited_before_ms=limited_before,
                usd_series=usd_series if isinstance(usd_series, pd.Series) else None,
                exhausted=exhausted,
            )

        return self._cache.get_or_compute(
            key, OI_TTL, _load, cancel_check=cancel_check
        )

    def get_oi_latest_full(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        limit: int = 5,
        *,
        okx_inst_id: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> OIHistoryResult:
        """Последние точки OI вместе с USD-ноционалом (если биржа отдаёт)."""
        ex = str(exchange).lower()
        if ex not in EXCHANGE_ORDER:
            return OIHistoryResult(
                series=pd.Series(dtype=float), available=False, error="неизвестная биржа"
            )
        key = (
            "oi_latest_full",
            ex,
            str(symbol).upper(),
            str(interval).lower(),
            int(limit),
            _bucket(OI_LATEST_TTL),
        )

        def _load() -> OIHistoryResult:
            from app.services.market_data.api_utils import timeframe_config

            usd_series: pd.Series | None = None
            if ex == "binance":
                series, usd_series = self._client.get_binance_oi_latest(
                    symbol, interval, limit, return_usd=True, cancel_check=cancel_check
                )
            elif ex == "bybit":
                series = self._client.get_bybit_oi_latest(
                    symbol,
                    str(timeframe_config(interval)["bybit"]),
                    limit,
                    cancel_check=cancel_check,
                )
            else:
                inst_id = okx_inst_id or to_okx_swap_inst_id(symbol)
                if inst_id is None:
                    return OIHistoryResult(
                        series=pd.Series(dtype=float),
                        available=False,
                        error="OKX не поддерживает тикер",
                    )
                series, usd_series = self._client.get_okx_oi_latest(
                    inst_id,
                    str(timeframe_config(interval)["okx"]),
                    limit,
                    return_usd=True,
                    cancel_check=cancel_check,
                )
            available = isinstance(series, pd.Series) and not series.empty
            return OIHistoryResult(
                series=(
                    series
                    if isinstance(series, pd.Series)
                    else pd.Series(dtype=float)
                ),
                available=available,
                usd_series=usd_series if isinstance(usd_series, pd.Series) else None,
            )

        return self._cache.get_or_compute(
            key, OI_LATEST_TTL, _load, cancel_check=cancel_check
        )


    def get_oi_latest(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        limit: int = 5,
        *,
        okx_inst_id: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> pd.Series:
        ex = str(exchange).lower()
        key = (
            "oi_latest",
            ex,
            str(symbol).upper(),
            str(interval).lower(),
            int(limit),
            _bucket(OI_LATEST_TTL),
        )

        def _load() -> pd.Series:
            from app.services.market_data.api_utils import timeframe_config

            if ex == "binance":
                return self._client.get_binance_oi_latest(
                    symbol, interval, limit, cancel_check=cancel_check
                )
            if ex == "bybit":
                return self._client.get_bybit_oi_latest(
                    symbol,
                    str(timeframe_config(interval)["bybit"]),
                    limit,
                    cancel_check=cancel_check,
                )
            inst_id = okx_inst_id or to_okx_swap_inst_id(symbol)
            if inst_id is None:
                return pd.Series(dtype=float)
            return self._client.get_okx_oi_latest(
                inst_id,
                str(timeframe_config(interval)["okx"]),
                limit,
                cancel_check=cancel_check,
            )

        return self._cache.get_or_compute(
            key, OI_LATEST_TTL, _load, cancel_check=cancel_check
        )

    def get_live_oi(
        self,
        exchange: str,
        symbol: str,
        *,
        okx_inst_id: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> LiveOIValue | None:
        ex = str(exchange).lower()
        key = (
            "live_oi",
            ex,
            str(symbol).upper(),
            str(okx_inst_id or ""),
            _bucket(LIVE_OI_TTL),
        )

        def _load() -> LiveOIValue | None:
            if ex == "binance":
                value = self._client.get_binance_live_oi(
                    symbol, cancel_check=cancel_check
                )
                return LiveOIValue(now_ms(), value) if value is not None else None
            if ex == "bybit":
                coin, usd = self._client.get_bybit_live_oi_pair(
                    symbol, cancel_check=cancel_check
                )
                if coin is None:
                    return None
                return LiveOIValue(now_ms(), coin, usd)
            inst_id = okx_inst_id or to_okx_swap_inst_id(symbol)
            if inst_id is None:
                return None
            return self._client.get_okx_live_oi(inst_id, cancel_check=cancel_check)

        return self._cache.get_or_compute(
            key, LIVE_OI_TTL, _load, cancel_check=cancel_check
        )

    # -------------------- ЖИЗНЕННЫЙ ЦИКЛ --------------------

    def clear_cache(self) -> None:
        self._cache.clear()

    def shutdown(self) -> None:
        self._cache.clear()
        self._client.close()


_default_service: MarketDataService | None = None
_default_lock = threading.Lock()


def get_market_data_service() -> MarketDataService:
    """Возвращает процесс-синглтон сервиса рыночных данных."""
    global _default_service
    if _default_service is None:
        with _default_lock:
            if _default_service is None:
                _default_service = MarketDataService()
    return _default_service


def shutdown_market_data_service() -> None:
    """Закрывает общий HTTP-клиент при выходе из приложения."""
    global _default_service
    with _default_lock:
        service = _default_service
        _default_service = None
    if service is not None:
        service.shutdown()

