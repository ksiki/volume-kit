"""Read-фасад над SQLite-архивом OI & Delta Regime для алертов и бэктеста.

Модуль не зависит от PySide6 и UI: это точка подключения для будущих
сервисов (алерты, бэктестер, CLI-отчёты). Фасад намеренно узкий:

* ``read_bars(symbol, tf, since_ms=None, limit=None)`` — бары из архива;
* ``get_oi_coverage(symbol, tf)`` — покрытие OI-архива;
* ``get_latest_setups(symbol, tf, limit=...)`` — свежие сетапы по убыванию времени.

Любая реализация (``OiStore``, in-memory заглушка в тестах) может быть
подставлена вместо ``OiStoreRepository`` благодаря протоколу ``BarsRepository``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

import pandas as pd

from app.services.store.oi_store import OiStore, get_oi_store


@runtime_checkable
class BarsRepository(Protocol):
    """Минимальный read-интерфейс архива для сервисов без UI."""

    def read_bars(
        self,
        symbol: str,
        tf: str,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame: ...

    def get_oi_coverage(
        self, symbol: str, tf: str
    ) -> tuple[int | None, int | None, int, int]: ...

    def get_latest_setups(
        self,
        symbol: str,
        tf: str,
        limit: int = 50,
        params_hash: str | None = None,
    ) -> pd.DataFrame: ...


class OiStoreRepository:
    """Реализация ``BarsRepository`` поверх :class:`app.services.store.oi_store.OiStore`."""

    def __init__(self, store: OiStore | None = None) -> None:
        self._store = store if store is not None else get_oi_store()

    @property
    def store(self) -> OiStore:
        return self._store

    @property
    def path(self) -> Path:
        return self._store.path

    def read_bars(
        self,
        symbol: str,
        tf: str,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Читает бары (symbol, tf) по возрастанию времени."""
        return self._store.read_bars(symbol, tf, since_ms=since_ms, limit=limit)

    def get_oi_coverage(
        self, symbol: str, tf: str
    ) -> tuple[int | None, int | None, int, int]:
        """Покрытие OI-архива: (first_ts, last_ts, oi_bars, total_bars)."""
        return self._store.get_oi_coverage(symbol, tf)

    def get_latest_setups(
        self,
        symbol: str,
        tf: str,
        limit: int = 50,
        params_hash: str | None = None,
    ) -> pd.DataFrame:
        """Последние сетапы (по убыванию anchor_time_ms)."""
        return self._store.read_latest_setups(
            symbol, tf, params_hash=params_hash, limit=limit
        )


def open_repository(path: Path | str | None = None) -> OiStoreRepository:
    """Открывает репозиторий по явному пути (для тестов/CLI) или общий синглтон."""
    store = OiStore(path) if path is not None else get_oi_store()
    return OiStoreRepository(store)


def get_bars_repository() -> OiStoreRepository:
    """Процесс-синглтон репозитория поверх общего SQLite-хранилища."""
    global _default_repository
    if _default_repository is None:
        _default_repository = OiStoreRepository()
    return _default_repository


_default_repository: OiStoreRepository | None = None
