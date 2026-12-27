"""Накопительное SQLite-хранилище сырых баров OI & Delta Regime.

Модуль использует только стандартный ``sqlite3`` (плюс pandas для чтения),
не зависит от PySide6. Файл БД создаётся по пути из :mod:`app.core.paths`
(``app/data_store/oi_regime.sqlite``), режим журнала — WAL.

Схема версионируется через таблицу ``meta(key, value)`` (ключ
``schema_version``); миграции применяются последовательно при открытии.

Храним **сырые выровненные бары** (цены, объёмы, OI start/end по биржам,
спот-дельта, базис, фандинг), а не готовые сигналы — это позволяет
пересчитывать статистику при смене порогов без повторной загрузки истории.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from app.core.paths import OI_STORE_PATH

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# Колонки таблицы bars (кроме key-полей symbol/tf/open_time_ms).
BARS_COLUMNS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "taker_buy",
    "quote_volume",
    "spot_delta",
    "oi_binance_start",
    "oi_binance_end",
    "oi_bybit_start",
    "oi_bybit_end",
    "oi_okx_start",
    "oi_okx_end",
    "basis_pct",
    "funding_rate",
)

_FLOAT_COLUMNS: tuple[str, ...] = BARS_COLUMNS
# OI-колонки защищены от затирания ненулевого значения NULL'ом.
_OI_COLUMNS: tuple[str, ...] = tuple(c for c in BARS_COLUMNS if c.startswith("oi_"))

_READ_COLUMNS: tuple[str, ...] = ("open_time_ms", *BARS_COLUMNS, "is_closed", "updated_at_ms")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_float(value: object) -> float | None:
    """NaN/inf/None → None, иначе float."""
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number)


def _build_bars_upsert_sql() -> str:
    """SQL батч-upsert баров с защитой закрытых баров и ненулевых OI."""
    cols = ("symbol", "tf", "open_time_ms", *BARS_COLUMNS, "is_closed", "updated_at_ms")
    placeholders = ", ".join("?" for _ in cols)
    updates: list[str] = []
    for col in BARS_COLUMNS:
        if col in _OI_COLUMNS:
            # Ненулевой сохранённый OI никогда не затирается NULL'ом
            # (вторичная биржа не ответила / глубокое окно > 30 дней).
            updates.append(f"{col} = COALESCE(excluded.{col}, bars.{col})")
        else:
            updates.append(
                f"{col} = CASE WHEN bars.is_closed = 1 AND excluded.is_closed = 0 "
                f"THEN bars.{col} ELSE COALESCE(excluded.{col}, bars.{col}) END"
            )
    updates.append("is_closed = MAX(bars.is_closed, excluded.is_closed)")
    updates.append("updated_at_ms = excluded.updated_at_ms")
    return (
        f"INSERT INTO bars ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(symbol, tf, open_time_ms) DO UPDATE SET {', '.join(updates)}"
    )


_BARS_UPSERT_SQL = _build_bars_upsert_sql()

_BARS_DDL = ", ".join(f"{col} REAL" for col in BARS_COLUMNS)

_MIGRATIONS: tuple[str, ...] = (
    # v1: бары + кэш сетапов/исходов
    f"""
    CREATE TABLE IF NOT EXISTS bars (
        symbol TEXT NOT NULL,
        tf TEXT NOT NULL,
        open_time_ms INTEGER NOT NULL,
        {_BARS_DDL},
        is_closed INTEGER NOT NULL DEFAULT 1,
        updated_at_ms INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (symbol, tf, open_time_ms)
    );
    CREATE INDEX IF NOT EXISTS idx_bars_symbol_tf_closed
        ON bars(symbol, tf, is_closed, open_time_ms);

    CREATE TABLE IF NOT EXISTS setups (
        symbol TEXT NOT NULL,
        tf TEXT NOT NULL,
        params_hash TEXT NOT NULL,
        setup_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        subtype TEXT,
        direction TEXT NOT NULL,
        anchor_time_ms INTEGER NOT NULL,
        entry_price REAL,
        atr14 REAL,
        extra TEXT,
        updated_at_ms INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (symbol, tf, params_hash, setup_id)
    );
    CREATE INDEX IF NOT EXISTS idx_setups_symbol_tf_hash
        ON setups(symbol, tf, params_hash);

    CREATE TABLE IF NOT EXISTS setup_outcomes (
        symbol TEXT NOT NULL,
        tf TEXT NOT NULL,
        params_hash TEXT NOT NULL,
        setup_id TEXT NOT NULL,
        horizon INTEGER NOT NULL,
        mfe_pct REAL,
        mae_pct REAL,
        close_pct REAL,
        rr15_outcome TEXT,
        rr15_r REAL,
        rr20_outcome TEXT,
        rr20_r REAL,
        updated_at_ms INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (symbol, tf, params_hash, setup_id, horizon)
    );
    """,
)


class OiStore:
    """SQLite-хранилище архива баров и кэша сетапов OI & Delta Regime."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else OI_STORE_PATH
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        """Завершает работу с файлом БД: делает WAL-checkpoint и закрывает соединение.

        Каждая операция хранилища открывает собственное короткоживущее
        соединение, поэтому здесь достаточно слить WAL в основной файл, чтобы
        при выходе из приложения не оставалось «горячих» блокировок.
        """
        try:
            conn = self._connect()
        except Exception:  # noqa: BLE001 - закрытие не должно падать
            log.debug("Не удалось открыть SQLite для checkpoint при закрытии", exc_info=True)
            return
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        except Exception:  # noqa: BLE001
            log.debug("WAL-checkpoint OI-архива не выполнен", exc_info=True)
        finally:
            conn.close()

    # -------------------- СОЕДИНЕНИЕ / МИГРАЦИИ --------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _migrate(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
            )
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            version = int(row[0]) if row is not None and row[0] is not None else 0
            while version < len(_MIGRATIONS):
                conn.executescript(_MIGRATIONS[version])
                version += 1
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(version),),
                )
            conn.commit()
        finally:
            conn.close()

    def schema_version(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            return int(row[0]) if row is not None and row[0] is not None else 0
        finally:
            conn.close()

    def get_meta(self, key: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
            return str(row[0]) if row is not None else None
        finally:
            conn.close()

    def set_meta(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(key), str(value)),
            )
            conn.commit()
        finally:
            conn.close()

    # -------------------- БАРЫ --------------------

    def upsert_bars(self, symbol: str, tf: str, frame: pd.DataFrame) -> int:
        """Батч-upsert выровненных баров (frame с индексом open_time_ms).

        Повторная запись идемпотентна: live-бар перезаписывается до закрытия,
        закрытый бар защищён от перезаписи live-значениями, а сохранённый
        ненулевой OI никогда не затирается ``NULL``.
        """
        if frame is None or frame.empty:
            return 0
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        if not sym or not tf_clean:
            return 0
        data = frame.sort_index()
        index_values = pd.to_numeric(
            pd.Series(data.index), errors="coerce"
        ).to_numpy(dtype="float64")
        if "is_closed" in data.columns:
            closed_flags = data["is_closed"].fillna(True).astype(bool).to_numpy()
        elif "is_live" in data.columns:
            closed_flags = (~data["is_live"].fillna(False).astype(bool)).to_numpy()
        else:
            closed_flags = [True] * len(data)

        arrays: dict[str, Any] = {}
        for col in _FLOAT_COLUMNS:
            if col in data.columns:
                arrays[col] = pd.to_numeric(
                    pd.Series(data[col]), errors="coerce"
                ).to_numpy(dtype="float64")
            else:
                arrays[col] = [float("nan")] * len(data)

        now = _now_ms()
        rows: list[tuple[Any, ...]] = []
        for pos in range(len(data)):
            ts = _clean_int(index_values[pos])
            if ts is None:
                continue
            values: list[Any] = [sym, tf_clean, int(ts)]
            for col in _FLOAT_COLUMNS:
                values.append(_clean_float(arrays[col][pos]))
            values.append(1 if bool(closed_flags[pos]) else 0)
            values.append(now)
            rows.append(tuple(values))
        if not rows:
            return 0
        conn = self._connect()
        try:
            conn.executemany(_BARS_UPSERT_SQL, rows)
            conn.commit()
        finally:
            conn.close()
        return len(rows)

    def read_bars(
        self,
        symbol: str,
        tf: str,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Читает бары (symbol, tf) в порядке возрастания open_time_ms.

        ``since_ms`` ограничивает нижнюю границу, ``limit`` — сколько последних
        баров вернуть (tail). Индекс итогового DataFrame — ``open_time_ms``.
        """
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        cols_sql = ", ".join(_READ_COLUMNS)
        params: list[Any] = [sym, tf_clean]
        where = "symbol = ? AND tf = ?"
        if since_ms is not None:
            where += " AND open_time_ms >= ?"
            params.append(int(since_ms))
        sql = f"SELECT {cols_sql} FROM bars WHERE {where} ORDER BY open_time_ms"
        if limit is not None and int(limit) > 0:
            sql += " DESC LIMIT ?"
            params.append(int(limit))
        conn = self._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        if not rows:
            result = pd.DataFrame(columns=list(_READ_COLUMNS))
        else:
            result = pd.DataFrame(rows, columns=list(_READ_COLUMNS))
        if limit is not None and int(limit) > 0 and not result.empty:
            result = result.sort_values("open_time_ms", kind="mergesort")
        for col in _FLOAT_COLUMNS:
            result[col] = pd.to_numeric(result[col], errors="coerce").astype("float64")
        result["open_time_ms"] = pd.to_numeric(
            result["open_time_ms"], errors="coerce"
        ).astype("int64")
        result["is_closed"] = pd.to_numeric(
            result["is_closed"], errors="coerce"
        ).fillna(1).astype("int64")
        result["updated_at_ms"] = pd.to_numeric(
            result["updated_at_ms"], errors="coerce"
        ).fillna(0).astype("int64")
        result = result.set_index("open_time_ms").sort_index()
        return result

    def get_oi_coverage(self, symbol: str, tf: str) -> tuple[int | None, int | None, int, int]:
        """Покрытие OI-архива: (first_oi_ts_ms, last_oi_ts_ms, oi_bars, total_bars).

        Считаются только закрытые бары (``is_closed = 1``). Бар считается
        OI-баром, если сохранены и стартовый, и конечный снимок OI Binance.
        """
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        sql = (
            "SELECT "
            "MIN(CASE WHEN oi_binance_start IS NOT NULL AND oi_binance_end IS NOT NULL "
            "THEN open_time_ms END), "
            "MAX(CASE WHEN oi_binance_start IS NOT NULL AND oi_binance_end IS NOT NULL "
            "THEN open_time_ms END), "
            "SUM(CASE WHEN oi_binance_start IS NOT NULL AND oi_binance_end IS NOT NULL "
            "THEN 1 ELSE 0 END), "
            "COUNT(*) "
            "FROM bars WHERE symbol = ? AND tf = ? AND is_closed = 1"
        )
        conn = self._connect()
        try:
            row = conn.execute(sql, (sym, tf_clean)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None, None, 0, 0
        first_ts = int(row[0]) if row[0] is not None else None
        last_ts = int(row[1]) if row[1] is not None else None
        oi_bars = int(row[2] or 0)
        total_bars = int(row[3] or 0)
        return first_ts, last_ts, oi_bars, total_bars

    def has_gap(
        self,
        symbol: str,
        tf: str,
        step_ms: int,
        now_ms: int | None = None,
        window_ms: int | None = None,
    ) -> bool:
        """True, если архива нет, он устарел или в последнем окне есть разрыв.

        Проверяется окно последних ``window_ms`` (по умолчанию 30 дней —
        доступное окно OI Binance). Разрывом считается несовпадение числа
        закрытых баров с ожидаемым по сетке шага ТФ или отставание последнего
        закрытого бара более чем на 2 интервала от текущего времени.
        """
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        step = max(1, int(step_ms))
        now = _now_ms() if now_ms is None else int(now_ms)
        span = 30 * 86_400_000 if window_ms is None else int(window_ms)
        since = now - span
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM bars "
                "WHERE symbol = ? AND tf = ? AND is_closed = 1 AND open_time_ms >= ?",
                (sym, tf_clean, since),
            ).fetchone()
        finally:
            conn.close()
        count = int(row[0] or 0) if row is not None else 0
        if count <= 0 or row is None or row[1] is None or row[2] is None:
            return True
        first_ts, last_ts = int(row[1]), int(row[2])
        expected = (last_ts - first_ts) // step + 1
        if count < expected:
            return True
        live_open = (now // step) * step
        last_expected_closed = live_open - step
        return last_ts < last_expected_closed - step

    # -------------------- СЕТАПЫ И ИСХОДЫ --------------------

    def upsert_setups(
        self,
        symbol: str,
        tf: str,
        params_hash: str,
        setups: Iterable[dict[str, Any]],
        outcomes: Iterable[dict[str, Any]] | None = None,
    ) -> int:
        """Полностью заменяет кэш сетапов и исходов для (symbol, tf, params_hash)."""
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        phash = str(params_hash)
        setup_rows = list(setups)
        outcome_rows = list(outcomes or [])
        now = _now_ms()
        conn = self._connect()
        try:
            conn.execute(
                "DELETE FROM setups WHERE symbol = ? AND tf = ? AND params_hash = ?",
                (sym, tf_clean, phash),
            )
            conn.execute(
                "DELETE FROM setup_outcomes WHERE symbol = ? AND tf = ? AND params_hash = ?",
                (sym, tf_clean, phash),
            )
            if setup_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO setups (symbol, tf, params_hash, setup_id, kind, "
                    "subtype, direction, anchor_time_ms, entry_price, atr14, extra, updated_at_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            sym,
                            tf_clean,
                            phash,
                            str(item.get("setup_id", "")),
                            str(item.get("kind", "")),
                            item.get("subtype"),
                            str(item.get("direction", "")),
                            int(item.get("anchor_time_ms", 0) or 0),
                            _clean_float(item.get("entry_price")),
                            _clean_float(item.get("atr14")),
                            (
                                item.get("extra")
                                if isinstance(item.get("extra"), str)
                                else json.dumps(item.get("extra") or {}, ensure_ascii=False)
                            ),
                            now,
                        )
                        for item in setup_rows
                    ],
                )
            if outcome_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO setup_outcomes (symbol, tf, params_hash, setup_id, "
                    "horizon, mfe_pct, mae_pct, close_pct, rr15_outcome, rr15_r, rr20_outcome, "
                    "rr20_r, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            sym,
                            tf_clean,
                            phash,
                            str(item.get("setup_id", "")),
                            int(item.get("horizon", 0) or 0),
                            _clean_float(item.get("mfe_pct")),
                            _clean_float(item.get("mae_pct")),
                            _clean_float(item.get("close_pct")),
                            item.get("rr15_outcome"),
                            _clean_float(item.get("rr15_r")),
                            item.get("rr20_outcome"),
                            _clean_float(item.get("rr20_r")),
                            now,
                        )
                        for item in outcome_rows
                    ],
                )
            conn.commit()
        finally:
            conn.close()
        return len(setup_rows)

    def read_latest_setups(
        self,
        symbol: str,
        tf: str,
        params_hash: str | None = None,
        limit: int = 50,
    ) -> pd.DataFrame:
        """Последние сетапы (по убыванию anchor_time_ms) без исходов.

        Удобная read-точка для будущих алертов: не требует UI и тяжёлых join'ов.
        """
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        where = "symbol = ? AND tf = ?"
        params: list[Any] = [sym, tf_clean]
        if params_hash is not None:
            where += " AND params_hash = ?"
            params.append(str(params_hash))
        sql = (
            "SELECT symbol, tf, params_hash, setup_id, kind, subtype, direction, "
            "anchor_time_ms, entry_price, atr14, extra, updated_at_ms "
            f"FROM setups WHERE {where} ORDER BY anchor_time_ms DESC, setup_id DESC"
        )
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        conn = self._connect()
        try:
            cursor = conn.execute(sql, params)
            names = [desc[0] for desc in cursor.description or []]
            rows = cursor.fetchall()
        finally:
            conn.close()
        return pd.DataFrame(rows, columns=names)

    def read_setups_with_outcomes(
        self,
        symbol: str,
        tf: str,
        params_hash: str | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Читает кэш сетапов вместе с исходами (по строке на сетап × горизонт)."""
        sym = str(symbol).strip().upper()
        tf_clean = str(tf).strip().lower()
        where = "s.symbol = ? AND s.tf = ?"
        params: list[Any] = [sym, tf_clean]
        if params_hash is not None:
            where += " AND s.params_hash = ?"
            params.append(str(params_hash))
        sql = (
            "SELECT s.symbol, s.tf, s.params_hash, s.setup_id, s.kind, s.subtype, "
            "s.direction, s.anchor_time_ms, s.entry_price, s.atr14, s.extra, "
            "o.horizon, o.mfe_pct, o.mae_pct, o.close_pct, o.rr15_outcome, o.rr15_r, "
            "o.rr20_outcome, o.rr20_r, o.updated_at_ms "
            "FROM setups s LEFT JOIN setup_outcomes o "
            "ON s.symbol = o.symbol AND s.tf = o.tf AND s.params_hash = o.params_hash "
            "AND s.setup_id = o.setup_id "
            f"WHERE {where} ORDER BY s.anchor_time_ms, s.setup_id, o.horizon"
        )
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        conn = self._connect()
        try:
            cursor = conn.execute(sql, params)
            names = [desc[0] for desc in cursor.description or []]
            rows = cursor.fetchall()
        finally:
            conn.close()
        return pd.DataFrame(rows, columns=names)


_default_store: OiStore | None = None
_default_lock = threading.Lock()


def get_oi_store(path: Path | str | None = None) -> OiStore:
    """Процесс-синглтон хранилища (или отдельный инстанс при явном пути)."""
    global _default_store
    if path is not None:
        return OiStore(path)
    if _default_store is None:
        with _default_lock:
            if _default_store is None:
                _default_store = OiStore()
    return _default_store


def close_oi_store() -> None:
    """Закрывает процесс-синглтон SQLite-архива (вызывается при выходе из приложения)."""
    global _default_store
    with _default_lock:
        store = _default_store
        _default_store = None
    if store is not None:
        store.close()
