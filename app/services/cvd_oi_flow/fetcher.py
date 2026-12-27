"""Загрузка данных CVD & OI Flow через общий MarketDataService (без Qt)."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import pandas as pd

from app.services.cvd_oi_flow.models import (
    DashboardFetchCancelled,
    DashboardFetchError,
    DashboardParams,
    DashboardRaw,
)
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
    EXCHANGE_LABELS,
    SECONDARY_EXCHANGES,
    TIMEFRAMES,
    add_warning,
    now_ms,
    timeframe_config,
    to_okx_swap_inst_id,
)

log = logging.getLogger(__name__)


class DashboardFetcher:
    """Полная и лёгкая Live-загрузка всех источников инструмента."""

    def __init__(
        self,
        service: MarketDataService | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        self._service = service or get_market_data_service()
        self._cancel_check = cancel_check

    def _cancel_probe(self) -> bool:
        if self._cancel_check is not None and self._cancel_check():
            raise DashboardFetchCancelled("Загрузка CVD & OI Flow отменена")
        return False

    def close(self) -> None:
        """Общий сервис не закрываем: им пользуются другие инструменты."""

    # -------------------- СЛУЖЕБНОЕ --------------------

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
        cached_klines: pd.DataFrame,
        patch: pd.DataFrame,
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

    # -------------------- FULL --------------------

    def fetch_full(self, symbol: str, params: DashboardParams) -> DashboardRaw:
        """Полная загрузка свечей, OI, funding и live-значений."""
        clean = str(symbol).strip().upper()
        if not clean:
            raise DashboardFetchError("Не задан тикер для CVD & OI Flow")
        tf = str(params.timeframe).strip().lower()
        if tf not in TIMEFRAMES:
            tf = "1h"
        cfg = timeframe_config(tf)
        step_ms = int(cfg["step_ms"])
        now = now_ms()
        bars_needed = max(1, int(params.visible_bars)) + 10
        enabled: tuple[str, ...] = ("binance",)
        if params.use_bybit:
            enabled += ("bybit",)
        if params.use_okx:
            enabled += ("okx",)
        okx_inst_id = to_okx_swap_inst_id(clean)
        warnings: list[str] = []

        try:
            fut = self._service.get_klines_latest(
                "futures",
                clean,
                tf,
                min(1500, bars_needed + 2),
                cancel_check=self._cancel_probe,
            )
        except DashboardFetchCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - мастер-сетка обязательна
            raise DashboardFetchError(f"Binance Futures klines: {exc}") from exc
        if fut is None or fut.empty:
            raise DashboardFetchError(
                f"Binance Futures не вернул свечи для {clean} ({tf})"
            )

        closed = fut.loc[fut.index + step_ms <= now]
        if not closed.empty:
            desired_start = int(closed.index[-min(len(closed), bars_needed)])
        else:
            desired_start = int(fut.index[0])
        desired_start = max(desired_start, now - BINANCE_OI_MAX_AGE_MS + step_ms)
        need_points = bars_needed + 20

        tasks: dict[str, Callable[[], object]] = {
            "spot": lambda: self._service.get_spot_klines(
                clean,
                tf,
                min(1000, bars_needed + 2),
                cancel_check=self._cancel_probe,
            ),
            "funding": lambda: self._service.get_funding_history(
                clean,
                desired_start - step_ms,
                now + step_ms,
                cancel_check=self._cancel_probe,
            ),
            "premium": lambda: self._service.get_premium_index(
                clean, cancel_check=self._cancel_probe
            ),
        }
        for ex in enabled:
            if ex == "okx" and okx_inst_id is None:
                continue
            tasks[f"oi_{ex}"] = (
                lambda ex=ex: self._service.get_oi_history(
                    ex,
                    clean,
                    tf,
                    need_points,
                    desired_start,
                    now,
                    okx_inst_id=okx_inst_id,
                    cancel_check=self._cancel_probe,
                )
            )
            tasks[f"live_{ex}"] = (
                lambda ex=ex: self._service.get_live_oi(
                    ex,
                    clean,
                    okx_inst_id=okx_inst_id,
                    cancel_check=self._cancel_probe,
                )
            )

        results, errors = self._run_parallel(tasks)
        self._cancel_probe()


        # ---------- Spot ----------
        spot_frame: pd.DataFrame | None = None
        spot_symbol: str | None = None
        spot_ok = False
        spot_result = results.get("spot")
        if isinstance(spot_result, SpotKlinesResult):
            if spot_result.frame is not None and not spot_result.frame.empty:
                spot_frame = spot_result.frame
                spot_symbol = spot_result.spot_symbol
                spot_ok = True
            else:
                add_warning(
                    warnings,
                    f"Binance Spot: спот-дельта недоступна "
                    f"({spot_result.error or 'пустой ответ'})",
                )
        elif "spot" in errors:
            add_warning(
                warnings,
                f"Binance Spot: спот-дельта недоступна ({errors['spot']})",
            )
        if spot_symbol and spot_symbol != clean:
            log.info(
                "CVD & OI Flow: для %s используется спотовый тикер %s",
                clean,
                spot_symbol,
                extra={"tool": "CVD & OI Flow"},
            )

        # ---------- OI ----------
        oi_by_exchange: dict[str, pd.Series] = {}
        oi_available: dict[str, bool] = {}
        oi_limited_before: dict[str, int | None] = {}
        live_oi_by_exchange: dict[str, float | None] = {}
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
                continue
            oi_result = results.get(f"oi_{ex}")
            if isinstance(oi_result, OIHistoryResult) and oi_result.available:
                oi_by_exchange[ex] = oi_result.series
                oi_available[ex] = True
                oi_limited_before[ex] = oi_result.limited_before_ms
            else:
                oi_available[ex] = False
                oi_limited_before[ex] = None
                reason: object = errors.get(f"oi_{ex}")
                if isinstance(oi_result, OIHistoryResult) and oi_result.error:
                    reason = oi_result.error
                add_warning(
                    warnings,
                    f"{EXCHANGE_LABELS.get(ex, ex)} OI недоступен"
                    + (f": {reason}" if reason else ""),
                )
            live_value = results.get(f"live_{ex}")
            live_oi_by_exchange[ex] = (
                live_value.value if isinstance(live_value, LiveOIValue) else None
            )

        # ---------- Funding / Premium ----------
        funding_series = results.get("funding")
        if not isinstance(funding_series, pd.Series) or funding_series.empty:
            funding_series = None
        premium = results.get("premium")
        if not isinstance(premium, PremiumIndex):
            premium = None
        if "funding" in errors or "premium" in errors:
            log.warning(
                "Funding/premium недоступны для %s (%s): %s",
                clean,
                tf,
                errors,
                extra={"tool": "CVD & OI Flow"},
            )

        return DashboardRaw(
            symbol=clean,
            timeframe=tf,
            step_ms=step_ms,
            fut_klines=fut,
            spot_klines=spot_frame,
            spot_available=spot_ok,
            spot_symbol=spot_symbol,
            oi_by_exchange=oi_by_exchange,
            oi_available=oi_available,
            oi_limited_before_ms=oi_limited_before,
            live_oi_by_exchange=live_oi_by_exchange,
            funding_series=funding_series,
            premium=premium,
            enabled_exchanges=enabled,
            warnings=warnings,
            fetched_at_ms=now,
        )



    # -------------------- LIVE --------------------

    def fetch_live(
        self, cached: DashboardRaw, params: DashboardParams
    ) -> DashboardRaw:
        """Лёгкое обновление: патчи свечей/OI/funding без обрезки истории."""
        clean = cached.symbol
        tf = cached.timeframe
        step_ms = cached.step_ms
        now = now_ms()
        warnings = list(cached.warnings)
        okx_inst_id = to_okx_swap_inst_id(clean)

        tasks: dict[str, Callable[[], object]] = {
            "fut_patch": lambda: self._service.get_klines_latest(
                "futures", clean, tf, 3, cancel_check=self._cancel_probe
            ),
            "premium": lambda: self._service.get_premium_index(
                clean, cancel_check=self._cancel_probe
            ),
        }
        if cached.spot_available and cached.spot_symbol:
            tasks["spot_patch"] = lambda: self._service.get_klines_latest(
                "spot",
                cached.spot_symbol or clean,
                tf,
                3,
                cancel_check=self._cancel_probe,
            )
        for ex in cached.enabled_exchanges:
            if ex == "okx" and okx_inst_id is None:
                continue
            tasks[f"oi_{ex}"] = lambda ex=ex: self._service.get_oi_latest(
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

        if not cached.fut_klines.empty:
            funding_start = int(cached.fut_klines.index[0])
        else:
            funding_start = now - step_ms * 100
        if cached.funding_series is not None and not cached.funding_series.empty:
            funding_start = min(funding_start, int(cached.funding_series.index[0]))
        tasks["funding"] = lambda: self._service.get_funding_history(
            clean,
            funding_start - step_ms,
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
        if not fut_patch.empty and self._has_time_gap(
            cached.fut_klines, fut_patch, step_ms, now
        ):
            fresh = self.fetch_full(clean, params)
            add_warning(fresh.warnings, "Live: разрыв сетки — полная загрузка")
            return fresh
        fut = self._merge_frame(cached.fut_klines, fut_patch)

        spot = cached.spot_klines
        spot_patch = results.get("spot_patch")
        if isinstance(spot_patch, pd.DataFrame) and not spot_patch.empty:
            spot = self._merge_frame(spot, spot_patch)
        elif "spot_patch" in errors:
            add_warning(warnings, f"Live spot klines: {errors['spot_patch']}")

        oi_by_exchange = dict(cached.oi_by_exchange)
        oi_available = dict(cached.oi_available)
        live_oi = dict(cached.live_oi_by_exchange)
        for ex in cached.enabled_exchanges:
            if ex == "okx" and okx_inst_id is None:
                continue
            patch = results.get(f"oi_{ex}")
            if isinstance(patch, pd.Series) and not patch.empty:
                oi_by_exchange[ex] = self._merge_series(
                    oi_by_exchange.get(ex), patch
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
            elif f"live_{ex}" in errors:
                add_warning(
                    warnings,
                    f"Live OI {EXCHANGE_LABELS.get(ex, ex)}: {errors[f'live_{ex}']}",
                )

        funding_patch = results.get("funding")
        funding_series = cached.funding_series
        if isinstance(funding_patch, pd.Series) and not funding_patch.empty:
            funding_series = self._merge_series(funding_series, funding_patch)
        elif "funding" in errors:
            add_warning(warnings, f"Live funding: {errors['funding']}")

        premium = results.get("premium")
        if not isinstance(premium, PremiumIndex):
            premium = cached.premium
        if "premium" in errors:
            add_warning(warnings, f"Live premiumIndex: {errors['premium']}")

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
            warnings=warnings,
            fetched_at_ms=now,
        )
