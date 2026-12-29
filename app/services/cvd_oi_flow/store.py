"""Постоянный SQLite-кэш истории CVD & OI Flow (без зависимостей от Qt).

Хранит klines (futures/spot), OI по биржам (coin + USD), funding и premium-klines
в файле ``CACHE_DIR/cvd_oi_flow/<SYMBOL>.sqlite3``. Потокобезопасен: соединения
thread-local, запись под per-path блокировкой, WAL. Повреждение БД не роняет
инструмент: файл переименовывается в ``.corrupt-<ts>`` и создаётся заново.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.core.paths import CACHE_DIR
from app.services.market_data.api_utils import normalize_snapshots

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
# Версия логики OI-бэкфилла: при смене сбрасываем устаревший backfill_done
# у вторичных бирж (старая эвристика «короткого чанка» могла залипнуть навсегда).
OI_BACKFILL_LOGIC_VERSION = "2"
MAX_BARS_PER_SERIES = 20_000
MAX_FUNDING_EVENTS = 10_000

KLINE_VALUE_COLUMNS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "taker_buy",
    "taker_buy_quote",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS klines(
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    market TEXT NOT NULL CHECK(market IN ('futures','spot')),
    open_time_ms INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    quote_volume REAL NOT NULL,
    taker_buy REAL NOT NULL,
    taker_buy_quote REAL NOT NULL,
    is_closed INTEGER NOT NULL DEFAULT 1,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, timeframe, market, open_time_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS oi(
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    exchange TEXT NOT NULL CHECK(exchange IN ('binance','bybit','okx')),
    ts_ms INTEGER NOT NULL,
    oi_coin REAL NOT NULL,
    oi_usd REAL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, timeframe, exchange, ts_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS funding(
    symbol TEXT NOT NULL,
    funding_time_ms INTEGER NOT NULL,
    rate_pct REAL NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, funding_time_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS premium_klines(
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    open_time_ms INTEGER NOT NULL,
    basis_pct REAL NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, timeframe, open_time_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS sync_meta(
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    kind TEXT NOT NULL,
    first_ms INTEGER,
    last_ms INTEGER,
    backfill_cursor_ms INTEGER,
    backfill_done INTEGER NOT NULL DEFAULT 0,
    anchor_open_ms INTEGER,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, timeframe, kind)
) WITHOUT ROWID;
"""

_local = threading.local()
_quick_check_done: set[str] = set()
_quick_check_lock = threading.Lock()
_write_locks: dict[str, threading.RLock] = {}
_write_locks_guard = threading.Lock()


class _IncompatibleSchema(RuntimeError):
    """Версия схемы БД новее поддерживаемой."""


@dataclass(frozen=True)
class SyncMeta:
    """Состояние синхронизации одного ряда."""

    first_ms: int | None = None
    last_ms: int | None = None
    backfill_cursor_ms: int | None = None
    backfill_done: bool = False
    anchor_open_ms: int | None = None


def _connections_for_thread() -> dict[str, sqlite3.Connection]:
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = {}
        _local.conns = conns
    return conns


def close_thread_connection(db_path: Path | str | None = None) -> None:
    """Закрывает SQLite-соединения текущего потока (опционально только к одному файлу)."""
    conns = getattr(_local, "conns", None)
    if not conns:
        return
    if db_path is None:
        items = list(conns.items())
        conns.clear()
    else:
        key = str(Path(db_path).resolve())
        conn = conns.pop(key, None)
        items = [(key, conn)] if conn is not None else []
    for _key, conn in items:
        try:
            conn.close()
        except Exception:
            log.debug("Не удалось закрыть SQLite-соединение кэша", exc_info=True)


def _get_write_lock(key: str) -> threading.RLock:
    with _write_locks_guard:
        lock = _write_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _write_locks[key] = lock
        return lock


