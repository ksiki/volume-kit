"""Загрузка данных CVD & OI Flow через MarketDataService и локальный кэш (без Qt)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from app.services.cvd_oi_flow.models import (
    DashboardFetchCancelled,
    DashboardFetchError,
    DashboardParams,
    DashboardRaw,
)
from app.services.cvd_oi_flow.store import CvdOiStore
from app.services.market_data.api_models import (
    LiveOIValue,
    OIHistoryResult,
    PremiumIndex,
    SpotKlinesResult,
)
from app.services.market_data.api_service import (
    MarketDataService,
    get_market_data_service,
)
from app.services.market_data.api_utils import (
    BINANCE_OI_MAX_AGE_MS,
    BYBIT_OI_LIMIT,
    EXCHANGE_LABELS,
    MAX_OI_PAGES,
    OKX_OI_LIMIT,
    OKX_OI_MAX_BARS,
    TIMEFRAMES,
    add_warning,
    now_ms,
    timeframe_config,
    to_okx_swap_inst_id,
)

log = logging.getLogger(__name__)

KLINES_MAX_PAGES_PER_SYNC = 6
OI_BACKFILL_PAGES_PER_SYNC = 15
FUNDING_OVERLAP_MIN_MS = 24 * 3600 * 1000
# Basis/Premium: до 6 страниц по 1000 баров (=5000 баров) за синк.
PREMIUM_KLINES_MAX_PAGES = 6
PREMIUM_KLINES_LIMIT = 5000


def _enabled_exchanges(params: DashboardParams) -> tuple[str, ...]:
    enabled = ["binance"]
    if params.use_bybit:
        enabled.append("bybit")
    if params.use_okx:
        enabled.append("okx")
    return tuple(enabled)


def _normalize_tf(timeframe: str) -> str:
    tf = str(timeframe).strip().lower()
    return tf if tf in TIMEFRAMES else "1h"


def _floor_step(ts_ms: int, step_ms: int) -> int:
    step = max(1, int(step_ms))
    return (int(ts_ms) // step) * step


def _last_closed_open(
    frame: pd.DataFrame | None, step_ms: int, now_ms_value: int
) -> int | None:
    if frame is None or frame.empty:
        return None
    closed = frame.loc[frame.index + step_ms <= now_ms_value]
    if closed.empty:
        return None
    return int(closed.index[-1])


class DashboardFetcher:
    """Полная (с дисковым кэшем) и лёгкая Live-загрузка всех источников."""

    def __init__(
        self,
        service: MarketDataService | None = None,
        cancel_check: Callable[[], bool] | None = None,
        progress_cb: Callable[[str], None] | None = None,
        use_cache: bool = True,
        cache_dir: Path | None = None,
    ) -> None:
        self._service = service or get_market_data_service()
        self._cancel_check = cancel_check
        self._progress_cb = progress_cb
        self._use_cache = bool(use_cache)
        self._cache_dir = cache_dir
        self._stores: dict[str, CvdOiStore] = {}
        self._warnings: list[str] = []

    def _cancel_probe(self) -> bool:
        if self._cancel_check is not None and self._cancel_check():
            raise DashboardFetchCancelled("Загрузка CVD & OI Flow отменена")
        return False

    def _stage(self, text: str) -> None:
        if self._progress_cb is not None:
            try:
                self._progress_cb(text)
            except Exception:  # прогресс не должен ронять загрузку
                log.debug("Ошибка progress_cb CVD & OI Flow", exc_info=True)

    def _add_warning(self, message: str) -> None:
        add_warning(self._warnings, message)

    def close(self) -> None:
        """Закрывает соединения SQLite текущего потока (общий сервис не трогаем)."""
        for store in self._stores.values():
            store.close_thread_connection()
        self._stores.clear()

    def _get_store(self, symbol: str) -> CvdOiStore | None:
        if not self._use_cache:
            return None
        store = self._stores.get(symbol)
        if store is not None:
            return store
        try:
            store = CvdOiStore(
                symbol,
                cache_dir=self._cache_dir,
                on_warning=self._add_warning,
            )
        except Exception:  # кэш не должен ломать загрузку
            log.exception("Не удалось открыть SQLite-кэш CVD & OI Flow для %s", symbol)
            return None
        self._stores[symbol] = store
        return store

    @staticmethod
    def _run_parallel(
        tasks: dict[str, Callable[[], object]]
    ) -> tuple[dict[str, object], dict[str, Exception]]:
        results: dict[str, object] = {}
        errors: dict[str, Exception] = {}
        if not tasks:
            return results, errors
        workers = max(1, min(len(tasks), 6))
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cvd-flow")
        try:
            futures = {pool.submit(task): name for name, task in tasks.items()}
            for future, name in futures.items():
                try:
                    results[name] = future.result()
                except DashboardFetchCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - необязательный источник
                    errors[name] = exc
        finally:
            # При отмене/выходе не ждём зависшие сетевые потоки.
            pool.shutdown(wait=False, cancel_futures=True)
        return results, errors

    @staticmethod
    def _merge_frame(
        base: pd.DataFrame | None, patch: pd.DataFrame | None
    ) -> pd.DataFrame:
        """Сливает свечи без обрезки левого края (в рамках сессии)."""
        if base is None or base.empty:
            return patch.copy() if patch is not None else pd.DataFrame()
        if patch is None or patch.empty:
            return base.copy()
        result = pd.concat([base, patch])
        result = result[~result.index.duplicated(keep="last")].sort_index()
        return result

    @staticmethod
    def _merge_series(
        base: pd.Series | None, patch: pd.Series | None
    ) -> pd.Series:
        """Сливает разреженный ряд без обрезки левого края."""
        if base is None or base.empty:
            return patch.copy() if patch is not None else pd.Series(dtype=float)
        if patch is None or patch.empty:
            return base.copy()
        result = pd.concat([base, patch])
        result = result[~result.index.duplicated(keep="last")].sort_index()
        return result

    @staticmethod
    def _has_time_gap(
        cached_klines: pd.DataFrame | None,
        patch: pd.DataFrame | None,
        step_ms: int,
        now_ms_value: int,
    ) -> bool:
        if cached_klines is None or cached_klines.empty or patch is None or patch.empty:
            return False
        closed = cached_klines.loc[cached_klines.index + step_ms <= now_ms_value]
        if closed.empty:
            return False
        first_new = int(patch.index[0])
        last_closed = int(closed.index[-1])
        if first_new <= last_closed:
            return False
        return (first_new - last_closed) > 2 * step_ms

    # -------------------- КЭШ: СНИМОК --------------------

    def load_cached(
        self, symbol: str, params: DashboardParams
    ) -> DashboardRaw | None:
        """Мгновенный снимок из SQLite-кэша (без сети); None если кэша нет."""
        clean = str(symbol).strip().upper()
        if not clean:
            return None
        tf = _normalize_tf(params.timeframe)
        step_ms = int(timeframe_config(tf)["step_ms"])
        enabled = _enabled_exchanges(params)
        self._warnings = []
        store = self._get_store(clean)
        if store is None:
            return None
        return self._load_cached_raw(clean, tf, step_ms, enabled, store)

    def _load_cached_raw(
        self,
        clean: str,
        tf: str,
        step_ms: int,
        enabled: tuple[str, ...],
        store: CvdOiStore,
        *,
        now: int | None = None,
        require_futures: bool = True,
    ) -> DashboardRaw | None:
        now_value = now_ms() if now is None else int(now)
        fut = store.load_klines(tf, "futures")
        if fut is None or fut.empty:
            if require_futures:
                return None
            fut = pd.DataFrame()
        if len(fut) > 1:
            diffs = np.diff(fut.index.to_numpy(dtype=np.int64))
            if np.any(diffs > step_ms):
                add_warning(
                    self._warnings,
                    f"Кэш futures klines содержит разрыв (> {tf}) — будет догружен",
                )
                store.set_backfill_state(tf, "fut_klines", done=False)
        spot = store.load_klines(tf, "spot")
        spot_available = bool(spot is not None and not spot.empty)
        spot_symbol = store.get_spot_symbol()
        oi_by_exchange: dict[str, pd.Series] = {}
        oi_usd_by_exchange: dict[str, pd.Series] = {}
        oi_available: dict[str, bool] = {}
        oi_limited_before: dict[str, int | None] = {}
        for ex in enabled:
            frame = store.load_oi(tf, ex)
            if frame is not None and not frame.empty and "oi_coin" in frame.columns:
                oi_by_exchange[ex] = frame["oi_coin"].astype(float)
                if "oi_usd" in frame.columns and frame["oi_usd"].notna().any():
                    oi_usd_by_exchange[ex] = frame["oi_usd"].astype(float)
                oi_available[ex] = True
                oi_limited_before[ex] = (
                    now_value - BINANCE_OI_MAX_AGE_MS if ex == "binance" else None
                )
            else:
                oi_available[ex] = False
                oi_limited_before[ex] = None
        funding = store.load_funding()
        funding_series = funding if funding is not None and not funding.empty else None
        premium_klines = store.load_premium_klines(tf)
        if premium_klines is not None and premium_klines.empty:
            premium_klines = None
        return DashboardRaw(
            symbol=clean,
            timeframe=tf,
            step_ms=step_ms,
            fut_klines=fut,
            spot_klines=spot if spot_available else None,
            spot_available=spot_available,
            spot_symbol=spot_symbol,
            oi_by_exchange=oi_by_exchange,
            oi_available=oi_available,
            oi_limited_before_ms=oi_limited_before,
            live_oi_by_exchange={},
            funding_series=funding_series,
            premium=None,
            enabled_exchanges=enabled,
            warnings=list(self._warnings),
            fetched_at_ms=now_value,
            oi_usd_by_exchange=oi_usd_by_exchange,
            live_oi_usd_by_exchange={},
            premium_klines=premium_klines,
            anchor_open_ms=int(fut.index[0]) if not fut.empty else None,
            cache_info={"source": "cache", "bars": len(fut)},
        )

    def _fetch_klines_ranges(
        self,
        market: str,
        api_symbol: str,
        tf: str,
        step_ms: int,
        history_start: int,
        now: int,
        cached: pd.DataFrame | None,
        *,
        label: str,
        mandatory: bool = False,
    ) -> pd.DataFrame:
        """Сетевая загрузка klines: хвост + левый край (до 6 страниц на окно)."""
        desired_end = int(now) + step_ms
        ranges: list[tuple[int, int]] = []
        if cached is None or cached.empty:
            ranges.append((int(history_start), desired_end))
        else:
            first_cached = int(cached.index[0])
            last_cached = int(cached.index[-1])
            ranges.append(
                (max(int(history_start), last_cached - 2 * step_ms), desired_end)
            )
            if first_cached > int(history_start) + step_ms:
                ranges.append((int(history_start), first_cached - step_ms))
        limit_per_page = 1500 if market == "futures" else 1000
        frames: list[pd.DataFrame] = []
        last_error: Exception | None = None
        for start, end in ranges:
            if end < start:
                continue
            self._stage(f"Загрузка {label} klines...")
            self._cancel_probe()
            try:
                frame = self._service.get_klines_window(
                    market,
                    api_symbol,
                    tf,
                    int(start),
                    int(end),
                    limit_per_page=limit_per_page,
                    max_pages=KLINES_MAX_PAGES_PER_SYNC,
                    cancel_check=self._cancel_probe,
                )
            except DashboardFetchCancelled:
                raise
            except Exception as exc:  # ошибку решает вызывающий
                last_error = exc
                if mandatory:
                    raise DashboardFetchError(f"Binance {label} klines: {exc}") from exc
                add_warning(self._warnings, f"Binance {label} klines: {exc}")
                continue
            if frame is None or frame.empty:
                continue
            frames.append(frame)
            if len(frame) >= limit_per_page * KLINES_MAX_PAGES_PER_SYNC:
                add_warning(
                    self._warnings,
                    f"Binance {label} klines: лимит "
                    f"{KLINES_MAX_PAGES_PER_SYNC} страниц за синк",
                )
        if not frames:
            if mandatory and (cached is None or cached.empty):
                reason = str(last_error) if last_error is not None else "пустой ответ"
                raise DashboardFetchError(f"Binance {label} klines: {reason}")
            return pd.DataFrame()
        merged = frames[0]
        for part in frames[1:]:
            merged = self._merge_frame(merged, part)
        return merged[~merged.index.duplicated(keep="last")].sort_index()

    def _apply_oi_result(
        self,
        key: str,
        *,
        ex: str,
        plan: dict[str, object],
        result: object,
        error: object,
        is_backfill: bool,
        oi_by_exchange: dict[str, pd.Series],
        oi_usd_by_exchange: dict[str, pd.Series],
        oi_available: dict[str, bool],
        oi_limited_before: dict[str, int | None],
        store: CvdOiStore | None,
        tf: str,
        step_ms: int,
        now: int,
        history_start: int,
        warnings: list[str],
    ) -> None:
        """Обрабатывает результат OI-задачи: upsert в кэш + мёрж в raw-словари."""
        if not (isinstance(result, OIHistoryResult) and result.available):
            reason: object = error
            if isinstance(result, OIHistoryResult) and result.error:
                reason = result.error
            if error is not None or not is_backfill:
                add_warning(
                    warnings,
                    f"{EXCHANGE_LABELS.get(ex, ex)} OI недоступен"
                    + (f": {reason}" if reason else ""),
                )
            elif is_backfill and store is not None:
                prev_series = oi_by_exchange.get(ex)
                prev_first_ts = (
                    int(prev_series.index[0])
                    if prev_series is not None and not prev_series.empty
                    else history_start
                )
                store.set_backfill_state(
                    tf, f"oi_{ex}", cursor_ms=prev_first_ts, done=True
                )
            return
        coin = result.series
        usd = result.usd_series
        backfill_arg: tuple[int | None, bool] | None = None
        if ex != "binance":
            new_first = int(coin.index[0])
            prev_series = oi_by_exchange.get(ex)
            prev_first_ts = (
                int(prev_series.index[0])
                if prev_series is not None and not prev_series.empty
                else new_first
            )
            merged_first = min(prev_first_ts, new_first)
            target = int(plan.get("target", history_start))
            if is_backfill or plan.get("max_pages"):
                # Готово только если дошли до цели ИЛИ API реально перестал
                # отдавать старые страницы (exhausted), но не по лимиту страниц.
                done = merged_first <= target + step_ms or bool(
                    getattr(result, "exhausted", False)
                )
                backfill_arg = (merged_first, bool(done))
            if is_backfill:
                self._stage(
                    f"{EXCHANGE_LABELS.get(ex, ex)} OI: догружено {len(coin)} точек"
                )
        if store is not None:
            store.upsert_oi(
                tf,
                ex,
                coin,
                usd,
                step_ms=step_ms,
                now_ms=now,
                backfill=backfill_arg,
            )
        oi_by_exchange[ex] = self._merge_series(oi_by_exchange.get(ex), coin)
        if usd is not None and not usd.empty:
            oi_usd_by_exchange[ex] = self._merge_series(
                oi_usd_by_exchange.get(ex), usd
            )
        oi_available[ex] = True
        if ex == "binance":
            oi_limited_before[ex] = now - BINANCE_OI_MAX_AGE_MS
            merged_coin = oi_by_exchange.get(ex)
            oldest = (
                int(merged_coin.index[0])
                if merged_coin is not None and not merged_coin.empty
                else None
            )
            target = int(plan.get("target", history_start))
            fetched_oldest = int(coin.index[0])
            reached = oldest is not None and oldest <= target + step_ms
            api_floor = fetched_oldest <= now - BINANCE_OI_MAX_AGE_MS
            short = len(coin) < int(plan.get("need", 0))
            done = bool(reached or api_floor or short)
            if store is not None:
                store.set_backfill_state(tf, f"oi_{ex}", done=done)
            if (
                merged_coin is not None
                and len(merged_coin) > 1
                and oldest is not None
                and oldest < now - BINANCE_OI_MAX_AGE_MS
            ):
                diffs = np.diff(merged_coin.index.to_numpy(dtype=np.int64))
                if np.any(diffs > 2 * step_ms):
                    add_warning(
                        warnings,
                        "Binance OI: локальная история старше 30д "
                        "сохранена, в свежих данных разрыв",
                    )

    # -------------------- FULL / SYNС --------------------


    def fetch_full(
        self,
        symbol: str,
        params: DashboardParams,
        *,
        cached: DashboardRaw | None = None,
    ) -> DashboardRaw:
        """Полная синхронизация: диск-кэш + сеть (хвост + недостающий левый край)."""
        clean = str(symbol).strip().upper()
        if not clean:
            raise DashboardFetchError("Не задан тикер для CVD & OI Flow")
        tf = _normalize_tf(params.timeframe)
        cfg = timeframe_config(tf)
        step_ms = int(cfg["step_ms"])
        now = now_ms()
        visible_bars = max(1, int(getattr(params, "visible_bars", 200)))
        history_bars = max(
            visible_bars, int(getattr(params, "history_bars", visible_bars))
        )
        enabled = _enabled_exchanges(params)
        okx_inst_id = to_okx_swap_inst_id(clean)
        self._warnings = []
        warnings = self._warnings
        store = self._get_store(clean)
        if cached is None and store is not None:
            cached = self._load_cached_raw(
                clean,
                tf,
                step_ms,
                enabled,
                store,
                now=now,
                require_futures=False,
            )
        if cached is not None:
            for warning in cached.warnings:
                add_warning(warnings, str(warning))
        history_start = _floor_step(now - history_bars * step_ms, step_ms)
        binance_oi_target = max(
            history_start, now - BINANCE_OI_MAX_AGE_MS + step_ms
        )

        # ---------- FUTURES (обязательный мастер-ряд) ----------
        fut_cached = (
            cached.fut_klines
            if cached is not None and cached.fut_klines is not None
            else pd.DataFrame()
        )
        try:
            fut_fetched = self._fetch_klines_ranges(
                "futures",
                clean,
                tf,
                step_ms,
                history_start,
                now,
                fut_cached,
                label="Futures",
                mandatory=True,
            )
        except DashboardFetchCancelled:
            raise
        except DashboardFetchError as exc:
            if fut_cached.empty:
                raise
            add_warning(warnings, str(exc))
            fut_fetched = pd.DataFrame()
        if store is not None and not fut_fetched.empty:
            store.upsert_klines(tf, "futures", fut_fetched, now_ms=now, step_ms=step_ms)
        fut = (
            self._merge_frame(fut_cached, fut_fetched)
            if not fut_cached.empty
            else fut_fetched
        )
        if fut is None or fut.empty:
            raise DashboardFetchError(
                f"Binance Futures не вернул свечи для {clean} ({tf})"
            )
        # ---------- ПЛАН ПАРАЛЛЕЛЬНЫХ ЗАДАЧ ----------
        spot_symbol_cached = (
            (cached.spot_symbol if cached is not None else None)
            or (store.get_spot_symbol() if store is not None else None)
        )
        spot_cached = (
            cached.spot_klines
            if cached is not None
            and cached.spot_available
            and cached.spot_klines is not None
            else pd.DataFrame()
        )
        tasks: dict[str, Callable[[], object]] = {}

        def _spot_task() -> object:
            try:
                sym = spot_symbol_cached or self._service.resolve_spot_symbol(
                    clean, cancel_check=self._cancel_probe
                )
            except DashboardFetchCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                return SpotKlinesResult(frame=None, spot_symbol=None, error=str(exc))
            if not sym:
                return SpotKlinesResult(
                    frame=None, spot_symbol=None, error="спотовая пара не найдена"
                )
            try:
                frame = self._fetch_klines_ranges(
                    "spot",
                    sym,
                    tf,
                    step_ms,
                    history_start,
                    now,
                    spot_cached,
                    label="Spot",
                    mandatory=False,
                )
            except DashboardFetchCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                return SpotKlinesResult(frame=None, spot_symbol=sym, error=str(exc))
            if frame is None or frame.empty:
                return SpotKlinesResult(
                    frame=None, spot_symbol=sym, error="пустой ответ"
                )
            return SpotKlinesResult(frame=frame, spot_symbol=sym, error=None)

        tasks["spot"] = _spot_task

        # ---- Funding: от последнего события (или от history_start), НЕ от 30 дней ----
        funding_cached = cached.funding_series if cached is not None else None
        funding_ranges: list[tuple[str, int, int]] = []
        if funding_cached is not None and len(funding_cached) > 0:
            last_funding = int(funding_cached.index[-1])
            funding_start = _floor_step(
                last_funding - max(2 * step_ms, FUNDING_OVERLAP_MIN_MS), step_ms
            )
            funding_ranges.append(("funding", funding_start, now + step_ms))
            first_funding = int(funding_cached.index[0])
            if first_funding > history_start + step_ms:
                funding_ranges.append(
                    ("funding_head", history_start - step_ms, first_funding - 1)
                )
        else:
            funding_ranges.append(("funding", history_start - step_ms, now + step_ms))
        for task_name, start, end in funding_ranges:
            tasks[task_name] = (
                lambda s=start, e=end: self._service.get_funding_history(
                    clean, int(s), int(e), cancel_check=self._cancel_probe
                )
            )
        tasks["premium"] = lambda: self._service.get_premium_index(
            clean, cancel_check=self._cancel_probe
        )
        # ---- Premium index klines (Basis / Premium %): инкрементальный хвост ----
        premium_cached = cached.premium_klines if cached is not None else None
        if premium_cached is not None and not premium_cached.empty:
            premium_start = max(
                history_start, int(premium_cached.index[-1]) - 2 * step_ms
            )
        else:
            premium_start = history_start
        premium_start = max(
            premium_start,
            (now + step_ms) - PREMIUM_KLINES_MAX_PAGES * 1000 * step_ms,
        )
        tasks["premium_klines"] = (
            lambda s=premium_start: self._service.get_premium_index_klines(
                clean,
                tf,
                PREMIUM_KLINES_LIMIT,
                cancel_check=self._cancel_probe,
                start_ms=int(s),
                end_ms=int(now + step_ms),
            )
        )
        # ---- OI: план по биржам ----
        oi_plans: dict[str, dict[str, object]] = {}
        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                continue
            ex_cached = cached.oi_by_exchange.get(ex) if cached is not None else None
            meta = store.get_sync_meta(tf, f"oi_{ex}") if store is not None else None
            first_ms = (
                meta.first_ms
                if meta is not None and meta.first_ms is not None
                else (
                    int(ex_cached.index[0])
                    if ex_cached is not None and not ex_cached.empty
                    else None
                )
            )
            last_ms = (
                meta.last_ms
                if meta is not None and meta.last_ms is not None
                else (
                    int(ex_cached.index[-1])
                    if ex_cached is not None and not ex_cached.empty
                    else None
                )
            )
            backfill_done = bool(meta.backfill_done) if meta is not None else False
            if ex == "binance":
                target = binance_oi_target
                if (
                    backfill_done
                    and last_ms is not None
                    and last_ms >= now - 2 * step_ms
                ):
                    start = max(target, last_ms - 2 * step_ms)
                else:
                    start = target
                need_points = max(20, int(max(0, now - start) // step_ms) + 20)
                need_points = min(need_points, MAX_OI_PAGES * 500)
                oi_plans["oi_binance"] = {
                    "ex": ex,
                    "mode": "tail",
                    "need": need_points,
                    "start": start,
                    "target": target,
                    "end_ms": None,
                    "max_pages": None,
                }
                tasks["oi_binance"] = (
                    lambda n=need_points, s=start: self._service.get_oi_history(
                        "binance",
                        clean,
                        tf,
                        n,
                        int(s),
                        now,
                        cancel_check=self._cancel_probe,
                    )
                )
                continue
            # Bybit / OKX
            # OKX отдаёт максимум ~OKX_OI_MAX_BARS последних баров на период —
            # целимся не глубже, чтобы не крутить бесполезные бэкфиллы.
            ex_target = (
                max(history_start, now - OKX_OI_MAX_BARS * step_ms)
                if ex == "okx"
                else history_start
            )
            if last_ms is None:
                need = history_bars + 20
                oi_plans[f"oi_{ex}"] = {
                    "ex": ex,
                    "mode": "full",
                    "need": need,
                    "start": ex_target,
                    "target": ex_target,
                    "end_ms": None,
                    "max_pages": OI_BACKFILL_PAGES_PER_SYNC,
                }
                tasks[f"oi_{ex}"] = (
                    lambda ex=ex, n=need, s=ex_target: self._service.get_oi_history(
                        ex,
                        clean,
                        tf,
                        n,
                        int(s),
                        now,
                        okx_inst_id=okx_inst_id,
                        max_pages=OI_BACKFILL_PAGES_PER_SYNC,
                        cancel_check=self._cancel_probe,
                    )
                )
                continue
            tail_start = max(ex_target, last_ms - 2 * step_ms)
            need_tail = max(5, int(max(0, now - tail_start) // step_ms) + 5)
            oi_plans[f"oi_{ex}"] = {
                "ex": ex,
                "mode": "tail",
                "need": need_tail,
                "start": tail_start,
                "target": ex_target,
                "end_ms": None,
                "max_pages": None,
            }
            tasks[f"oi_{ex}"] = (
                lambda ex=ex, n=need_tail, s=tail_start: self._service.get_oi_history(
                    ex,
                    clean,
                    tf,
                    n,
                    int(s),
                    now,
                    okx_inst_id=okx_inst_id,
                    cancel_check=self._cancel_probe,
                )
            )
            if (
                not backfill_done
                and first_ms is not None
                and first_ms > ex_target + step_ms
            ):
                limit = BYBIT_OI_LIMIT if ex == "bybit" else OKX_OI_LIMIT
                pages = OI_BACKFILL_PAGES_PER_SYNC
                need_bf = pages * limit
                end_ms = first_ms - 1
                oi_plans[f"oi_bf_{ex}"] = {
                    "ex": ex,
                    "mode": "backfill",
                    "need": need_bf,
                    "start": ex_target,
                    "target": ex_target,
                    "end_ms": end_ms,
                    "max_pages": pages,
                }
                tasks[f"oi_bf_{ex}"] = (
                    lambda ex=ex, n=need_bf, e=end_ms, p=pages, s=ex_target: (
                        self._service.get_oi_history(
                            ex,
                            clean,
                            tf,
                            n,
                            int(s),
                            now,
                            okx_inst_id=okx_inst_id,
                            end_ms=int(e),
                            max_pages=p,
                            cancel_check=self._cancel_probe,
                        )
                    )
                )
        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                continue
            tasks[f"live_{ex}"] = lambda ex=ex: self._service.get_live_oi(
                ex,
                clean,
                okx_inst_id=okx_inst_id,
                cancel_check=self._cancel_probe,
            )
        results, errors = self._run_parallel(tasks)
        self._cancel_probe()

        # ---------- SPOT ----------
        spot_frame: pd.DataFrame | None = (
            spot_cached.copy() if not spot_cached.empty else None
        )
        spot_symbol = spot_symbol_cached
        spot_result = results.get("spot")
        if isinstance(spot_result, SpotKlinesResult):
            if spot_result.spot_symbol:
                spot_symbol = spot_result.spot_symbol
            if spot_result.frame is not None and not spot_result.frame.empty:
                if store is not None:
                    store.upsert_klines(
                        tf, "spot", spot_result.frame, now_ms=now, step_ms=step_ms
                    )
                    if spot_result.spot_symbol:
                        store.set_spot_symbol(spot_result.spot_symbol)
                spot_frame = self._merge_frame(spot_frame, spot_result.frame)
            elif spot_result.error:
                add_warning(
                    warnings,
                    f"Binance Spot: спот-дельта недоступна ({spot_result.error})",
                )
        elif "spot" in errors:
            add_warning(
                warnings,
                f"Binance Spot: спот-дельта недоступна ({errors['spot']})",
            )
        spot_ok = bool(spot_frame is not None and not spot_frame.empty)
        if spot_symbol and spot_symbol != clean:
            log.info(
                "CVD & OI Flow: для %s используется спотовый тикер %s",
                clean,
                spot_symbol,
                extra={"tool": "CVD & OI Flow"},
            )

        # ---------- FUNDING ----------
        funding_series = funding_cached
        for task_name in ("funding", "funding_head"):
            patch = results.get(task_name)
            if isinstance(patch, pd.Series) and not patch.empty:
                if store is not None:
                    store.upsert_funding(patch)
                funding_series = self._merge_series(funding_series, patch)
            elif task_name in errors:
                label = "Funding" if task_name == "funding" else "Funding head"
                add_warning(warnings, f"{label}: {errors[task_name]}")
        # ---------- OI ----------
        oi_by_exchange: dict[str, pd.Series] = dict(
            cached.oi_by_exchange if cached is not None else {}
        )
        oi_usd_by_exchange: dict[str, pd.Series] = dict(
            cached.oi_usd_by_exchange if cached is not None else {}
        )
        oi_available: dict[str, bool] = {}
        oi_limited_before: dict[str, int | None] = {}
        live_oi_by_exchange: dict[str, float | None] = {}
        live_oi_usd_by_exchange: dict[str, float | None] = {}
        if params.use_okx and okx_inst_id is None:
            add_warning(
                warnings,
                f"OKX OI: тикер {clean} не поддерживается (нужен *USDT)",
            )

        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                oi_available[ex] = False
                oi_limited_before[ex] = None
                live_oi_by_exchange[ex] = None
                live_oi_usd_by_exchange[ex] = None
                continue
            common_kwargs: dict[str, object] = {
                "ex": ex,
                "oi_by_exchange": oi_by_exchange,
                "oi_usd_by_exchange": oi_usd_by_exchange,
                "oi_available": oi_available,
                "oi_limited_before": oi_limited_before,
                "store": store,
                "tf": tf,
                "step_ms": step_ms,
                "now": now,
                "history_start": history_start,
                "warnings": warnings,
            }
            for key, is_backfill in (
                (f"oi_{ex}", False),
                (f"oi_bf_{ex}", True),
            ):
                plan = oi_plans.get(key)
                if plan is None:
                    continue
                self._apply_oi_result(
                    key,
                    plan=plan,
                    result=results.get(key),
                    error=errors.get(key),
                    is_backfill=is_backfill,
                    **common_kwargs,
                )
            live_value = results.get(f"live_{ex}")
            if isinstance(live_value, LiveOIValue):
                live_oi_by_exchange[ex] = live_value.value
                live_oi_usd_by_exchange[ex] = live_value.usd_value
            else:
                live_oi_by_exchange.setdefault(ex, None)
                live_oi_usd_by_exchange.setdefault(ex, None)
            if f"live_{ex}" in errors:
                add_warning(
                    warnings,
                    f"Live OI {EXCHANGE_LABELS.get(ex, ex)}: {errors[f'live_{ex}']}",
                )
            if ex not in oi_available:
                oi_available[ex] = False
                oi_limited_before.setdefault(ex, None)
        # ---------- PREMIUM ----------
        premium = results.get("premium")
        if not isinstance(premium, PremiumIndex):
            premium = cached.premium if cached is not None else None
        if "premium" in errors:
            add_warning(warnings, f"premiumIndex: {errors['premium']}")
        # ---------- PREMIUM KLINES (BASIS / PREMIUM %) ----------
        premium_klines = cached.premium_klines if cached is not None else None
        premium_patch = results.get("premium_klines")
        if isinstance(premium_patch, pd.DataFrame) and not premium_patch.empty:
            if store is not None:
                store.upsert_premium_klines(tf, premium_patch, now_ms=now)
            premium_klines = self._merge_frame(premium_klines, premium_patch)
        elif "premium_klines" in errors:
            add_warning(
                warnings, f"premiumIndexKlines: {errors['premium_klines']}"
            )
        else:
            add_warning(
                warnings,
                "premiumIndexKlines: пустой ответ (Basis недоступен)",
            )

        cache_info: dict[str, object] = {
            "enabled": store is not None,
            "history_bars": history_bars,
            "has_cache": bool(cached is not None),
            "anchor_open_ms": int(fut.index[0]),
        }
        return DashboardRaw(
            symbol=clean,
            timeframe=tf,
            step_ms=step_ms,
            fut_klines=fut,
            spot_klines=spot_frame if spot_ok else None,
            spot_available=spot_ok,
            spot_symbol=spot_symbol,
            oi_by_exchange=oi_by_exchange,
            oi_available=oi_available,
            oi_limited_before_ms=oi_limited_before,
            live_oi_by_exchange=live_oi_by_exchange,
            funding_series=funding_series,
            premium=premium,
            enabled_exchanges=enabled,
            warnings=list(warnings),
            fetched_at_ms=now,
            oi_usd_by_exchange=oi_usd_by_exchange,
            live_oi_usd_by_exchange=live_oi_usd_by_exchange,
            premium_klines=premium_klines,
            anchor_open_ms=int(fut.index[0]),
            cache_info=cache_info,
        )

    # -------------------- LIVE --------------------

    def fetch_live(
        self, cached: DashboardRaw, params: DashboardParams
    ) -> DashboardRaw:
        """Лёгкое обновление: патчи свечей/OI/funding с записью в кэш."""
        clean = cached.symbol
        tf = cached.timeframe
        step_ms = int(cached.step_ms)
        now = now_ms()
        self._warnings = []
        warnings = self._warnings
        for warning in cached.warnings:
            add_warning(warnings, str(warning))
        enabled = cached.enabled_exchanges
        okx_inst_id = to_okx_swap_inst_id(clean)
        store = self._get_store(clean)

        tasks: dict[str, Callable[[], object]] = {
            "fut_patch": lambda: self._service.get_klines_latest(
                "futures", clean, tf, 5, cancel_check=self._cancel_probe
            ),
            "premium": lambda: self._service.get_premium_index(
                clean, cancel_check=self._cancel_probe
            ),
            "premium_klines": lambda: self._service.get_premium_index_klines(
                clean, tf, 5, cancel_check=self._cancel_probe
            ),
        }
        if cached.spot_available and cached.spot_symbol:
            tasks["spot_patch"] = lambda: self._service.get_klines_latest(
                "spot",
                cached.spot_symbol or clean,
                tf,
                5,
                cancel_check=self._cancel_probe,
            )
        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                continue
            tasks[f"oi_{ex}"] = lambda ex=ex: self._service.get_oi_latest_full(
                ex,
                clean,
                tf,
                5,
                okx_inst_id=okx_inst_id,
                cancel_check=self._cancel_probe,
            )
            tasks[f"live_{ex}"] = lambda ex=ex: self._service.get_live_oi(
                ex,
                clean,
                okx_inst_id=okx_inst_id,
                cancel_check=self._cancel_probe,
            )

        # Funding: инкрементально от последнего события (НЕ с начала истории).
        funding_cached = cached.funding_series
        if funding_cached is not None and len(funding_cached) > 0:
            last_event = int(funding_cached.index[-1])
            overlap = max(2 * step_ms, FUNDING_OVERLAP_MIN_MS)
            funding_start = _floor_step(last_event - overlap, step_ms)
        else:
            earliest = (
                int(cached.fut_klines.index[0])
                if cached.fut_klines is not None and not cached.fut_klines.empty
                else now - step_ms * 100
            )
            funding_start = _floor_step(earliest - step_ms, step_ms)
        tasks["funding"] = lambda: self._service.get_funding_history(
            clean,
            funding_start,
            now + step_ms,
            cancel_check=self._cancel_probe,
        )

        results, errors = self._run_parallel(tasks)
        self._cancel_probe()

        fut_patch = results.get("fut_patch")
        if not isinstance(fut_patch, pd.DataFrame):
            fut_patch = pd.DataFrame()
        if "fut_patch" in errors:
            add_warning(warnings, f"Live klines Binance: {errors['fut_patch']}")
        if fut_patch.empty:
            last_closed = _last_closed_open(cached.fut_klines, step_ms, now)
            if last_closed is None or (now - last_closed) > 2 * step_ms:
                fresh = self.fetch_full(clean, params)
                add_warning(fresh.warnings, "Live: устаревший кэш — полная загрузка")
                return fresh
        elif self._has_time_gap(cached.fut_klines, fut_patch, step_ms, now):
            fresh = self.fetch_full(clean, params)
            add_warning(fresh.warnings, "Live: разрыв сетки — полная загрузка")
            return fresh
        fut = self._merge_frame(cached.fut_klines, fut_patch)
        if store is not None and not fut_patch.empty:
            store.upsert_klines(tf, "futures", fut_patch, now_ms=now, step_ms=step_ms)

        spot = cached.spot_klines
        spot_patch = results.get("spot_patch")
        if isinstance(spot_patch, pd.DataFrame) and not spot_patch.empty:
            if cached.spot_klines is not None and self._has_time_gap(
                cached.spot_klines, spot_patch, step_ms, now
            ):
                fresh = self.fetch_full(clean, params)
                add_warning(fresh.warnings, "Live: разрыв спота — полная загрузка")
                return fresh
            spot = self._merge_frame(cached.spot_klines, spot_patch)
            if store is not None:
                store.upsert_klines(
                    tf, "spot", spot_patch, now_ms=now, step_ms=step_ms
                )
        elif "spot_patch" in errors:
            add_warning(warnings, f"Live spot klines: {errors['spot_patch']}")
        oi_by_exchange = dict(cached.oi_by_exchange)
        oi_usd_by_exchange = dict(cached.oi_usd_by_exchange)
        oi_available = dict(cached.oi_available)
        live_oi = dict(cached.live_oi_by_exchange)
        live_oi_usd = dict(cached.live_oi_usd_by_exchange)
        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                continue
            oi_result = results.get(f"oi_{ex}")
            if isinstance(oi_result, OIHistoryResult) and oi_result.available:
                coin = oi_result.series
                usd = oi_result.usd_series
                if store is not None:
                    store.upsert_oi(
                        tf, ex, coin, usd, step_ms=step_ms, now_ms=now
                    )
                oi_by_exchange[ex] = self._merge_series(
                    oi_by_exchange.get(ex), coin
                )
                if usd is not None and not usd.empty:
                    oi_usd_by_exchange[ex] = self._merge_series(
                        oi_usd_by_exchange.get(ex), usd
                    )
                oi_available[ex] = True
            elif f"oi_{ex}" in errors:
                add_warning(
                    warnings,
                    f"Live OI {EXCHANGE_LABELS.get(ex, ex)}: {errors[f'oi_{ex}']}",
                )
            live_value = results.get(f"live_{ex}")
            if isinstance(live_value, LiveOIValue):
                live_oi[ex] = live_value.value
                live_oi_usd[ex] = live_value.usd_value
            elif f"live_{ex}" in errors:
                add_warning(
                    warnings,
                    f"Live OI {EXCHANGE_LABELS.get(ex, ex)}: {errors[f'live_{ex}']}",
                )

        funding_patch = results.get("funding")
        funding_series = cached.funding_series
        if isinstance(funding_patch, pd.Series) and not funding_patch.empty:
            if store is not None:
                store.upsert_funding(funding_patch)
            funding_series = self._merge_series(funding_series, funding_patch)
        elif "funding" in errors:
            add_warning(warnings, f"Live funding: {errors['funding']}")

        premium = results.get("premium")
        if not isinstance(premium, PremiumIndex):
            premium = cached.premium
        if "premium" in errors:
            add_warning(warnings, f"Live premiumIndex: {errors['premium']}")
        premium_klines = cached.premium_klines
        premium_patch = results.get("premium_klines")
        if isinstance(premium_patch, pd.DataFrame) and not premium_patch.empty:
            if store is not None:
                store.upsert_premium_klines(tf, premium_patch, now_ms=now)
            premium_klines = self._merge_frame(premium_klines, premium_patch)
        elif "premium_klines" in errors:
            add_warning(
                warnings, f"Live premiumIndexKlines: {errors['premium_klines']}"
            )
        else:
            add_warning(warnings, "Live premiumIndexKlines: пустой ответ")

        anchor = (
            cached.anchor_open_ms
            if cached.anchor_open_ms is not None
            else (int(fut.index[0]) if fut is not None and not fut.empty else None)
        )
        cache_info = dict(cached.cache_info)
        cache_info["last_live_ms"] = now
        return DashboardRaw(
            symbol=clean,
            timeframe=tf,
            step_ms=step_ms,
            fut_klines=fut,
            spot_klines=spot,
            spot_available=cached.spot_available,
            spot_symbol=cached.spot_symbol,
            oi_by_exchange=oi_by_exchange,
            oi_available=oi_available,
            oi_limited_before_ms=dict(cached.oi_limited_before_ms),
            live_oi_by_exchange=live_oi,
            funding_series=funding_series,
            premium=premium,
            enabled_exchanges=cached.enabled_exchanges,
            warnings=list(warnings),
            fetched_at_ms=now,
            oi_usd_by_exchange=oi_usd_by_exchange,
            live_oi_usd_by_exchange=live_oi_usd,
            premium_klines=premium_klines,
            anchor_open_ms=anchor,
            cache_info=cache_info,
        )










