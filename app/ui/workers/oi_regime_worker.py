"""Фоновый поток загрузки и расчёта OI & Delta Regime."""

import logging
import threading

from PySide6.QtCore import QObject, QThread, Signal

from app.services.market_data.api_utils import now_ms, timeframe_config
from app.services.oi_regime.archive import (
    analyze_archive,
    backfill_depth,
    build_store_aligned,
    get_analytics_cache,
    persist_setups,
    store_needs_backfill,
)
from app.services.oi_regime.engine import build_bundle
from app.services.oi_regime.fetcher import (
    OIRegimeFetcher,
    RawRegimeData,
    RegimeFetchCancelled,
    align_raw,
)
from app.services.oi_regime.models import RegimeParams
from app.services.store.oi_store import get_oi_store

log = logging.getLogger(__name__)


class OIRegimeWorker(QThread):
    """Один цикл загрузки: полный снимок или лёгкое Live-обновление."""

    stage_changed = Signal(str)
    finished_ok = Signal(str, object, object)  # mode, bundle, raw
    failed = Signal(str, str)  # mode, error

    def __init__(
        self,
        symbol: str,
        params: RegimeParams,
        mode: str = "full",
        cached_raw: RawRegimeData | None = None,
        parent: QObject | None = None,
        stats_filters: tuple[bool, bool, bool] = (False, False, False),
    ) -> None:
        super().__init__(parent)
        self._symbol = str(symbol).strip().upper()
        self._params = params
        self._mode = "live" if mode == "live" else "full"
        self._cached_raw = cached_raw
        self._stats_filters = (
            bool(stats_filters[0]) if len(stats_filters) > 0 else False,
            bool(stats_filters[1]) if len(stats_filters) > 1 else False,
            bool(stats_filters[2]) if len(stats_filters) > 2 else False,
        )
        self._cancel_event = threading.Event()

    @property
    def mode(self) -> str:
        return self._mode

    def cancel(self) -> None:
        """Мягкая отмена: выставляет cancel_event и просит Qt-поток прерваться."""
        self._cancel_event.set()
        self.requestInterruption()

    def _is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def _stage(self, text: str) -> None:
        if not self._is_cancelled():
            self.stage_changed.emit(text)

    def _store(self):
        """Хранилище SQLite; при недоступности — None (fallback без архива)."""
        try:
            return get_oi_store()
        except Exception:  # noqa: BLE001 - архив не должен блокировать загрузку
            log.warning("SQLite-архив OI Regime недоступен", exc_info=True)
            return None

    def run(self) -> None:
        fetcher = OIRegimeFetcher(cancel_check=self._is_cancelled)
        try:
            self._stage("Загрузка данных бирж...")
            store = self._store()
            tf = str(self._params.timeframe).strip().lower()
            step_ms = int(timeframe_config(tf)["step_ms"])
            is_live = self._mode == "live" and self._cached_raw is not None
            backfill = None
            if store is not None and not is_live:
                if store_needs_backfill(store, self._symbol, tf, step_ms, now_ms()):
                    backfill = backfill_depth(self._params, step_ms)

            if is_live:
                raw = fetcher.fetch_live(self._cached_raw, self._params, self._stage)
            else:
                raw = fetcher.fetch_full(
                    self._symbol, self._params, self._stage, backfill_depth=backfill
                )
            if self._is_cancelled():
                return

            if store is None:
                self._stage("Расчёт матрицы аномалий...")
                bundle = build_bundle(
                    raw,
                    self._params,
                    self._symbol,
                    stats_filters=self._stats_filters,
                )
                if self._is_cancelled():
                    return
                self.finished_ok.emit(self._mode, bundle, raw)
                return

            # ---- Запись свежих баров в SQLite-архив ----
            self._stage("Сохранение в архив…")
            if is_live:
                aligned = align_raw(raw, self._params)
                to_save = aligned.frame.tail(5)
            else:
                aligned = align_raw(
                    raw, self._params, closed_limit=max(len(raw.fut_klines) + 5, 1)
                )
                to_save = aligned.frame
            try:
                store.upsert_bars(self._symbol, tf, to_save)
            except Exception:  # noqa: BLE001 - не ломаем расчёт из-за записи
                log.warning("Не удалось сохранить бары OI Regime в SQLite", exc_info=True)

            live_row = None
            if "is_live" in aligned.frame.columns:
                live_mask = aligned.frame["is_live"].astype(bool)
                if bool(live_mask.any()):
                    live_row = aligned.frame.loc[live_mask]

            # ---- Статистика по всей накопленной базе SQLite ----
            self._stage("Расчёт статистики по архиву…")
            archive_aligned, coverage = build_store_aligned(
                store,
                self._symbol,
                tf,
                step_ms,
                active_exchanges=aligned.active_exchanges,
                warnings=aligned.warnings,
                live_row=live_row,
            )
            bundle, cache_hit = analyze_archive(
                archive_aligned,
                self._params,
                self._symbol,
                fetched_at_ms=raw.fetched_at_ms,
                step_ms=raw.step_ms,
                cache=get_analytics_cache(),
                coverage=coverage,
                stats_filters=self._stats_filters,
            )
            if not cache_hit:
                try:
                    # В SQLite-архив сетапов пишем сырую (нефильтрованную) статистику:
                    # UI-фильтры не должны менять содержимое архива.
                    persist_setups(
                        store,
                        self._symbol,
                        tf,
                        self._params,
                        bundle.setup_stats_raw or bundle.setup_stats,
                    )
                except Exception:  # noqa: BLE001
                    log.warning("Не удалось сохранить сетапы в SQLite", exc_info=True)
            log.info(
                "OI Regime %s %s (%s): баров с OI %d из %d, сетапов %d, кэш=%s",
                self._symbol,
                tf,
                self._mode,
                coverage.oi_bars,
                coverage.total_bars,
                len(bundle.setup_stats.rows),
                "hit" if cache_hit else "miss",
                extra={"tool": "OI Regime"},
            )
            if self._is_cancelled():
                return
            self.finished_ok.emit(self._mode, bundle, raw)
        except RegimeFetchCancelled:
            # Штатная отмена: выходим молча, без сигнала failed.
            log.info("Загрузка OI Regime (%s) отменена", self._mode, extra={"tool": "OI Regime"})
        except Exception as exc:
            log.exception(
                "Ошибка OI Regime (%s): %s", self._mode, exc,
                extra={"tool": "OI Regime"},
            )
            if not self._is_cancelled():
                self.failed.emit(self._mode, str(exc))
        finally:
            fetcher.close()
