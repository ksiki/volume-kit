"""Низкоуровневый REST-клиент Altseason Detector (Binance / CoinGecko / DeFiLlama).

Повторяет семантику ``MarketDataClient._get_json``: thread-local
``ProxyAwareSession`` (см. ``create_http_session``), 3 попытки с учётом
``Retry-After`` на 418/429, немедленный проброс ``ProxyNotConfiguredError``,
маскирование кредов через ``sanitize_error`` и проверка ``cancel_check``.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

import requests

from app.core.http_client import ProxyNotConfiguredError, create_http_session
from app.core.proxy import sanitize_error
from app.services.altseason.models import (
    AltseasonFetchCancelled,
    AltseasonFetchError,
)
from app.services.market_data.api_utils import BINANCE_FAPI, BINANCE_SPOT

log = logging.getLogger(__name__)

CancelCheck = Callable[[], object] | None

COINGECKO_API = "https://api.coingecko.com"
DEFILLAMA_API = "https://stablecoins.llama.fi"

DEFAULT_TIMEOUT: tuple[float, float] = (3.05, 8.0)
SHORT_TIMEOUT: tuple[float, float] = (2.5, 5.0)


class AltseasonApiClient:
    """REST-запросы для альтсезон-инструмента."""

    def __init__(self, timeout: tuple[float, float] = DEFAULT_TIMEOUT) -> None:
        self._timeout = timeout
        self._local = threading.local()
        self._sessions: list[requests.Session] = []
        self._sessions_lock = threading.Lock()

    # -------------------- СЛУЖЕБНОЕ --------------------

    @staticmethod
    def _check_cancel(cancel_check: CancelCheck) -> None:
        if cancel_check is not None and cancel_check():
            raise AltseasonFetchCancelled("Загрузка Altseason отменена")

    def _session_for_thread(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is not None and getattr(session, "closed", False):
            session = None
        if session is None:
            session = create_http_session()
            session.headers.update({"User-Agent": "VolumeKit/1.0 (altseason)"})
            self._local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return session

    def close_thread_session(self) -> None:
        session = getattr(self._local, "session", None)
        if session is not None:
            try:
                session.close()
            except Exception:
                log.debug("Не удалось закрыть HTTP-сессию Altseason", exc_info=True)
            self._local.session = None

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                log.debug("Не удалось закрыть HTTP-сессию Altseason", exc_info=True)
        self._local = threading.local()

    def _get_json(
        self,
        url: str,
        params: dict[str, object] | None = None,
        cancel_check: CancelCheck = None,
        *,
        timeout: tuple[float, float] | None = None,
        attempts: int = 3,
    ) -> object:
        self._check_cancel(cancel_check)
        last_error: Exception | None = None
        session = self._session_for_thread()
        used_timeout = timeout or self._timeout
        tries = max(1, int(attempts))
        for attempt in range(tries):
            self._check_cancel(cancel_check)
            try:
                response = session.get(url, params=params, timeout=used_timeout)
                if response.status_code in (418, 429) or response.status_code >= 500:
                    raise requests.HTTPError(
                        f"HTTP {response.status_code} для {url}", response=response
                    )
                response.raise_for_status()
                return response.json()
            except ProxyNotConfiguredError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < tries - 1:
                    delay = 0.35 * (2**attempt)
                    response = getattr(exc, "response", None)
                    status = getattr(response, "status_code", None)
                    if status in (418, 429):
                        retry_after = response.headers.get("Retry-After")
                        try:
                            seconds = float(str(retry_after).strip())
                        except (TypeError, ValueError):
                            seconds = None
                        if seconds is not None:
                            delay = min(max(seconds, delay), 5.0)
                    time.sleep(delay)
                    self._check_cancel(cancel_check)
        raise AltseasonFetchError(
            f"Не удалось получить {url}: {sanitize_error(last_error)}"
        )

    # -------------------- BINANCE --------------------

    @staticmethod
    def _dict_items(payload: object) -> list[dict[str, object]]:
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def get_spot_exchange_info(
        self, *, cancel_check: CancelCheck = None
    ) -> list[dict[str, object]]:
        """Активные спотовые USDT-пары Binance."""
        payload = self._get_json(
            f"{BINANCE_SPOT}/api/v3/exchangeInfo",
            None,
            cancel_check,
            timeout=(4.0, 10.0),
        )
        symbols = payload.get("symbols") if isinstance(payload, dict) else None
        result: list[dict[str, object]] = []
        for item in self._dict_items(symbols):
            if item.get("status") != "TRADING":
                continue
            if str(item.get("quoteAsset", "")).upper() != "USDT":
                continue
            if item.get("isSpotTradingAllowed") is False:
                continue
            result.append(item)
        return result

    def get_futures_exchange_info(
        self, *, cancel_check: CancelCheck = None
    ) -> list[dict[str, object]]:
        """Активные бессрочные USDT-контракты Binance Futures."""
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/exchangeInfo",
            None,
            cancel_check,
            timeout=(4.0, 10.0),
        )
        symbols = payload.get("symbols") if isinstance(payload, dict) else None
        result: list[dict[str, object]] = []
        for item in self._dict_items(symbols):
            if item.get("status") != "TRADING":
                continue
            if str(item.get("contractType", "")).upper() != "PERPETUAL":
                continue
            if str(item.get("quoteAsset", "")).upper() != "USDT":
                continue
            result.append(item)
        return result

    def get_spot_tickers_24hr(
        self, *, cancel_check: CancelCheck = None
    ) -> list[dict[str, object]]:
        payload = self._get_json(
            f"{BINANCE_SPOT}/api/v3/ticker/24hr",
            None,
            cancel_check,
            timeout=(5.0, 12.0),
        )
        return self._dict_items(payload)

    def get_futures_tickers_24hr(
        self, *, cancel_check: CancelCheck = None
    ) -> list[dict[str, object]]:
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/ticker/24hr",
            None,
            cancel_check,
            timeout=(5.0, 12.0),
        )
        return self._dict_items(payload)

    def get_premium_index_all(
        self, *, cancel_check: CancelCheck = None
    ) -> list[dict[str, object]]:
        """Один запрос: funding rate и mark price по всем фьючерс-символам."""
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/premiumIndex",
            None,
            cancel_check,
            timeout=(4.0, 10.0),
        )
        return self._dict_items(payload)

    def get_open_interest(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> float | None:
        """Текущий открытый интерес Binance Futures в монетах."""
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/openInterest",
            {"symbol": str(symbol).upper()},
            cancel_check,
            timeout=(3.05, 8.0),
        )
        if not isinstance(payload, dict):
            return None
        try:
            value = float(payload.get("openInterest"))
        except (TypeError, ValueError):
            return None
        if math.isnan(value) or value < 0:
            return None
        return value

    # -------------------- COINGECKO / DEFILLAMA --------------------

    def _optional_json(
        self,
        url: str,
        params: dict[str, object] | None,
        cancel_check: CancelCheck,
        *,
        timeout: tuple[float, float],
        label: str,
    ) -> object | None:
        """Опциональный провайдер: любой сбой -> None (graceful degradation)."""
        try:
            return self._get_json(
                url, params, cancel_check, timeout=timeout, attempts=2
            )
        except AltseasonFetchCancelled:
            raise
        except ProxyNotConfiguredError:
            raise
        except AltseasonFetchError as exc:
            log.info("%s недоступен: %s", label, sanitize_error(exc))
            return None

    def get_coingecko_markets(
        self,
        *,
        per_page: int = 250,
        cancel_check: CancelCheck = None,
    ) -> list[dict[str, object]] | None:
        """Топ монет по капитализации; None при 429/недоступности (fallback)."""
        payload = self._optional_json(
            f"{COINGECKO_API}/api/v3/coins/markets",
            {
                "vs_currency": "usd",
                "order": "market_cap_desc",
                "per_page": int(per_page),
                "page": 1,
                "sparkline": "false",
            },
            cancel_check,
            timeout=SHORT_TIMEOUT,
            label="CoinGecko markets",
        )
        if not isinstance(payload, list):
            return None
        return [item for item in payload if isinstance(item, dict)]

    def get_coingecko_global(
        self, *, cancel_check: CancelCheck = None
    ) -> dict[str, object] | None:
        """Глобальные метрики (BTC.D, ETH.D, капитализации); None при сбое."""
        payload = self._optional_json(
            f"{COINGECKO_API}/api/v3/global",
            None,
            cancel_check,
            timeout=SHORT_TIMEOUT,
            label="CoinGecko global",
        )
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def get_defillama_stablecoins(
        self, *, cancel_check: CancelCheck = None
    ) -> list[object] | None:
        """Дневная история капитализации стейблкоинов; None при сбое."""
        payload = self._optional_json(
            f"{DEFILLAMA_API}/stablecoincharts/all",
            None,
            cancel_check,
            timeout=(3.0, 6.0),
            label="DeFiLlama stablecoins",
        )
        return payload if isinstance(payload, list) else None
