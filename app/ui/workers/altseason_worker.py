"""Фоновый поток загрузки и расчёта Altseason Detector."""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, QThread, Signal

from app.services.altseason.engine import build_altseason_bundle
from app.services.altseason.fetcher import AltseasonFetcher
from app.services.altseason.models import (
    AltseasonFetchCancelled,
    AltseasonParams,
)

log = logging.getLogger(__name__)


class AltseasonWorker(QThread):
    """Один цикл загрузки: кэш-снимок -> сетевой синк -> расчёт."""

    stage_changed = Signal(str)
    cached_ready = Signal(object, object)       # bundle, raw (снимок из кэша)
    finished_ok = Signal(str, object, object)   # mode, bundle, raw
    failed = Signal(str, str)                   # mode, error

    def __init__(
        self,
        params: AltseasonParams,
        mode: str = "full",
        cached_raw: object | None = None,
        parent: QObject | None = None,
        use_cache: bool = True,
    ) -> None:
        super().__init__(parent)
        self._params = params
        self._mode = str(mode or "full")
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
        fetcher = AltseasonFetcher(
            cancel_check=self._is_cancelled,
            progress_cb=self._stage,
            use_cache=self._use_cache,
        )
        try:
            cached_raw = self._cached_raw
            if (
                cached_raw is None
                and self._use_cache
                and not self._is_cancelled()
            ):
                try:
                    cached_raw = fetcher.load_cached(self._params)
                except Exception:  # снимок из кэша не критичен
                    log.exception(
                        "Не удалось прочитать кэш Altseason",
                        extra={"tool": "Altseason"},
                    )
                    cached_raw = None
            if cached_raw is not None and not self._is_cancelled():
                cached_bundle = None
                try:
                    cached_bundle = build_altseason_bundle(
                        cached_raw, self._params
                    )
                except Exception:
                    log.exception(
                        "Не удалось собрать bundle из кэша Altseason",
                        extra={"tool": "Altseason"},
                    )
                if cached_bundle is not None:
                    self.cached_ready.emit(cached_bundle, cached_raw)
            raw = fetcher.fetch_full(self._params, cached=cached_raw)
            if self._is_cancelled():
                return
            self._stage("Расчёт индекса альтсезона...")
            bundle = build_altseason_bundle(raw, self._params)
            if self._is_cancelled():
                return
            self.finished_ok.emit(self._mode, bundle, raw)
        except AltseasonFetchCancelled:
            log.info(
                "Загрузка Altseason (%s) отменена",
                self._mode,
                extra={"tool": "Altseason"},
            )
        except Exception as exc:
            log.exception(
                "Ошибка Altseason (%s)",
                self._mode,
                extra={"tool": "Altseason"},
            )
            del exc
            if not self._is_cancelled():
                self.failed.emit(self._mode, str(exc))
        finally:
            fetcher.close()
