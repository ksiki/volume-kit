"""HTTP-клиент публичных API Binance/Bybit/OKX для рыночных данных."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable

import pandas as pd
import requests

from app.core.http_client import ProxyNotConfiguredError, create_http_session
from app.core.proxy import sanitize_error
from app.services.market_data.api_models import (
    ExchangeInfoLite,
    LiveOIValue,
    MarketDataCancelled,
    MarketDataError,
    OIHistoryFetchResult,
    PremiumIndex,
)
from app.services.market_data.api_utils import (
    BINANCE_FAPI,
    BINANCE_OI_LIMIT,
    BINANCE_SPOT,
    BYBIT_API,
    BYBIT_OI_LIMIT,
    MAX_OI_PAGES,
    OKX_OI_HISTORY_URL,
    OKX_OI_LIMIT,
    OKX_OPEN_INTEREST_URL,
    finite,
    now_ms,
    oi_pages_needed,
)

CancelCheck = Callable[[], object] | None


class MarketDataClient:
    """Низкоуровневые REST-запросы с thread-local сессиями и ретраями."""

    def __init__(self, timeout: tuple[float, float] = (3.05, 8.0)) -> None:
        self._timeout = timeout
        self._local = threading.local()
        self._sessions: list[requests.Session] = []
        self._sessions_lock = threading.Lock()

    @staticmethod
    def _check_cancel(cancel_check: CancelCheck) -> None:
        if cancel_check is None:
            return
        if cancel_check():
            raise MarketDataCancelled("Загрузка рыночных данных отменена")

    def _session_for_thread(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is not None and getattr(session, "closed", False):
            # Сессия была принудительно закрыта при shutdown — создаём новую.
            session = None
        if session is None:
            session = create_http_session()
            session.headers.update({"User-Agent": "VolumeKit/1.0 (+market-data)"})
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
                pass
            self._local.session = None

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass
        self._local = threading.local()

    def _get_json(
        self,
        url: str,
        params: dict[str, object],
        cancel_check: CancelCheck = None,
    ) -> object:
        last_error: Exception | None = None
        session = self._session_for_thread()
        for attempt in range(3):
            self._check_cancel(cancel_check)
            try:
                response = session.get(url, params=params, timeout=self._timeout)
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
                if attempt < 2:
                    delay = 0.35 * (2**attempt)
                    response = getattr(exc, "response", None)
                    if response is not None and getattr(response, "status_code", None) in (
                        418,
                        429,
                    ):
                        retry_after = response.headers.get("Retry-After")
                        try:
                            seconds = float(str(retry_after).strip())
                        except (TypeError, ValueError):
                            seconds = None
                        if seconds is not None:
                            delay = min(max(seconds, delay), 5.0)
                    time.sleep(delay)
                    self._check_cancel(cancel_check)
        raise MarketDataError(
            f"Не удалось получить {url}: {sanitize_error(last_error)}"
        )

    # -------------------- KLINES --------------------

    @staticmethod
    def _parse_klines(raw: object) -> pd.DataFrame:
        if not isinstance(raw, list) or not raw:
            return pd.DataFrame()
        records: list[dict[str, float | int]] = []
        for row in raw:
            if not isinstance(row, list) or len(row) < 10:
                continue
            try:
                close = float(row[4])
                volume = float(row[5])
                taker_buy = float(row[9])
                quote_volume = float(row[7]) if len(row) > 7 else close * volume
                taker_buy_quote = (
                    float(row[10]) if len(row) > 10 else close * taker_buy
                )
                records.append(
                    {
                        "open_time_ms": int(row[0]),
                        "open": float(row[1]),
                        "high": float(row[2]),
                        "low": float(row[3]),
                        "close": close,
                        "volume": volume,
                        "quote_volume": quote_volume,
                        "taker_buy": taker_buy,
                        "taker_buy_quote": taker_buy_quote,
                    }
                )
            except (TypeError, ValueError):
                continue
        if not records:
            return pd.DataFrame()
        frame = pd.DataFrame(records).set_index("open_time_ms").sort_index()
        return frame[~frame.index.duplicated(keep="last")]

    @staticmethod
    def _interval_ms(interval: str) -> int:
        clean = str(interval).strip().lower()
        if clean.endswith("m"):
            return int(clean[:-1]) * 60_000
        if clean.endswith("h"):
            return int(clean[:-1]) * 3_600_000
        if clean.endswith("d"):
            return int(clean[:-1]) * 86_400_000
        return 3_600_000

    @staticmethod
    def _klines_url(market: str) -> str:
        from app.services.market_data.api_utils import BINANCE_FAPI, BINANCE_SPOT

        return (
            f"{BINANCE_SPOT}/api/v3/klines"
            if market == "spot"
            else f"{BINANCE_FAPI}/fapi/v1/klines"
        )

    def get_klines_latest(
        self,
        market: str,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check: CancelCheck = None,
    ) -> pd.DataFrame:
        """Последние ``limit`` свечей (spot или USDⓈ-M futures)."""
        raw = self._get_json(
            self._klines_url(market),
            {"symbol": symbol, "interval": interval, "limit": int(limit)},
            cancel_check,
        )
        return self._parse_klines(raw)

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
        """История свечей с пагинацией по ``startTime``/``endTime`` (вперёд)."""
        step_ms = self._interval_ms(interval)
        page_cap = 1000 if market == "spot" else 1500
        limit_per_page = max(1, min(int(limit_per_page), page_cap))
        cursor = int(max(0, start_ms))
        end = int(end_ms)
        frames: list[pd.DataFrame] = []
        for _ in range(max(1, int(max_pages))):
            self._check_cancel(cancel_check)
            raw = self._get_json(
                self._klines_url(market),
                {
                    "symbol": symbol,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end,
                    "limit": int(limit_per_page),
                },
                cancel_check,
            )
            frame = self._parse_klines(raw)
            if frame.empty:
                break
            frames.append(frame)
            last = int(frame.index[-1])
            if last >= end or len(frame) < int(limit_per_page):
                break
            cursor = last + step_ms
        if not frames:
            return pd.DataFrame()
        result = pd.concat(frames)
        result = result[~result.index.duplicated(keep="last")].sort_index()
        return result.loc[(result.index >= start_ms) & (result.index <= end_ms)]

    # -------------------- ДЕРИВАТИВЫ --------------------

    @staticmethod
    def _parse_premium_index_klines(raw: object) -> pd.DataFrame:
        """Разбирает ответ premiumIndexKlines в DataFrame с колонкой basis_pct."""
        if not isinstance(raw, list) or not raw:
            return pd.DataFrame()
        records: list[dict[str, float]] = []
        for row in raw:
            if not isinstance(row, list) or len(row) < 5:
                continue
            try:
                records.append(
                    {
                        "open_time_ms": int(row[0]),
                        "basis_pct": float(row[4]) * 100.0,
                    }
                )
            except (TypeError, ValueError):
                continue
        if not records:
            return pd.DataFrame()
        frame = pd.DataFrame(records).set_index("open_time_ms").sort_index()
        return frame[~frame.index.duplicated(keep="last")]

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
        """Исторический premium index (базис) Binance Futures в процентах.

        При ``limit > 1500`` или явных ``start_ms``/``end_ms`` листает историю
        страницами по ``startTime``/``endTime``, чтобы на глубоком бэкфилле не
        оставалось пустых ``None`` в колонке базиса.
        """
        page_size = 1000
        limit_int = int(limit)
        if start_ms is None and end_ms is None and limit_int <= 1500:
            raw = self._get_json(
                f"{BINANCE_FAPI}/fapi/v1/premiumIndexKlines",
                {"symbol": symbol, "interval": interval, "limit": max(1, limit_int)},
                cancel_check,
            )
            return self._parse_premium_index_klines(raw)

        step_ms = self._interval_ms(interval)
        end = int(end_ms) if end_ms is not None else int(time.time() * 1000)
        if start_ms is not None:
            cursor = int(max(0, start_ms))
        else:
            cursor = max(0, end - (max(1, limit_int) + 2) * step_ms)
        frames: list[pd.DataFrame] = []
        for _ in range(20):
            self._check_cancel(cancel_check)
            raw = self._get_json(
                f"{BINANCE_FAPI}/fapi/v1/premiumIndexKlines",
                {
                    "symbol": symbol,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end,
                    "limit": page_size,
                },
                cancel_check,
            )
            frame = self._parse_premium_index_klines(raw)
            if frame.empty:
                break
            frames.append(frame)
            last_ts = int(frame.index[-1])
            if last_ts >= end or len(frame) < page_size:
                break
            cursor = last_ts + step_ms
        if not frames:
            return pd.DataFrame()
        result = pd.concat(frames)
        result = result[~result.index.duplicated(keep="last")].sort_index()
        if start_ms is None and end_ms is None and limit_int > 0:
            result = result.tail(limit_int)
        return result

    def get_funding_history(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        *,
        cancel_check: CancelCheck = None,
    ) -> pd.Series:
        """История ставки финансирования Binance Futures в процентах (с пагинацией)."""
        collected: dict[int, float] = {}
        cursor = int(max(0, start_ms))
        end = int(end_ms)
        for _ in range(20):
            self._check_cancel(cancel_check)
            payload = self._get_json(
                f"{BINANCE_FAPI}/fapi/v1/fundingRate",
                {
                    "symbol": symbol,
                    "startTime": cursor,
                    "endTime": end,
                    "limit": 1000,
                },
                cancel_check,
            )
            if not isinstance(payload, list) or not payload:
                break
            newest: int | None = None
            fresh = 0
            for item in payload:
                try:
                    ts = int(item["fundingTime"])
                    rate = float(item["fundingRate"]) * 100.0
                except (KeyError, TypeError, ValueError):
                    continue
                if ts not in collected:
                    fresh += 1
                collected[ts] = rate
                newest = ts if newest is None else max(newest, ts)
            if newest is None or fresh == 0 or len(payload) < 1000 or newest >= end:
                break
            cursor = newest + 1
        if not collected:
            return pd.Series(dtype=float)
        return pd.Series(collected, dtype=float).sort_index()

    def get_premium_index(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> PremiumIndex:
        """Текущий базис, live-ставка и время следующей выплаты."""
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/premiumIndex", {"symbol": symbol}, cancel_check
        )
        if not isinstance(payload, dict):
            return PremiumIndex()
        mark = payload.get("markPrice")
        index_price = payload.get("indexPrice")
        basis_pct: float | None = None
        if finite(mark) and finite(index_price) and float(index_price) > 0:
            basis_pct = (float(mark) - float(index_price)) / float(index_price) * 100.0
        funding = (
            float(payload["lastFundingRate"]) * 100.0
            if finite(payload.get("lastFundingRate"))
            else None
        )
        next_funding = (
            int(payload["nextFundingTime"])
            if finite(payload.get("nextFundingTime"))
            else None
        )
        return PremiumIndex(
            mark_price=float(mark) if finite(mark) else None,
            index_price=float(index_price) if finite(index_price) else None,
            basis_pct=basis_pct,
            last_funding_rate_pct=funding,
            next_funding_time_ms=next_funding,
        )

    def get_spot_exchange_info(
        self, *, cancel_check: CancelCheck = None
    ) -> ExchangeInfoLite:
        """Список активных спотовых пар Binance (один запрос, кэшируется сервисом)."""
        try:
            payload = self._get_json(
                f"{BINANCE_SPOT}/api/v3/exchangeInfo", {}, cancel_check
            )
        except MarketDataCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - справочник не критичен
            # Проброс пользовательской отмены: callback может бросить своё исключение.
            self._check_cancel(cancel_check)
            return ExchangeInfoLite(symbols=frozenset(), error=str(exc))
        if not isinstance(payload, dict):
            return ExchangeInfoLite(symbols=frozenset(), error="пустой ответ exchangeInfo")
        symbols: set[str] = set()
        for item in payload.get("symbols") or []:
            try:
                if str(item.get("status")) == "TRADING":
                    symbols.add(str(item["symbol"]).strip().upper())
            except (KeyError, TypeError):
                continue
        return ExchangeInfoLite(symbols=frozenset(symbols))

    # -------------------- OI HISTORY --------------------

    def get_binance_oi_history(
        self,
        symbol: str,
        period: str,
        need_points: int,
        desired_start: int,
        now_ms_value: int,
        *,
        cancel_check: CancelCheck = None,
        return_usd: bool = False,
    ) -> pd.Series | tuple[pd.Series, pd.Series | None]:
        collected: dict[int, float] = {}
        usd_collected: dict[int, float] = {}
        end_time = int(now_ms_value)
        pages = 0
        max_pages = max(
            12, math.ceil(max(1, need_points) / BINANCE_OI_LIMIT) + 2
        )
        max_pages = min(max_pages, MAX_OI_PAGES)
        while pages < max_pages:
            self._check_cancel(cancel_check)
            payload = self._get_json(
                f"{BINANCE_FAPI}/futures/data/openInterestHist",
                {
                    "symbol": symbol,
                    "period": period,
                    "limit": BINANCE_OI_LIMIT,
                    "endTime": int(end_time),
                },
                cancel_check,
            )
            if not isinstance(payload, list) or not payload:
                break
            for item in payload:
                try:
                    ts = int(item["timestamp"])
                    collected[ts] = float(item["sumOpenInterest"])
                except (KeyError, TypeError, ValueError):
                    continue
                if return_usd and finite(item.get("sumOpenInterestValue")):
                    usd_collected[ts] = float(item["sumOpenInterestValue"])
            try:
                oldest = int(payload[0]["timestamp"])
            except (KeyError, TypeError, ValueError):
                break
            pages += 1
            if len(payload) < BINANCE_OI_LIMIT:
                break
            if oldest <= desired_start:
                break
            if oldest < now_ms_value - 30 * 24 * 60 * 60 * 1000 - 3_600_000:
                break
            end_time = oldest - 1

        if not collected:
            coin = pd.Series(dtype=float)
            return (coin, None) if return_usd else coin
        coin = pd.Series(collected, dtype=float).sort_index().tail(need_points + 5)
        if not return_usd:
            return coin
        usd: pd.Series | None = None
        if usd_collected:
            usd = (
                pd.Series(usd_collected, dtype=float)
                .sort_index()
                .reindex(coin.index)
            )
            if usd.notna().sum() == 0:
                usd = None
        return coin, usd

    def get_binance_oi_latest(
        self,
        symbol: str,
        period: str,
        limit: int = 5,
        *,
        cancel_check: CancelCheck = None,
        return_usd: bool = False,
    ) -> pd.Series | tuple[pd.Series, pd.Series | None]:
        payload = self._get_json(
            f"{BINANCE_FAPI}/futures/data/openInterestHist",
            {"symbol": symbol, "period": period, "limit": int(limit)},
            cancel_check,
        )
        if not isinstance(payload, list):
            empty = pd.Series(dtype=float)
            return (empty, None) if return_usd else empty
        collected: dict[int, float] = {}
        usd_collected: dict[int, float] = {}
        for item in payload:
            try:
                ts = int(item["timestamp"])
                collected[ts] = float(item["sumOpenInterest"])
            except (KeyError, TypeError, ValueError):
                continue
            if return_usd and finite(item.get("sumOpenInterestValue")):
                usd_collected[ts] = float(item["sumOpenInterestValue"])
        coin = pd.Series(collected, dtype=float).sort_index()
        if not return_usd:
            return coin
        usd: pd.Series | None = None
        if usd_collected and not coin.empty:
            usd = (
                pd.Series(usd_collected, dtype=float)
                .sort_index()
                .reindex(coin.index)
            )
            if usd.notna().sum() == 0:
                usd = None
        return coin, usd

    def get_bybit_oi_history_result(
        self,
        symbol: str,
        bybit_interval: str,
        need_points: int,
        desired_start: int,
        *,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check: CancelCheck = None,
    ) -> OIHistoryFetchResult:
        """История OI Bybit с признаком реального исчерпания истории."""
        collected: dict[int, float] = {}
        cursor: str | None = None
        pages_cap = (
            max(1, min(int(max_pages), MAX_OI_PAGES))
            if max_pages is not None
            else oi_pages_needed(need_points, BYBIT_OI_LIMIT)
        )
        exhausted = False
        for _ in range(pages_cap):
            self._check_cancel(cancel_check)
            params: dict[str, object] = {
                "category": "linear",
                "symbol": symbol,
                "intervalTime": bybit_interval,
                "limit": BYBIT_OI_LIMIT,
            }
            if cursor:
                params["cursor"] = cursor
            elif end_ms is not None:
                params["endTime"] = int(end_ms)
            payload = self._get_json(
                f"{BYBIT_API}/v5/market/open-interest", params, cancel_check
            )
            if not isinstance(payload, dict) or payload.get("retCode") != 0:
                raise MarketDataError(f"Ошибка Bybit open-interest: {payload}")
            result = payload.get("result") or {}
            items = result.get("list") or []
            if not items:
                exhausted = True
                break
            oldest = None
            for item in items:
                try:
                    ts = int(item["timestamp"])
                    value = float(item["openInterest"])
                except (KeyError, TypeError, ValueError):
                    continue
                collected[ts] = value
                oldest = ts if oldest is None else min(oldest, ts)
            cursor = result.get("nextPageCursor") or None
            if oldest is None or not cursor:
                exhausted = True
                break
            if oldest <= desired_start:
                exhausted = True
                break

        if not collected:
            return OIHistoryFetchResult(series=pd.Series(dtype=float), exhausted=True)
        series = (
            pd.Series(collected, dtype=float).sort_index().tail(need_points + 5)
        )
        return OIHistoryFetchResult(series=series, exhausted=exhausted)

    def get_bybit_oi_history(
        self,
        symbol: str,
        bybit_interval: str,
        need_points: int,
        desired_start: int,
        *,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check: CancelCheck = None,
    ) -> pd.Series:
        """Совместимая обёртка: только серия (см. ``*_result`` для exhausted)."""
        return self.get_bybit_oi_history_result(
            symbol,
            bybit_interval,
            need_points,
            desired_start,
            end_ms=end_ms,
            max_pages=max_pages,
            cancel_check=cancel_check,
        ).series

    def get_bybit_oi_latest(
        self,
        symbol: str,
        bybit_interval: str,
        limit: int = 5,
        *,
        cancel_check: CancelCheck = None,
    ) -> pd.Series:
        payload = self._get_json(
            f"{BYBIT_API}/v5/market/open-interest",
            {
                "category": "linear",
                "symbol": symbol,
                "intervalTime": bybit_interval,
                "limit": int(limit),
            },
            cancel_check,
        )
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            raise MarketDataError(f"Ошибка Bybit open-interest: {payload}")
        collected: dict[int, float] = {}
        for item in (payload.get("result") or {}).get("list") or []:
            try:
                collected[int(item["timestamp"])] = float(item["openInterest"])
            except (KeyError, TypeError, ValueError):
                continue
        return pd.Series(collected, dtype=float).sort_index()

    # -------------------- OKX OI --------------------

    def get_okx_oi_history_result(
        self,
        inst_id: str,
        period: str,
        need_points: int,
        desired_start: int,
        *,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check: CancelCheck = None,
        return_usd: bool = False,
    ) -> OIHistoryFetchResult:
        """История OI OKX (oiCcy — базовая монета, oiUsd — USD-ноционал).

        ``exhausted`` становится True только когда API реально перестал
        отдавать более старые страницы (пустой/короткий ответ, достигнут
        ``desired_start`` или retention-лимит), но не при упоре в ``max_pages``.
        """
        collected: dict[int, float] = {}
        usd_collected: dict[int, float] = {}
        end_cursor: int | None = int(end_ms) if end_ms is not None else None
        pages_cap = (
            max(1, min(int(max_pages), MAX_OI_PAGES))
            if max_pages is not None
            else oi_pages_needed(need_points, OKX_OI_LIMIT)
        )
        exhausted = False
        for _ in range(pages_cap):
            self._check_cancel(cancel_check)
            params: dict[str, object] = {
                "instId": inst_id,
                "period": period,
                "limit": OKX_OI_LIMIT,
            }
            if end_cursor is not None:
                params["end"] = int(end_cursor)
            payload = self._get_json(OKX_OI_HISTORY_URL, params, cancel_check)
            if not isinstance(payload, dict) or str(payload.get("code")) != "0":
                raise MarketDataError(f"Ошибка OKX open-interest-history: {payload}")
            rows = payload.get("data") or []
            if not rows:
                exhausted = True
                break

            oldest: int | None = None
            fresh = 0
            for row in rows:
                try:
                    ts = int(row[0])
                    value = float(row[2])  # oiCcy — OI в базовой монете
                except (IndexError, TypeError, ValueError):
                    continue
                if ts not in collected:
                    fresh += 1
                collected[ts] = value
                if return_usd and len(row) > 3 and finite(row[3]):
                    usd_collected[ts] = float(row[3])
                oldest = ts if oldest is None else min(oldest, ts)

            if oldest is None or fresh == 0:
                exhausted = True
                break
            if len(rows) < OKX_OI_LIMIT:
                exhausted = True
                break
            if oldest <= desired_start:
                exhausted = True
                break
            end_cursor = oldest - 1

        if not collected:
            return OIHistoryFetchResult(series=pd.Series(dtype=float), exhausted=True)
        coin = pd.Series(collected, dtype=float).sort_index().tail(need_points + 5)
        usd: pd.Series | None = None
        if return_usd and usd_collected:
            usd = (
                pd.Series(usd_collected, dtype=float)
                .sort_index()
                .reindex(coin.index)
            )
            if usd.notna().sum() == 0:
                usd = None
        return OIHistoryFetchResult(series=coin, exhausted=exhausted, usd_series=usd)

    def get_okx_oi_history(
        self,
        inst_id: str,
        period: str,
        need_points: int,
        desired_start: int,
        *,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check: CancelCheck = None,
        return_usd: bool = False,
    ) -> pd.Series | tuple[pd.Series, pd.Series | None]:
        """Совместимая обёртка: серия (и опционально USD-серия)."""
        result = self.get_okx_oi_history_result(
            inst_id,
            period,
            need_points,
            desired_start,
            end_ms=end_ms,
            max_pages=max_pages,
            cancel_check=cancel_check,
            return_usd=return_usd,
        )
        if return_usd:
            return result.series, result.usd_series
        return result.series

    def get_okx_oi_latest(
        self,
        inst_id: str,
        period: str,
        limit: int = 5,
        *,
        cancel_check: CancelCheck = None,
        return_usd: bool = False,
    ) -> pd.Series | tuple[pd.Series, pd.Series | None]:
        payload = self._get_json(
            OKX_OI_HISTORY_URL,
            {"instId": inst_id, "period": period, "limit": int(limit)},
            cancel_check,
        )
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise MarketDataError(f"Ошибка OKX open-interest-history: {payload}")
        collected: dict[int, float] = {}
        usd_collected: dict[int, float] = {}
        for row in payload.get("data") or []:
            try:
                ts = int(row[0])
                collected[ts] = float(row[2])
            except (IndexError, TypeError, ValueError):
                continue
            if return_usd and len(row) > 3 and finite(row[3]):
                usd_collected[ts] = float(row[3])
        coin = pd.Series(collected, dtype=float).sort_index()
        if not return_usd:
            return coin
        usd: pd.Series | None = None
        if usd_collected and not coin.empty:
            usd = (
                pd.Series(usd_collected, dtype=float)
                .sort_index()
                .reindex(coin.index)
            )
            if usd.notna().sum() == 0:
                usd = None
        return coin, usd

    # -------------------- LIVE OI --------------------

    def get_binance_live_oi(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> float | None:
        payload = self._get_json(
            f"{BINANCE_FAPI}/fapi/v1/openInterest", {"symbol": symbol}, cancel_check
        )
        if isinstance(payload, dict) and finite(payload.get("openInterest")):
            return float(payload["openInterest"])
        return None

    def get_bybit_live_oi(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> float | None:
        coin, _usd = self.get_bybit_live_oi_pair(symbol, cancel_check=cancel_check)
        return coin

    def get_bybit_live_oi_pair(
        self, symbol: str, *, cancel_check: CancelCheck = None
    ) -> tuple[float | None, float | None]:
        """Текущий OI Bybit: (openInterest в базовой монете, openInterestValue в USD)."""
        payload = self._get_json(
            f"{BYBIT_API}/v5/market/tickers",
            {"category": "linear", "symbol": symbol},
            cancel_check,
        )
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            return None, None
        items = (payload.get("result") or {}).get("list") or []
        if not items:
            return None, None
        coin = items[0].get("openInterest")
        usd = items[0].get("openInterestValue")
        return (
            float(coin) if finite(coin) else None,
            float(usd) if finite(usd) else None,
        )

    def get_okx_live_oi(
        self, inst_id: str, *, cancel_check: CancelCheck = None
    ) -> LiveOIValue | None:
        payload = self._get_json(
            OKX_OPEN_INTEREST_URL,
            {"instType": "SWAP", "instId": inst_id},
            cancel_check,
        )
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            return None
        items = payload.get("data") or []
        if not items:
            return None
        item = items[0]
        if not finite(item.get("oiCcy")):
            return None
        try:
            ts = int(item.get("ts"))
        except (TypeError, ValueError):
            ts = now_ms()
        usd_value = float(item["oiUsd"]) if finite(item.get("oiUsd")) else None
        return LiveOIValue(
            timestamp_ms=ts, value=float(item["oiCcy"]), usd_value=usd_value
        )

