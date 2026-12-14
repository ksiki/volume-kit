"""Фоновый поток загрузки и расчёта CVD & OI Flow."""

import logging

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
    finished_ok = Signal(str, object, object)  # mode, bundle, raw
    failed = Signal(str, str)  # mode, error

    def __init__(
        self,
        symbol: str,
        params: DashboardParams,
        mode: str = "full",
        cached_raw: DashboardRaw | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._symbol = str(symbol).strip().upper()
        self._params = params
        self._mode = "live" if mode == "live" else "full"
        self._cached_raw = cached_raw

    @property
    def mode(self) -> str:
        return self._mode

    def _stage(self, text: str) -> None:
        if not self.isInterruptionRequested():
            self.stage_changed.emit(text)

    def run(self) -> None:
        fetcher = DashboardFetcher(cancel_check=self.isInterruptionRequested)
        try:
            self._stage("Загрузка данных Binance / OI / funding...")
            if self._mode == "live" and self._cached_raw is not None:
                raw = fetcher.fetch_live(self._cached_raw, self._params)
            else:
                raw = fetcher.fetch_full(self._symbol, self._params)
            if self.isInterruptionRequested():
                return

            self._stage("Расчёт CVD и OI...")
            bundle = build_dashboard_bundle(raw, self._params)
            if self.isInterruptionRequested():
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
            if not self.isInterruptionRequested():
                self.failed.emit(self._mode, str(exc))
        finally:
            fetcher.close()