def _rename_db_files(db_path: Path, suffix: str) -> Path | None:
    """Переименовывает БД и её WAL/SHM-файлы; при блокировке пытается удалить."""
    if not db_path.exists():
        return None
    target: Path | None = db_path.with_name(f"{db_path.name}.{suffix}")
    try:
        os.replace(db_path, target)
    except OSError:
        try:
            db_path.unlink()
            target = None
        except OSError:
            return None
    for ext in ("-wal", "-shm"):
        side = Path(str(db_path) + ext)
        if not side.exists():
            continue
        try:
            if target is not None:
                os.replace(side, Path(str(target) + ext))
            else:
                side.unlink()
        except OSError:
            pass
    return target


class CvdOiStore:
    """SQLite-хранилище истории одного символа."""

    def __init__(
        self,
        symbol: str,
        *,
        cache_dir: Path | None = None,
        max_bars: int = MAX_BARS_PER_SERIES,
        max_funding: int = MAX_FUNDING_EVENTS,
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        clean = str(symbol).strip().upper()
        if not clean:
            raise ValueError("Не задан тикер для кэша CVD & OI Flow")
        self._symbol = clean
        root = Path(cache_dir) if cache_dir is not None else CACHE_DIR / "cvd_oi_flow"
        self._db_path = root / f"{clean}.sqlite3"
        self._key = str(self._db_path.resolve())
        self._max_bars = max(1, int(max_bars))
        self._max_funding = max(1, int(max_funding))
        self._on_warning = on_warning
        self._write_lock = _get_write_lock(self._key)

    @property
    def symbol(self) -> str:
        return self._symbol

    @property
    def db_path(self) -> Path:
        return self._db_path

    # -------------------- СЛУЖЕБНОЕ --------------------

    def _warn(self, message: str) -> None:
        if self._on_warning is not None:
            try:
                self._on_warning(message)
            except Exception:  # предупреждение не должно ронять синк
                log.debug("Ошибка on_warning CVD & OI Flow", exc_info=True)
        log.warning("%s", message)

    def close_thread_connection(self) -> None:
        """Закрывает соединение с БД текущего потока (чужие потоки не трогаем)."""
        close_thread_connection(self._db_path)

    def _recover(self, exc: BaseException | None = None, suffix: str = "corrupt") -> None:
        conns = getattr(_local, "conns", None)
        if conns:
            conn = conns.pop(self._key, None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug(
                        "Не удалось закрыть повреждённое SQLite-соединение",
                        exc_info=True,
                    )
        stamp = int(time.time())
        renamed = _rename_db_files(self._db_path, f"{suffix}-{stamp}")
        detail = f" ({exc})" if exc is not None else ""
        if renamed is not None:
            self._warn(
                f"Кэш CVD & OI Flow {self._db_path.name} переименован в "
                f"{renamed.name}{detail}; создан новый"
            )
        else:
            self._warn(
                f"Кэш CVD & OI Flow {self._db_path.name} повреждён{detail}; пересоздаю"
            )
        with _quick_check_lock:
            _quick_check_done.discard(self._key)

    def _check_integrity_once(self) -> None:
        key = self._key
        with _quick_check_lock:
            if key in _quick_check_done:
                return
        if not self._db_path.exists() or self._db_path.stat().st_size == 0:
            with _quick_check_lock:
                _quick_check_done.add(key)
            return
        bad = False
        try:
            probe = sqlite3.connect(key, timeout=2.0)
            try:
                row = probe.execute("PRAGMA quick_check(1)").fetchone()
                bad = not row or str(row[0]).strip().lower() != "ok"
            finally:
                probe.close()
        except sqlite3.DatabaseError as exc:
            bad = True
            self._warn(f"Кэш CVD & OI Flow повреждён ({self._db_path.name}): {exc}")
        if bad:
            self._recover()
        with _quick_check_lock:
            _quick_check_done.add(key)

    @staticmethod
    def _schema_version(conn: sqlite3.Connection) -> int | None:
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        version = self._schema_version(conn)
        if version is not None and version > SCHEMA_VERSION:
            raise _IncompatibleSchema(
                f"schema_version={version} > поддерживаемой {SCHEMA_VERSION}"
            )
        conn.executescript(_SCHEMA_SQL)
        if version != SCHEMA_VERSION:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
        self._migrate_oi_backfill_logic(conn)

    def _migrate_oi_backfill_logic(self, conn: sqlite3.Connection) -> None:
        """Одноразовый сброс залипшего ``backfill_done`` у Bybit/OKX.

        Старая эвристика «короткого чанка» могла навсегда пометить бэкфилл
        завершённым, не дойдя до ``history_start``. Сбрасываем флаг один раз
        (по метке версии) и даём fetcher-у корректно перепроверить историю.
        """
        row = conn.execute(
            "SELECT value FROM meta WHERE key='oi_backfill_logic'"
        ).fetchone()
        current = str(row[0]) if row is not None else None
        if current == OI_BACKFILL_LOGIC_VERSION:
            return
        conn.execute(
            "UPDATE sync_meta SET backfill_done=0 "
            "WHERE kind IN ('oi_bybit', 'oi_okx')"
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('oi_backfill_logic', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (OI_BACKFILL_LOGIC_VERSION,),
        )
        conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conns = _connections_for_thread()
        conn = conns.get(self._key)
        if conn is not None:
            return conn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._check_integrity_once()
        for attempt in range(2):
            conn = None
            try:
                conn = sqlite3.connect(self._key, timeout=5.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=5000")
                with self._write_lock:
                    self._ensure_schema(conn)
                conns[self._key] = conn
                return conn
            except _IncompatibleSchema as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        log.debug("Не удалось закрыть SQLite-соединение", exc_info=True)
                if attempt == 0:
                    self._recover(exc, suffix="incompatible")
                    continue
                raise
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        log.debug("Не удалось закрыть SQLite-соединение", exc_info=True)
                if attempt == 0:
                    self._recover(exc)
                    continue
                raise
        raise sqlite3.OperationalError("Не удалось открыть SQLite-кэш CVD & OI Flow")

    def _execute(
        self,
        fn: Callable[[sqlite3.Connection], Any],
        *,
        write: bool,
        fallback: Any = None,
    ) -> Any:
        """Выполняет операцию; при повреждении БД восстанавливает файл и повторяет."""
        for attempt in range(2):
            try:
                if write:
                    with self._write_lock:
                        return fn(self._connect())
                return fn(self._connect())
            except sqlite3.DatabaseError as exc:
                self._recover(exc)
                if attempt == 1:
                    self._warn(f"Ошибка SQLite-кэша CVD & OI Flow: {exc}")
                    return fallback
        return fallback

    # -------------------- META --------------------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        def run(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (str(key),)
            ).fetchone()
            return str(row["value"]) if row is not None else default

        return self._execute(run, write=False, fallback=default)

    def set_meta(self, key: str, value: str) -> bool:
        def run(conn: sqlite3.Connection) -> bool:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)),
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def get_spot_symbol(self) -> str | None:
        return self.get_meta("spot_symbol")

    def set_spot_symbol(self, symbol: str) -> None:
        clean = str(symbol).strip().upper()
        if clean:
            self.set_meta("spot_symbol", clean)

    # -------------------- SYNC_META --------------------

    def get_sync_meta(self, timeframe: str, kind: str) -> SyncMeta | None:
        def run(conn: sqlite3.Connection) -> SyncMeta | None:
            row = conn.execute(
                "SELECT first_ms, last_ms, backfill_cursor_ms, backfill_done, "
                "anchor_open_ms FROM sync_meta WHERE symbol=? AND timeframe=? AND kind=?",
                (self._symbol, str(timeframe), str(kind)),
            ).fetchone()
            if row is None:
                return None
            return SyncMeta(
                first_ms=int(row["first_ms"]) if row["first_ms"] is not None else None,
                last_ms=int(row["last_ms"]) if row["last_ms"] is not None else None,
                backfill_cursor_ms=(
                    int(row["backfill_cursor_ms"])
                    if row["backfill_cursor_ms"] is not None
                    else None
                ),
                backfill_done=bool(row["backfill_done"]),
                anchor_open_ms=(
                    int(row["anchor_open_ms"])
                    if row["anchor_open_ms"] is not None
                    else None
                ),
            )

        return self._execute(run, write=False, fallback=None)

    @staticmethod
    def _write_sync_row(
        conn: sqlite3.Connection,
        symbol: str,
        timeframe: str,
        kind: str,
        *,
        first_ms: int | None,
        last_ms: int | None,
        backfill_cursor_ms: int | None,
        backfill_done: bool,
        anchor_open_ms: int | None,
        now_ms_value: int,
    ) -> None:
        conn.execute(
            "INSERT INTO sync_meta(symbol, timeframe, kind, first_ms, last_ms, "
            "backfill_cursor_ms, backfill_done, anchor_open_ms, updated_at_ms) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe, kind) DO UPDATE SET "
            "first_ms=excluded.first_ms, last_ms=excluded.last_ms, "
            "backfill_cursor_ms=excluded.backfill_cursor_ms, "
            "backfill_done=excluded.backfill_done, "
            "anchor_open_ms=excluded.anchor_open_ms, "
            "updated_at_ms=excluded.updated_at_ms",
            (
                symbol,
                timeframe,
                kind,
                first_ms,
                last_ms,
                backfill_cursor_ms,
                int(backfill_done),
                anchor_open_ms,
                int(now_ms_value),
            ),
        )

    def _update_sync_bounds(
        self,
        conn: sqlite3.Connection,
        timeframe: str,
        kind: str,
        first_ms: int,
        last_ms: int,
        now_ms_value: int,
    ) -> None:
        row = conn.execute(
            "SELECT first_ms, last_ms, backfill_cursor_ms, backfill_done, "
            "anchor_open_ms FROM sync_meta WHERE symbol=? AND timeframe=? AND kind=?",
            (self._symbol, timeframe, kind),
        ).fetchone()
        if row is None:
            anchor = int(first_ms) if kind == "fut_klines" else None
            self._write_sync_row(
                conn,
                self._symbol,
                timeframe,
                kind,
                first_ms=int(first_ms),
                last_ms=int(last_ms),
                backfill_cursor_ms=None,
                backfill_done=False,
                anchor_open_ms=anchor,
                now_ms_value=now_ms_value,
            )
            return
        cur_first = row["first_ms"]
        cur_last = row["last_ms"]
        new_first = (
            int(first_ms) if cur_first is None else min(int(cur_first), int(first_ms))
        )
        new_last = int(last_ms) if cur_last is None else max(int(cur_last), int(last_ms))
        anchor = row["anchor_open_ms"]
        if anchor is None and kind == "fut_klines":
            anchor = new_first
        conn.execute(
            "UPDATE sync_meta SET first_ms=?, last_ms=?, anchor_open_ms=?, "
            "updated_at_ms=? WHERE symbol=? AND timeframe=? AND kind=?",
            (
                new_first,
                new_last,
                anchor,
                int(now_ms_value),
                self._symbol,
                timeframe,
                kind,
            ),
        )

    def set_backfill_state(
        self,
        timeframe: str,
        kind: str,
        *,
        cursor_ms: int | None = None,
        done: bool | None = None,
        first_ms: int | None = None,
        last_ms: int | None = None,
    ) -> bool:
        """Обновляет состояние бэкфилла ряда (отдельной транзакцией)."""
        now = int(time.time() * 1000)

        def run(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT first_ms, last_ms, backfill_cursor_ms, backfill_done, "
                "anchor_open_ms FROM sync_meta WHERE symbol=? AND timeframe=? AND kind=?",
                (self._symbol, str(timeframe), str(kind)),
            ).fetchone()
            cur_first = (
                int(row["first_ms"]) if row and row["first_ms"] is not None else None
            )
            cur_last = (
                int(row["last_ms"]) if row and row["last_ms"] is not None else None
            )
            cur_cursor = (
                int(row["backfill_cursor_ms"])
                if row and row["backfill_cursor_ms"] is not None
                else None
            )
            cur_done = bool(row["backfill_done"]) if row is not None else False
            cur_anchor = (
                int(row["anchor_open_ms"])
                if row and row["anchor_open_ms"] is not None
                else None
            )
            if first_ms is not None:
                cur_first = (
                    int(first_ms)
                    if cur_first is None
                    else min(cur_first, int(first_ms))
                )
            if last_ms is not None:
                cur_last = (
                    int(last_ms) if cur_last is None else max(cur_last, int(last_ms))
                )
            if cursor_ms is not None:
                cur_cursor = int(cursor_ms)
            new_done = cur_done if done is None else bool(done)
            if cur_anchor is None and kind == "fut_klines":
                cur_anchor = cur_first
            self._write_sync_row(
                conn,
                self._symbol,
                str(timeframe),
                str(kind),
                first_ms=cur_first,
                last_ms=cur_last,
                backfill_cursor_ms=cur_cursor,
                backfill_done=new_done,
                anchor_open_ms=cur_anchor,
                now_ms_value=now,
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    # -------------------- ПРУНИНГ (только по счётному потолку) --------------------

    def _prune_klines(
        self, conn: sqlite3.Connection, timeframe: str, market: str
    ) -> int:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM klines WHERE symbol=? AND timeframe=? AND market=?",
            (self._symbol, timeframe, market),
        ).fetchone()["c"]
        if count <= self._max_bars:
            return 0
        cur = conn.execute(
            "DELETE FROM klines WHERE symbol=? AND timeframe=? AND market=? "
            "AND open_time_ms IN ("
            "SELECT open_time_ms FROM klines WHERE symbol=? AND timeframe=? AND market=? "
            "ORDER BY open_time_ms DESC LIMIT -1 OFFSET ?)",
            (
                self._symbol,
                timeframe,
                market,
                self._symbol,
                timeframe,
                market,
                self._max_bars,
            ),
        )
        return int(cur.rowcount or 0)

    def _prune_oi(
        self, conn: sqlite3.Connection, timeframe: str, exchange: str
    ) -> int:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM oi WHERE symbol=? AND timeframe=? AND exchange=?",
            (self._symbol, timeframe, exchange),
        ).fetchone()["c"]
        if count <= self._max_bars:
            return 0
        cur = conn.execute(
            "DELETE FROM oi WHERE symbol=? AND timeframe=? AND exchange=? "
            "AND ts_ms IN ("
            "SELECT ts_ms FROM oi WHERE symbol=? AND timeframe=? AND exchange=? "
            "ORDER BY ts_ms DESC LIMIT -1 OFFSET ?)",
            (
                self._symbol,
                timeframe,
                exchange,
                self._symbol,
                timeframe,
                exchange,
                self._max_bars,
            ),
        )
        return int(cur.rowcount or 0)

    def _prune_funding(self, conn: sqlite3.Connection) -> int:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM funding WHERE symbol=?", (self._symbol,)
        ).fetchone()["c"]
        if count <= self._max_funding:
            return 0
        cur = conn.execute(
            "DELETE FROM funding WHERE symbol=? AND funding_time_ms IN ("
            "SELECT funding_time_ms FROM funding WHERE symbol=? "
            "ORDER BY funding_time_ms DESC LIMIT -1 OFFSET ?)",
            (self._symbol, self._symbol, self._max_funding),
        )
        return int(cur.rowcount or 0)

    # -------------------- KLINES --------------------

    def load_klines(
        self, timeframe: str, market: str, *, since_ms: int | None = None
    ) -> pd.DataFrame:
        """Закрытые и незакрытые klines (индекс ``open_time_ms``, int64)."""
        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            sql = (
                "SELECT open_time_ms, open, high, low, close, volume, "
                "quote_volume, taker_buy, taker_buy_quote FROM klines "
                "WHERE symbol=? AND timeframe=? AND market=?"
            )
            params: list[object] = [self._symbol, str(timeframe), str(market)]
            if since_ms is not None:
                sql += " AND open_time_ms >= ?"
                params.append(int(since_ms))
            sql += " ORDER BY open_time_ms ASC"
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return pd.DataFrame()
            frame = pd.DataFrame([dict(row) for row in rows])
            frame = frame.set_index("open_time_ms").sort_index()
            frame.index = frame.index.astype("int64")
            return frame[~frame.index.duplicated(keep="last")]

        return self._execute(run, write=False, fallback=pd.DataFrame())

    def upsert_klines(
        self,
        timeframe: str,
        market: str,
        frame: pd.DataFrame | None,
        *,
        now_ms: int,
        step_ms: int,
    ) -> bool:
        """Вставляет/обновляет свечи; is_closed=1 если бар уже закрыт на ``now_ms``."""
        if frame is None or frame.empty:
            return False
        now = int(now_ms)
        step = max(1, int(step_ms))
        work = frame[~frame.index.duplicated(keep="last")].sort_index()
        ts = pd.to_numeric(pd.Series(work.index), errors="coerce").to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        if not np.isfinite(ts).any():
            return False
        columns: list[np.ndarray] = []
        for name in KLINE_VALUE_COLUMNS:
            if name in work.columns:
                values = pd.to_numeric(work[name], errors="coerce").to_numpy(
                    dtype=np.float64, na_value=np.nan
                )
            else:
                values = np.full(len(work), np.nan, dtype=np.float64)
            columns.append(values)
        mask = np.isfinite(ts)
        for values in columns:
            mask &= np.isfinite(values)
        if not mask.any():
            return False
        ts_i = (ts[mask] // step * step).astype(np.int64)
        arrays = [values[mask].astype(np.float64) for values in columns]
        closed = ((ts_i + step) <= now).astype(int)
        rows = [
            (
                self._symbol,
                str(timeframe),
                str(market),
                int(ts_i[i]),
                float(arrays[0][i]),
                float(arrays[1][i]),
                float(arrays[2][i]),
                float(arrays[3][i]),
                float(arrays[4][i]),
                float(arrays[5][i]),
                float(arrays[6][i]),
                float(arrays[7][i]),
                int(closed[i]),
                now,
            )
            for i in range(len(ts_i))
        ]
        first_ms = int(ts_i.min())
        last_ms = int(ts_i.max())
        kind = "fut_klines" if market == "futures" else "spot_klines"

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO klines(symbol, timeframe, market, open_time_ms, open, "
                "high, low, close, volume, quote_volume, taker_buy, taker_buy_quote, "
                "is_closed, updated_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol, timeframe, market, open_time_ms) DO UPDATE SET "
                "open=excluded.open, high=excluded.high, low=excluded.low, "
                "close=excluded.close, volume=excluded.volume, "
                "quote_volume=excluded.quote_volume, taker_buy=excluded.taker_buy, "
                "taker_buy_quote=excluded.taker_buy_quote, "
                "is_closed=excluded.is_closed, updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            self._update_sync_bounds(
                conn, str(timeframe), kind, first_ms, last_ms, now
            )
            self._prune_klines(conn, str(timeframe), str(market))
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    # -------------------- OPEN INTEREST --------------------

    def load_oi(self, timeframe: str, exchange: str) -> pd.DataFrame:
        """OI биржи: индекс ``ts_ms`` (int64), колонки ``oi_coin`` и ``oi_usd`` (NaN)."""
        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            rows = conn.execute(
                "SELECT ts_ms, oi_coin, oi_usd FROM oi WHERE symbol=? "
                "AND timeframe=? AND exchange=? ORDER BY ts_ms ASC",
                (self._symbol, str(timeframe), str(exchange)),
            ).fetchall()
            if not rows:
                return pd.DataFrame(columns=["oi_coin", "oi_usd"])
            frame = pd.DataFrame([dict(row) for row in rows]).set_index("ts_ms")
            frame = frame.sort_index()
            frame.index = frame.index.astype("int64")
            return frame[~frame.index.duplicated(keep="last")]

        return self._execute(
            run, write=False, fallback=pd.DataFrame(columns=["oi_coin", "oi_usd"])
        )

    def upsert_oi(
        self,
        timeframe: str,
        exchange: str,
        coin: pd.Series | None,
        usd: pd.Series | None = None,
        *,
        step_ms: int,
        now_ms: int,
        backfill: tuple[int | None, bool] | None = None,
    ) -> bool:
        """Upsert OI с округлением ts к границе step_ms и COALESCE для oi_usd.

        ``backfill`` — опциональная пара ``(cursor_ms, done)`` для синхронного
        обновления sync_meta в той же транзакции.
        """
        step = max(1, int(step_ms))
        coin_n = normalize_snapshots(coin, step)
        if coin_n.empty:
            return False
        usd_n = None
        if usd is not None and len(usd):
            normalized_usd = normalize_snapshots(usd, step)
            if not normalized_usd.empty:
                usd_n = normalized_usd.reindex(coin_n.index)
        ts_arr = coin_n.index.to_numpy(dtype=np.int64)
        coin_arr = coin_n.to_numpy(dtype=np.float64)
        if usd_n is not None:
            usd_arr = usd_n.to_numpy(dtype=np.float64, na_value=np.nan)
        else:
            usd_arr = np.full(len(ts_arr), np.nan, dtype=np.float64)
        now = int(now_ms)
        rows = [
            (
                self._symbol,
                str(timeframe),
                str(exchange),
                int(ts_arr[i]),
                float(coin_arr[i]),
                float(usd_arr[i]) if math.isfinite(float(usd_arr[i])) else None,
                now,
            )
            for i in range(len(ts_arr))
        ]
        first_ms = int(ts_arr[0])
        last_ms = int(ts_arr[-1])
        kind = f"oi_{exchange}"

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO oi(symbol, timeframe, exchange, ts_ms, oi_coin, "
                "oi_usd, updated_at_ms) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol, timeframe, exchange, ts_ms) DO UPDATE SET "
                "oi_coin=excluded.oi_coin, "
                "oi_usd=COALESCE(excluded.oi_usd, oi.oi_usd), "
                "updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            self._update_sync_bounds(
                conn, str(timeframe), kind, first_ms, last_ms, now
            )
            if backfill is not None:
                cursor_ms, done = backfill
                meta = conn.execute(
                    "SELECT first_ms, last_ms, backfill_cursor_ms, backfill_done, "
                    "anchor_open_ms FROM sync_meta WHERE symbol=? AND timeframe=? "
                    "AND kind=?",
                    (self._symbol, str(timeframe), kind),
                ).fetchone()
                self._write_sync_row(
                    conn,
                    self._symbol,
                    str(timeframe),
                    kind,
                    first_ms=int(meta["first_ms"]) if meta is not None else first_ms,
                    last_ms=int(meta["last_ms"]) if meta is not None else last_ms,
                    backfill_cursor_ms=(
                        int(cursor_ms)
                        if cursor_ms is not None
                        else (
                            int(meta["backfill_cursor_ms"])
                            if meta is not None
                            and meta["backfill_cursor_ms"] is not None
                            else None
                        )
                    ),
                    backfill_done=bool(done),
                    anchor_open_ms=(
                        int(meta["anchor_open_ms"])
                        if meta is not None and meta["anchor_open_ms"] is not None
                        else None
                    ),
                    now_ms_value=now,
                )
            self._prune_oi(conn, str(timeframe), str(exchange))
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    # -------------------- FUNDING --------------------

    def load_funding(self) -> pd.Series:
        """История funding: Series (rate_pct) с индексом funding_time_ms."""
        def run(conn: sqlite3.Connection) -> pd.Series:
            rows = conn.execute(
                "SELECT funding_time_ms, rate_pct FROM funding WHERE symbol=? "
                "ORDER BY funding_time_ms ASC",
                (self._symbol,),
            ).fetchall()
            if not rows:
                return pd.Series(dtype=float)
            index = np.array([int(r["funding_time_ms"]) for r in rows], dtype=np.int64)
            values = np.array([float(r["rate_pct"]) for r in rows], dtype=np.float64)
            return pd.Series(values, index=index, dtype=float).sort_index()

        return self._execute(run, write=False, fallback=pd.Series(dtype=float))

    def upsert_funding(self, series: pd.Series | None) -> bool:
        if series is None or len(series) == 0:
            return False
        clean = pd.to_numeric(series, errors="coerce")
        clean = clean[np.isfinite(clean.to_numpy(dtype=np.float64, na_value=np.nan))]
        if clean.empty:
            return False
        clean = clean.groupby(level=0).last().sort_index()
        ts = clean.index.to_numpy(dtype=np.int64)
        values = clean.to_numpy(dtype=np.float64)
        now = int(time.time() * 1000)
        rows = [
            (self._symbol, int(ts[i]), float(values[i]), now)
            for i in range(len(ts))
        ]
        first_ms = int(ts[0])
        last_ms = int(ts[-1])

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO funding(symbol, funding_time_ms, rate_pct, updated_at_ms) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(symbol, funding_time_ms) DO UPDATE SET "
                "rate_pct=excluded.rate_pct, updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            # В sync_meta funding всегда хранится с timeframe='*'.
            self._update_sync_bounds(conn, "*", "funding", first_ms, last_ms, now)
            self._prune_funding(conn)
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    # -------------------- PREMIUM INDEX KLINES --------------------

    def load_premium_klines(self, timeframe: str) -> pd.DataFrame:
        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            rows = conn.execute(
                "SELECT open_time_ms, basis_pct FROM premium_klines "
                "WHERE symbol=? AND timeframe=? ORDER BY open_time_ms ASC",
                (self._symbol, str(timeframe)),
            ).fetchall()
            if not rows:
                return pd.DataFrame(columns=["basis_pct"])
            frame = pd.DataFrame([dict(row) for row in rows]).set_index("open_time_ms")
            frame = frame.sort_index()
            frame.index = frame.index.astype("int64")
            return frame[~frame.index.duplicated(keep="last")]

        return self._execute(
            run, write=False, fallback=pd.DataFrame(columns=["basis_pct"])
        )

    def upsert_premium_klines(
        self, timeframe: str, frame: pd.DataFrame | None, *, now_ms: int
    ) -> bool:
        if frame is None or frame.empty or "basis_pct" not in frame.columns:
            return False
        now = int(now_ms)
        work = frame[~frame.index.duplicated(keep="last")].sort_index()
        ts = pd.to_numeric(pd.Series(work.index), errors="coerce").to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        values = pd.to_numeric(work["basis_pct"], errors="coerce").to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        mask = np.isfinite(ts) & np.isfinite(values)
        if not mask.any():
            return False
        ts_i = ts[mask].astype(np.int64)
        vals = values[mask].astype(np.float64)
        rows = [
            (self._symbol, str(timeframe), int(ts_i[i]), float(vals[i]), now)
            for i in range(len(ts_i))
        ]
        first_ms = int(ts_i.min())
        last_ms = int(ts_i.max())

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO premium_klines(symbol, timeframe, open_time_ms, "
                "basis_pct, updated_at_ms) VALUES(?,?,?,?,?) "
                "ON CONFLICT(symbol, timeframe, open_time_ms) DO UPDATE SET "
                "basis_pct=excluded.basis_pct, updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            self._update_sync_bounds(
                conn, str(timeframe), "premium_klines", first_ms, last_ms, now
            )
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM premium_klines WHERE symbol=? AND timeframe=?",
                (self._symbol, str(timeframe)),
            ).fetchone()["c"]
            if count > self._max_bars:
                conn.execute(
                    "DELETE FROM premium_klines WHERE symbol=? AND timeframe=? "
                    "AND open_time_ms IN (SELECT open_time_ms FROM premium_klines "
                    "WHERE symbol=? AND timeframe=? ORDER BY open_time_ms DESC "
                    "LIMIT -1 OFFSET ?)",
                    (
                        self._symbol,
                        str(timeframe),
                        self._symbol,
                        str(timeframe),
                        self._max_bars,
                    ),
                )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))







