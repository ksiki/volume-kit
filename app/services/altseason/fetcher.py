"""Загрузка данных Altseason Detector: Binance + опциональные CoinGecko/DeFiLlama."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from app.services.altseason.client import AltseasonApiClient
from app.services.altseason.engine import (
    deriv_metrics_for_universe,
)
from app.services.altseason.models import (
    AltseasonFetchCancelled,
    AltseasonFetchError,
    AltseasonParams,
    AltseasonRaw,
    DerivSnapshot,
    MacroSnapshot,
    UniverseCoin,
)
from app.services.altseason.store import AltseasonStore
from app.services.altseason.universe import build_universe
from app.services.market_data.api_service import (
    MarketDataService,
    get_market_data_service,
)
from app.services.market_data.api_utils import add_warning, now_ms

log = logging.getLogger(__name__)

DAY_MS = 86_400_000
LOOKBACK_DAYS = 95
KLINES_MAX_PAGES = 2
KLINES_TAIL_OVERLAP_DAYS = 2
MAX_KLINES_WORKERS = 6
MAX_OI_WORKERS = 4

DERIV_TTL_MS = 5 * 60 * 1000             # деривативы: 5 минут
MACRO_GLOBAL_TTL_MS = 15 * 60 * 1000     # CoinGecko global: 15 минут
STABLECOINS_TTL_MS = 6 * 60 * 60 * 1000  # DeFiLlama: 6 часов

META_DERIV_TS = "deriv_fetched_ts"
META_DERIV_JSON = "deriv_snapshot_json"
META_MACRO_GLOBAL_TS = "macro_global_ts"
META_MACRO_GLOBAL_JSON = "macro_global_json"
META_STABLECOINS_TS = "stablecoins_ts"


def _finite_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not np.isfinite(number):
        return None
    return number


def _snapshot_to_json(snapshot: DerivSnapshot) -> str:
    payload = {
        "funding_rate_pct": snapshot.funding_rate_pct,
        "mark_price": snapshot.mark_price,
        "open_interest": snapshot.open_interest,
        "open_interest_usd": snapshot.open_interest_usd,
        "fetched_at_ms": snapshot.fetched_at_ms,
    }
    return json.dumps(payload, ensure_ascii=False)


def _snapshot_from_json(raw: str | None) -> DerivSnapshot | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    def _float_map(value: object) -> dict[str, float]:
        if not isinstance(value, dict):
            return {}
        out: dict[str, float] = {}
        for key, item in value.items():
            number = _finite_float(item)
            if number is not None:
                out[str(key).upper()] = number
        return out

    return DerivSnapshot(
        funding_rate_pct=_float_map(payload.get("funding_rate_pct")),
        mark_price=_float_map(payload.get("mark_price")),
        open_interest=_float_map(payload.get("open_interest")),
        open_interest_usd=_float_map(payload.get("open_interest_usd")),
        fetched_at_ms=int(_finite_float(payload.get("fetched_at_ms")) or 0),
    )


def _parse_coingecko_global(payload: dict[str, object] | None) -> dict[str, float | None]:
    """BTC.D / ETH.D / капитализации из /api/v3/global."""
    out: dict[str, float | None] = {
        "btc_dominance": None,
        "eth_dominance": None,
        "total_market_cap_usd": None,
        "btc_market_cap_usd": None,
    }
    if not isinstance(payload, dict):
        return out
    pct = payload.get("market_cap_percentage")
    total_map = payload.get("total_market_cap")
    total = _finite_float(total_map.get("usd")) if isinstance(total_map, dict) else None
    btc_d = _finite_float(pct.get("btc")) if isinstance(pct, dict) else None
    eth_d = _finite_float(pct.get("eth")) if isinstance(pct, dict) else None
    out["btc_dominance"] = btc_d
    out["eth_dominance"] = eth_d
    out["total_market_cap_usd"] = total
    if total is not None and btc_d is not None:
        out["btc_market_cap_usd"] = total * btc_d / 100.0
    return out


def _parse_defillama_stablecoins(payload: list[object] | None) -> pd.Series:
    """Дневной ряд общей капитализации стейблкоинов (index=day_ms int64)."""
    if not payload:
        return pd.Series(dtype=float)
    points: dict[int, float] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_date = _finite_float(item.get("date"))
        if raw_date is None:
            continue
        ts_sec = int(raw_date)
        ts_ms = ts_sec * 1000 if ts_sec < 10**11 else ts_sec
        day_ms = (ts_ms // DAY_MS) * DAY_MS
        total: float | None = None
        for key in ("totalCirculating", "totalCirculatingUSD"):
            value = item.get(key)
            if isinstance(value, dict):
                pegged = _finite_float(value.get("peggedUSD"))
                if pegged is not None and pegged > 0:
                    total = pegged
                    break
                numbers = [
                    number
                    for number in (_finite_float(v) for v in value.values())
                    if number is not None and number > 0
                ]
                if numbers:
                    total = float(sum(numbers))
                    break
            else:
                scalar = _finite_float(value)
                if scalar is not None and scalar > 0:
                    total = scalar
                    break
        if total is not None:
            points[day_ms] = total
    if not points:
        return pd.Series(dtype=float)
    index = np.array(sorted(points), dtype=np.int64)
    values = np.array([points[int(t)] for t in index], dtype=np.float64)
    return pd.Series(values, index=index, dtype=float)


class AltseasonFetcher:
    """Полная (с дисковым кэшем) загрузка данных альтсезон-анализа."""

    def __init__(
        self,
        service: MarketDataService | None = None,
        client: AltseasonApiClient | None = None,
        store: AltseasonStore | None = None,
        cancel_check: Callable[[], bool] | None = None,
        progress_cb: Callable[[str], None] | None = None,
        use_cache: bool = True,
        cache_dir: Path | None = None,
    ) -> None:
        self._service = service or get_market_data_service()
        self._client = client or AltseasonApiClient()
        self._store_given = store
        self._store_obj: AltseasonStore | None = store
        self._cancel_check = cancel_check
        self._progress_cb = progress_cb
        self._use_cache = bool(use_cache)
        self._cache_dir = cache_dir
        self._warnings: list[str] = []

    # -------------------- СЛУЖЕБНОЕ --------------------

    def _cancel_probe(self) -> bool:
        if self._cancel_check is not None and self._cancel_check():
            raise AltseasonFetchCancelled("Загрузка Altseason отменена")
        return False

    def _stage(self, text: str) -> None:
        if self._progress_cb is not None:
            try:
                self._progress_cb(text)
            except Exception:
                log.debug("Ошибка progress_cb Altseason", exc_info=True)

    def _add_warning(self, message: str) -> None:
        add_warning(self._warnings, message)

    def _get_store(self) -> AltseasonStore | None:
        if not self._use_cache:
            return None
        if self._store_obj is not None:
            return self._store_obj
        try:
            self._store_obj = AltseasonStore(
                cache_dir=self._cache_dir, on_warning=self._add_warning
            )
        except Exception:
            log.exception("Не удалось открыть SQLite-кэш Altseason")
            return None
        return self._store_obj

    def close(self) -> None:
        """Закрывает соединения SQLite и HTTP-сессию текущего потока."""
        if self._store_obj is not None:
            try:
                self._store_obj.close_thread_connection()
            except Exception:
                log.debug("Не удалось закрыть SQLite Altseason", exc_info=True)
        try:
            self._client.close_thread_session()
        except Exception:
            log.debug("Не удалось закрыть HTTP-сессию Altseason", exc_info=True)

    @staticmethod
    def _run_parallel(
        tasks: dict[str, Callable[[], object]],
        *,
        max_workers: int = MAX_KLINES_WORKERS,
    ) -> tuple[dict[str, object], dict[str, Exception]]:
        results: dict[str, object] = {}
        errors: dict[str, Exception] = {}
        if not tasks:
            return results, errors
        workers = max(1, min(len(tasks), int(max_workers)))
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="altseason")
        try:
            futures = {pool.submit(task): name for name, task in tasks.items()}
            for future, name in futures.items():
                try:
                    results[name] = future.result()
                except AltseasonFetchCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - опциональный источник
                    errors[name] = exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return results, errors

    # -------------------- КЭШ --------------------

    def load_cached(self, params: AltseasonParams) -> AltseasonRaw | None:
        """Мгновенный снимок из SQLite (без сети); None если кэша нет."""
        store = self._get_store()
        if store is None:
            return None
        try:
            universe = store.load_universe()
            if not universe:
                return None
            klines = store.load_all_klines()
            spot = {
                symbol: frame
                for symbol, frame in klines.get("spot", {}).items()
                if not frame.empty
            }
            fut = {
                symbol: frame
                for symbol, frame in klines.get("futures", {}).items()
                if not frame.empty
            }
            if "BTCUSDT" not in spot and "BTCUSDT" not in fut:
                return None
            symbols_with_data = set(spot) | set(fut)
            if len(symbols_with_data) < max(2, len(universe) // 2):
                return None
            deriv_snapshot = _snapshot_from_json(store.get_meta(META_DERIV_JSON))
            macro = self._macro_from_store(store)
            return AltseasonRaw(
                params=params,
                universe=universe,
                spot_klines=spot,
                fut_klines=fut,
                deriv=deriv_snapshot,
                macro=macro,
                deriv_history=store.load_deriv_series(),
                macro_history=store.load_macro_series(),
                warnings=[],
                fetched_at_ms=now_ms(),
                cache_info={"source": "cache"},
            )
        except Exception:
            log.exception("Не удалось прочитать кэш Altseason")
            return None

    def _macro_from_store(self, store: AltseasonStore) -> MacroSnapshot | None:
        """Собирает MacroSnapshot из накопленных данных SQLite (или None)."""
        stablecoins = store.load_stablecoin_series()
        global_payload: dict[str, object] | None = None
        raw_json = store.get_meta(META_MACRO_GLOBAL_JSON)
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    global_payload = parsed
            except (TypeError, ValueError):
                global_payload = None
        global_ts = _finite_float(store.get_meta(META_MACRO_GLOBAL_TS))
        stable_ts = _finite_float(store.get_meta(META_STABLECOINS_TS))
        has_stables = stablecoins is not None and len(stablecoins) > 0
        if global_payload is None and not has_stables:
            return None
        parsed_global = _parse_coingecko_global(global_payload)
        return MacroSnapshot(
            btc_dominance=parsed_global["btc_dominance"],
            eth_dominance=parsed_global["eth_dominance"],
            btc_dominance_ex_stables=None,
            btc_market_cap_usd=parsed_global["btc_market_cap_usd"],
            total_market_cap_usd=parsed_global["total_market_cap_usd"],
            stablecoin_mcap=stablecoins if has_stables else None,
            global_updated_at_ms=int(global_ts) if global_ts is not None else None,
            stablecoins_updated_at_ms=int(stable_ts) if stable_ts is not None else None,
            sources={
                "coingecko": bool(global_payload),
                "defillama": has_stables,
            },
        )

    # -------------------- KLINES --------------------

    def _sync_klines(
        self,
        universe: list[UniverseCoin],
        store: AltseasonStore | None,
        *,
        now: int,
        window_days: int,
    ) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
        """Инкрементальный синк дневных свечей; возвращает (spot, futures)."""
        needed_days = int(window_days) + LOOKBACK_DAYS + 5
        history_start = ((now - needed_days * DAY_MS) // DAY_MS) * DAY_MS
        tasks: dict[str, Callable[[], object]] = {}
        full_range_keys: set[str] = set()

        for coin in universe:
            base = coin.base_asset.upper()
            symbol = f"{base}USDT"
            markets: list[str] = []
            if coin.has_spot or not coin.has_futures:
                markets.append("spot")
            if coin.has_futures:
                markets.append("futures")
            for market in markets:
                last_cached = None
                left_done = False
                if store is not None:
                    _, last_cached = store.kline_bounds(symbol, market)
                    left_done = store.get_meta(f"klines_left_done:{symbol}:{market}") == "1"
                if last_cached is not None and (last_cached >= now - 2 * DAY_MS or left_done):
                    # Инкрементально: только хвост от последнего сохранённого дня
                    start = max(
                        history_start,
                        last_cached - KLINES_TAIL_OVERLAP_DAYS * DAY_MS,
                    )
                else:
                    start = history_start
                task_key = f"{symbol}:{market}"
                if start <= history_start:
                    full_range_keys.add(task_key)

                def _task(
                    sym: str = symbol, mkt: str = market, s: int = start
                ) -> object:
                    return self._service.get_klines_window(
                        mkt,
                        sym,
                        "1d",
                        int(s),
                        int(now + DAY_MS),
                        limit_per_page=1000,
                        max_pages=KLINES_MAX_PAGES,
                        cancel_check=self._cancel_probe,
                    )

                tasks[task_key] = _task

        self._stage(f"Загрузка дневных свечей ({len(tasks)} пар)...")
        self._cancel_probe()
        results, errors = self._run_parallel(tasks, max_workers=MAX_KLINES_WORKERS)

        spot: dict[str, pd.DataFrame] = {}
        futures: dict[str, pd.DataFrame] = {}
        for key, frame in results.items():
            if not isinstance(frame, pd.DataFrame) or frame.empty:
                continue
            symbol, market = key.rsplit(":", 1)
            if store is not None:
                store.upsert_klines(symbol, market, frame, now_ms=now)
                if key in full_range_keys:
                    # Левый край запрошен полностью: повторно не бэкфиллим
                    store.set_meta(f"klines_left_done:{symbol}:{market}", "1")
            target = spot if market == "spot" else futures
            target[symbol] = frame
        for key, exc in errors.items():
            symbol, market = key.rsplit(":", 1)
            self._add_warning(f"Binance {market} {symbol}: {exc}")

        # Слияние с локальным кэшем (часть свечей могла не догрузиться).
        if store is not None:
            cached_klines = store.load_all_klines()
            for market, target in (("spot", spot), ("futures", futures)):
                for symbol, cached_frame in cached_klines.get(market, {}).items():
                    if cached_frame is None or cached_frame.empty:
                        continue
                    patch = target.get(symbol)
                    if patch is None:
                        target[symbol] = cached_frame
                    else:
                        merged = pd.concat([cached_frame, patch])
                        merged = merged[
                            ~merged.index.duplicated(keep="last")
                        ].sort_index()
                        target[symbol] = merged
        return spot, futures

    # -------------------- ДЕРИВАТИВЫ --------------------

    def _fetch_deriv(
        self,
        universe: list[UniverseCoin],
        store: AltseasonStore | None,
        *,
        now: int,
        force: bool,
    ) -> DerivSnapshot | None:
        """Снимок деривативов Binance Futures с 5-мин TTL (кроме ручного обновления)."""
        if store is not None and not force:
            ts = _finite_float(store.get_meta(META_DERIV_TS))
            if ts is not None and (now - ts) < DERIV_TTL_MS:
                cached = _snapshot_from_json(store.get_meta(META_DERIV_JSON))
                if cached is not None and not cached.is_empty:
                    return cached
        self._stage("Деривативы Binance Futures (funding, OI)...")
        self._cancel_probe()
        try:
            premium_rows = self._client.get_premium_index_all(
                cancel_check=self._cancel_probe
            )
        except AltseasonFetchCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - деривативы опциональны
            self._add_warning(f"Binance premiumIndex: {exc}")
            return None

        funding: dict[str, float] = {}
        mark_price: dict[str, float] = {}
        for row in premium_rows:
            symbol = str(row.get("symbol", "")).upper()
            if not symbol:
                continue
            mark = _finite_float(row.get("markPrice"))
            if mark is not None and mark > 0:
                mark_price[symbol] = mark
            rate = _finite_float(row.get("lastFundingRate"))
            if rate is not None:
                funding[symbol] = rate * 100.0
        if not funding and not mark_price:
            self._add_warning("Binance premiumIndex: пустой ответ")
            return None

        oi_tasks: dict[str, Callable[[], object]] = {}
        for coin in universe:
            if not coin.has_futures:
                continue
            symbol = f"{coin.base_asset.upper()}USDT"
            if symbol not in mark_price and symbol not in funding:
                continue

            def _task(sym: str = symbol) -> object:
                return self._client.get_open_interest(
                    sym, cancel_check=self._cancel_probe
                )

            oi_tasks[symbol] = _task
        oi_results, oi_errors = self._run_parallel(oi_tasks, max_workers=MAX_OI_WORKERS)
        open_interest: dict[str, float] = {}
        open_interest_usd: dict[str, float] = {}
        for symbol, value in oi_results.items():
            number = _finite_float(value)
            if number is None:
                continue
            open_interest[symbol] = number
            mark = mark_price.get(symbol)
            if mark is not None and mark > 0:
                open_interest_usd[symbol] = number * mark
        if oi_errors:
            failed = ", ".join(sorted(oi_errors)[:5])
            self._add_warning(
                f"Binance openInterest: недоступно {len(oi_errors)} симв. ({failed})"
            )

        snapshot = DerivSnapshot(
            funding_rate_pct=funding,
            mark_price=mark_price,
            open_interest=open_interest,
            open_interest_usd=open_interest_usd,
            fetched_at_ms=now,
        )
        if store is not None:
            store.set_meta(META_DERIV_TS, str(now))
            store.set_meta(META_DERIV_JSON, _snapshot_to_json(snapshot))
        return snapshot

    # -------------------- МАКРО (ОПЦИОНАЛЬНО) --------------------

    def _fetch_macro(
        self,
        store: AltseasonStore | None,
        *,
        now: int,
        force: bool,
        include_macro: bool,
    ) -> MacroSnapshot | None:
        """CoinGecko global (TTL 15 мин) + DeFiLlama stablecoins (TTL 6 ч)."""
        if not include_macro:
            return None
        self._stage("Макро-слой (CoinGecko / DeFiLlama)...")
        self._cancel_probe()

        global_payload: dict[str, object] | None = None
        if store is not None:
            ts = _finite_float(store.get_meta(META_MACRO_GLOBAL_TS))
            raw_json = store.get_meta(META_MACRO_GLOBAL_JSON)
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        global_payload = parsed
                except (TypeError, ValueError):
                    global_payload = None
            fresh = ts is not None and (now - ts) < MACRO_GLOBAL_TTL_MS
            if force or not fresh or global_payload is None:
                try:
                    fetched = self._client.get_coingecko_global(
                        cancel_check=self._cancel_probe
                    )
                except AltseasonFetchCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    fetched = None
                    self._add_warning(f"CoinGecko global: {exc}")
                if fetched is not None:
                    global_payload = fetched
                    store.set_meta(META_MACRO_GLOBAL_JSON, json.dumps(fetched))
                    store.set_meta(META_MACRO_GLOBAL_TS, str(now))
                elif global_payload is None:
                    self._add_warning("CoinGecko global недоступен — BTC.D = н/д")
        else:
            try:
                global_payload = self._client.get_coingecko_global(
                    cancel_check=self._cancel_probe
                )
            except AltseasonFetchCancelled:
                raise
            except Exception:  # noqa: BLE001
                global_payload = None

        stable_series: pd.Series = (
            store.load_stablecoin_series() if store is not None else pd.Series(dtype=float)
        )
        if store is not None:
            ts = _finite_float(store.get_meta(META_STABLECOINS_TS))
            fresh = ts is not None and (now - ts) < STABLECOINS_TTL_MS
            if force or not fresh or len(stable_series) == 0:
                try:
                    payload = self._client.get_defillama_stablecoins(
                        cancel_check=self._cancel_probe
                    )
                except AltseasonFetchCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    payload = None
                    self._add_warning(f"DeFiLlama stablecoins: {exc}")
                parsed_series = _parse_defillama_stablecoins(payload)
                if len(parsed_series) > 0:
                    store.upsert_stablecoin_series(parsed_series, now_ms=now)
                    store.set_meta(META_STABLECOINS_TS, str(now))
                    stable_series = parsed_series
                elif len(stable_series) == 0:
                    self._add_warning(
                        "DeFiLlama stablecoins недоступен — приток ликвидности = н/д"
                    )
        else:
            try:
                payload = self._client.get_defillama_stablecoins(
                    cancel_check=self._cancel_probe
                )
            except AltseasonFetchCancelled:
                raise
            except Exception:  # noqa: BLE001
                payload = None
            stable_series = _parse_defillama_stablecoins(payload)

        parsed_global = _parse_coingecko_global(global_payload)
        has_global = global_payload is not None and parsed_global["btc_dominance"] is not None
        has_stables = len(stable_series) > 0
        if not has_global and not has_stables:
            return None
        last_stable = (
            _finite_float(stable_series.sort_index().iloc[-1]) if has_stables else None
        )
        ex_stables = None
        total = parsed_global["total_market_cap_usd"]
        btc_mcap = parsed_global["btc_market_cap_usd"]
        if total is not None and btc_mcap is not None and last_stable is not None:
            denom = total - last_stable
            if denom > 0.0:
                ex_stables = btc_mcap / denom * 100.0
        return MacroSnapshot(
            btc_dominance=parsed_global["btc_dominance"],
            eth_dominance=parsed_global["eth_dominance"],
            btc_dominance_ex_stables=ex_stables,
            btc_market_cap_usd=btc_mcap,
            total_market_cap_usd=total,
            stablecoin_mcap=stable_series if has_stables else None,
            global_updated_at_ms=now if has_global else None,
            stablecoins_updated_at_ms=now if has_stables else None,
            sources={"coingecko": has_global, "defillama": has_stables},
        )

    # -------------------- ПОЛНАЯ ЗАГРУЗКА --------------------

    def fetch_full(
        self, params: AltseasonParams, cached: AltseasonRaw | None = None
    ) -> AltseasonRaw:
        """Полная синхронизация: универсум, klines, деривативы, макро и снимки."""
        self._warnings = []
        now = now_ms()
        store = self._get_store()

        self._stage("Построение универсума альтов...")
        self._cancel_probe()
        universe: list[UniverseCoin] = []
        try:
            universe, uni_warnings = build_universe(
                self._client,
                size=int(params.universe_size),
                cancel_check=self._cancel_probe,
                progress_cb=self._stage,
            )
            for warning in uni_warnings:
                self._add_warning(warning)
        except AltseasonFetchCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - фолбэк на кэш универсума
            self._add_warning(f"Универсум: {exc}")
            if cached is not None and cached.universe:
                universe = list(cached.universe)
            elif store is not None:
                universe = store.load_universe()
        if not universe:
            raise AltseasonFetchError("Не удалось построить универсум альтов")
        if store is not None:
            store.save_universe(universe, now_ms=now)

        self._cancel_probe()
        spot, futures = self._sync_klines(
            universe, store, now=now, window_days=int(params.window_days)
        )
        if not spot and not futures:
            if cached is not None and (cached.spot_klines or cached.fut_klines):
                spot = dict(cached.spot_klines)
                futures = dict(cached.fut_klines)
                self._add_warning("Свечи не загружены — используются данные кэша")
            else:
                raise AltseasonFetchError("Binance не вернул дневные свечи")

        self._cancel_probe()
        deriv = self._fetch_deriv(
            universe, store, now=now, force=bool(params.force_refresh)
        )
        if deriv is None and cached is not None and cached.deriv is not None:
            deriv = cached.deriv

        self._cancel_probe()
        macro = self._fetch_macro(
            store,
            now=now,
            force=bool(params.force_refresh),
            include_macro=bool(params.include_macro),
        )
        if macro is None and cached is not None and cached.macro is not None:
            macro = cached.macro

        # ---- дневные снимки деривативов и макро (накопление истории) ----
        if store is not None:
            day_ms = (now // DAY_MS) * DAY_MS
            if deriv is not None:
                agg = deriv_metrics_for_universe(universe, deriv)
                store.upsert_deriv_snapshot(
                    day_ms,
                    btc_funding_apr=agg.btc_funding_apr,
                    alt_funding_apr_median=agg.alt_funding_apr_median,
                    alt_funding_high_pct=agg.alt_funding_high_pct,
                    btc_oi_usd=agg.btc_oi_usd,
                    alt_oi_usd=agg.alt_oi_usd,
                    alt_oi_share=agg.alt_oi_share,
                    now_ms=now,
                )
            if macro is not None and (
                macro.btc_dominance is not None
                or macro.btc_dominance_ex_stables is not None
            ):
                store.upsert_macro_snapshot(
                    day_ms,
                    btc_d=macro.btc_dominance,
                    eth_d=macro.eth_dominance,
                    btc_d_ex_stables=macro.btc_dominance_ex_stables,
                    now_ms=now,
                )

        deriv_history = store.load_deriv_series() if store is not None else None
        macro_history = store.load_macro_series() if store is not None else None
        self._stage("Расчёт альтсезон-метрик...")
        return AltseasonRaw(
            params=params,
            universe=universe,
            spot_klines=spot,
            fut_klines=futures,
            deriv=deriv,
            macro=macro,
            deriv_history=deriv_history,
            macro_history=macro_history,
            warnings=list(self._warnings),
            fetched_at_ms=now,
            cache_info={
                "source": "network",
                "has_cache": cached is not None,
                "symbols": len(universe),
                "spot_symbols": len(spot),
                "fut_symbols": len(futures),
            },
        )
