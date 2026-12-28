"""Фоновый поток загрузки и расчёта CVD & OI Flow."""

import logging
import threading

from PySide6.QtCore import QObject, QThread, Signal

from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.fetcher import DashboardFetcher
from app.services.cvd_oi_flow.models import (
    DashboardFetchCancelled,
    DashboardParams,
    DashboardRaw,
)

log = logging.getLogger(__name__)


class CvdOiFlowWorker(QThread):
    """Один цикл загрузки: полный снимок или лёгкое Live-обновление."""

    stage_changed = Signal(str)
    cached_ready = Signal(object, object)  # bundle, raw (снимок из кэша до сети)
    finished_ok = Signal(str, object, object)  # mode, bundle, raw
    failed = Signal(str, str)  # mode, error

    def __init__(
        self,
        symbol: str,
        params: DashboardParams,
        mode: str = "full",
        cached_raw: DashboardRaw | None = None,
        parent: QObject | None = None,
        use_cache: bool = True,
    ) -> None:
        super().__init__(parent)
        self._symbol = str(symbol).strip().upper()
        self._params = params
        self._mode = "live" if mode == "live" else "full"
        self._cached_raw = cached_raw
        self._use_cache = bool(use_cache)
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

    def run(self) -> None:
        fetcher = DashboardFetcher(
            cancel_check=self._is_cancelled,
            progress_cb=self._stage,
            use_cache=self._use_cache,
        )
        try:
            if self._mode == "live" and self._cached_raw is not None:
                self._stage("Загрузка данных Binance / OI / funding...")
                raw = fetcher.fetch_live(self._cached_raw, self._params)
            else:
                cached_raw = self._cached_raw
                if (
                    cached_raw is None
                    and self._use_cache
                    and not self._is_cancelled()
                ):
                    try:
                        cached_raw = fetcher.load_cached(self._symbol, self._params)
                    except Exception:  # снимок из кэша не критичен
                        log.exception(
                            "Не удалось прочитать кэш CVD & OI Flow",
                            extra={"tool": "CVD & OI Flow"},
                        )
                        cached_raw = None
                if cached_raw is not None and not self._is_cancelled():
                    cached_bundle = None
                    try:
                        cached_bundle = build_dashboard_bundle(
                            cached_raw, self._params, include_bars=False
                        )
                    except Exception:
                        log.exception(
                            "Не удалось собрать bundle из кэша CVD & OI Flow",
                            extra={"tool": "CVD & OI Flow"},
                        )
                    if cached_bundle is not None:
                        self.cached_ready.emit(cached_bundle, cached_raw)
                self._stage("Загрузка данных Binance / OI / funding...")
                raw = fetcher.fetch_full(
                    self._symbol, self._params, cached=cached_raw
                )
            if self._is_cancelled():
                return

            self._stage("Расчёт CVD и OI...")
            bundle = build_dashboard_bundle(
                raw, self._params, include_bars=False
            )
            if self._is_cancelled():
                return
            self.finished_ok.emit(self._mode, bundle, raw)
        except DashboardFetchCancelled:
            log.info(
                "Загрузка CVD & OI Flow (%s) отменена",
                self._mode,
                extra={"tool": "CVD & OI Flow"},
            )
        except Exception as exc:
            log.exception(
                "Ошибка CVD & OI Flow (%s): %s",
                self._mode,
                exc,
                extra={"tool": "CVD & OI Flow"},
            )
            if not self._is_cancelled():
                self.failed.emit(self._mode, str(exc))
        finally:
            # Закрываем SQLite-соединение именно этого (рабочего) потока.
            fetcher.close()
