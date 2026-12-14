"""TTL-кэш с дедупликацией одновременных одинаковых запросов."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from app.services.market_data.api_models import MarketDataCancelled

CancelCheck = Callable[[], object] | None


@dataclass
class _Flight:
    """Один выполняющийся запрос, к которому могут присоединиться потоки."""

    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


class TTLCache:
    """Потокобезопасный TTL-кэш с ограничением размера и single-flight.

    Значения не копируются: вызывающая сторона обязана не мутировать
    полученные DataFrame/Series на месте.
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._inflight: dict[tuple[Any, ...], _Flight] = {}

    @staticmethod
    def _check_cancel(cancel_check: CancelCheck) -> None:
        if cancel_check is None:
            return
        # Callback может либо вернуть True, либо сразу бросить своё исключение
        # (например, RegimeFetchCancelled в OI Regime).
        if cancel_check():
            raise MarketDataCancelled("Загрузка рыночных данных отменена")

    def _get_locked(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key, None)
            return False, None
        return True, value

    def _set_locked(self, key: tuple[Any, ...], value: Any, ttl_sec: float) -> None:
        if len(self._entries) >= self._max_entries and key not in self._entries:
            # Простейшее LRU-подобное вытеснение: удаляем самый старый по сроку.
            oldest = min(self._entries, key=lambda k: self._entries[k][0])
            self._entries.pop(oldest, None)
        self._entries[key] = (time.monotonic() + max(0.1, float(ttl_sec)), value)

    def get_or_compute(
        self,
        key: tuple[Any, ...],
        ttl_sec: float,
        loader: Callable[[], Any],
        *,
        cancel_check: CancelCheck = None,
    ) -> Any:
        """Возвращает значение из кэша или вычисляет его ровно один раз."""
        self._check_cancel(cancel_check)

        with self._lock:
            found, value = self._get_locked(key)
            if found:
                return value
            flight = self._inflight.get(key)
            leader = flight is None
            if flight is None:
                flight = _Flight()
                self._inflight[key] = flight

        if not leader:
            # Присоединяемся к уже выполняющемуся запросу.
            while not flight.event.wait(0.05):
                self._check_cancel(cancel_check)
            if flight.error is not None:
                raise flight.error
            return flight.result

        try:
            self._check_cancel(cancel_check)
            result = loader()
            self._check_cancel(cancel_check)
        except BaseException as exc:  # noqa: BLE001 - ошибку нужно передать ожидающим
            with self._lock:
                flight.error = exc
                self._inflight.pop(key, None)
            flight.event.set()
            raise

        with self._lock:
            self._set_locked(key, result, ttl_sec)
            flight.result = result
            self._inflight.pop(key, None)
        flight.event.set()
        return result

    def invalidate(self, key: tuple[Any, ...]) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
