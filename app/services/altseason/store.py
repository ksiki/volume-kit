"""Постоянный SQLite-кэш Altseason Detector (без зависимостей от Qt).

Файл: ``CACHE_DIR/altseason/altseason.sqlite3``. Потокобезопасен: соединения
thread-local, запись под per-path блокировкой, WAL. Повреждение БД не роняет
инструмент: файл переименовывается в ``.corrupt-<ts>`` и создаётся заново.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.core.paths import CACHE_DIR
from app.services.altseason.models import UniverseCoin

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_KLINE_ROWS_PER_SERIES = 5_000

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS klines(
    symbol TEXT NOT NULL,
    market TEXT NOT NULL CHECK(market IN ('spot','futures')),
    open_time_ms INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    quote_volume REAL NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, market, open_time_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS universe(
    symbol TEXT PRIMARY KEY,
    base_asset TEXT NOT NULL,
    tier TEXT NOT NULL,
    rank INTEGER NOT NULL,
    market_cap_usd REAL,
    quote_volume_24h_usd REAL NOT NULL,
    has_spot INTEGER NOT NULL,
    has_futures INTEGER NOT NULL,
    rank_source TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS stablecoin_mcap(
    ts_ms INTEGER PRIMARY KEY,
    total_usd REAL NOT NULL,
    updated_at_ms INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS deriv_snapshots(
    day_ms INTEGER PRIMARY KEY,
    btc_funding_apr REAL,
    alt_funding_apr_median REAL,
    alt_funding_high_pct REAL,
    btc_oi_usd REAL,
    alt_oi_usd REAL,
    alt_oi_share REAL,
    updated_at_ms INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS macro_snapshots(
    day_ms INTEGER PRIMARY KEY,
    btc_d REAL,
    eth_d REAL,
    btc_d_ex_stables REAL,
    updated_at_ms INTEGER NOT NULL
) WITHOUT ROWID;
"""

_local = threading.local()
_quick_check_done: set[str] = set()
_quick_check_lock = threading.Lock()
_write_locks: dict[str, threading.RLock] = {}
_write_locks_guard = threading.Lock()


class _IncompatibleSchema(RuntimeError):
    """Версия схемы БД новее поддерживаемой."""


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
            log.debug("Не удалось закрыть SQLite-соединение Altseason", exc_info=True)


def _get_write_lock(key: str) -> threading.RLock:
    with _write_locks_guard:
        lock = _write_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _write_locks[key] = lock
        return lock


def _rename_db_files(db_path: Path, suffix: str) -> Path | None:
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


class AltseasonStore:
    """SQLite-хранилище альтсезон-данных (единый файл на инструмент)."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        max_bars: int = MAX_KLINE_ROWS_PER_SERIES,
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        root = Path(cache_dir) if cache_dir is not None else CACHE_DIR / "altseason"
        self._db_path = root / "altseason.sqlite3"
        self._key = str(self._db_path.resolve())
        self._max_bars = max(1, int(max_bars))
        self._on_warning = on_warning
        self._write_lock = _get_write_lock(self._key)

    @property
    def db_path(self) -> Path:
        return self._db_path

    # -------------------- СЛУЖЕБНОЕ --------------------

    def _warn(self, message: str) -> None:
        if self._on_warning is not None:
            try:
                self._on_warning(message)
            except Exception:
                log.debug("Ошибка on_warning Altseason", exc_info=True)
        log.warning("%s", message)

    def close_thread_connection(self) -> None:
        close_thread_connection(self._db_path)

    def _recover(self, exc: BaseException | None = None, suffix: str = "corrupt") -> None:
        conns = getattr(_local, "conns", None)
        if conns:
            conn = conns.pop(self._key, None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("Не удалось закрыть повреждённое SQLite-соединение", exc_info=True)
        stamp = int(time.time())
        renamed = _rename_db_files(self._db_path, f"{suffix}-{stamp}")
        detail = f" ({exc})" if exc is not None else ""
        if renamed is not None:
            self._warn(
                f"Кэш Altseason {self._db_path.name} переименован в "
                f"{renamed.name}{detail}; создан новый"
            )
        else:
            self._warn(
                f"Кэш Altseason {self._db_path.name} повреждён{detail}; пересоздаю"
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
            self._warn(f"Кэш Altseason повреждён ({self._db_path.name}): {exc}")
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
        raise sqlite3.OperationalError("Не удалось открыть SQLite-кэш Altseason")

    def _execute(
        self,
        fn: Callable[[sqlite3.Connection], Any],
        *,
        write: bool,
        fallback: Any = None,
    ) -> Any:
        for attempt in range(2):
            try:
                if write:
                    with self._write_lock:
                        return fn(self._connect())
                return fn(self._connect())
            except sqlite3.DatabaseError as exc:
                self._recover(exc)
                if attempt == 1:
                    self._warn(f"Ошибка SQLite-кэша Altseason: {exc}")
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

    # -------------------- KLINES --------------------

    def load_klines(self, symbol: str, market: str) -> pd.DataFrame:
        """Дневные свечи: индекс open_time_ms, колонки open/high/low/close/quote_volume."""
        clean = str(symbol).strip().upper()

        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            rows = conn.execute(
                "SELECT open_time_ms, open, high, low, close, quote_volume "
                "FROM klines WHERE symbol=? AND market=? ORDER BY open_time_ms ASC",
                (clean, str(market)),
            ).fetchall()
            if not rows:
                return pd.DataFrame()
            frame = pd.DataFrame([dict(row) for row in rows])
            frame = frame.set_index("open_time_ms").sort_index()
            frame.index = frame.index.astype("int64")
            return frame[~frame.index.duplicated(keep="last")]

        return self._execute(run, write=False, fallback=pd.DataFrame())

    def load_all_klines(self) -> dict[str, dict[str, pd.DataFrame]]:
        """Все klines разом: {"spot": {symbol: frame}, "futures": {symbol: frame}}."""
        rows = self._execute(
            lambda conn: [
                dict(row)
                for row in conn.execute(
                    "SELECT symbol, market, open_time_ms, open, high, low, close, "
                    "quote_volume FROM klines ORDER BY symbol, market, open_time_ms ASC"
                ).fetchall()
            ],
            write=False,
            fallback=[],
        )
        out: dict[str, dict[str, pd.DataFrame]] = {"spot": {}, "futures": {}}
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            key = (str(row["market"]), str(row["symbol"]))
            buckets.setdefault(key, []).append(row)
        for (market, symbol), items in buckets.items():
            frame = pd.DataFrame(items)
            frame = frame.set_index("open_time_ms").sort_index()
            frame.index = frame.index.astype("int64")
            out.setdefault(market, {})[symbol] = frame[
                ~frame.index.duplicated(keep="last")
            ]
        return out

    def upsert_klines(
        self,
        symbol: str,
        market: str,
        frame: pd.DataFrame | None,
        *,
        now_ms: int,
        step_ms: int = 86_400_000,
    ) -> bool:
        """Вставляет/обновляет дневные свечи и подрезает хвост до max_bars."""
        if frame is None or frame.empty or "close" not in frame.columns:
            return False
        clean_symbol = str(symbol).strip().upper()
        clean_market = "spot" if str(market) == "spot" else "futures"
        now = int(now_ms)
        step = max(1, int(step_ms))
        work = frame[~frame.index.duplicated(keep="last")].sort_index()
        ts = pd.to_numeric(pd.Series(work.index), errors="coerce").to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        columns: dict[str, np.ndarray] = {}
        for name in ("open", "high", "low", "close", "quote_volume"):
            if name in work.columns:
                values = pd.to_numeric(work[name], errors="coerce").to_numpy(
                    dtype=np.float64, na_value=np.nan
                )
            else:
                values = np.full(len(work), np.nan, dtype=np.float64)
            columns[name] = values
        mask = np.isfinite(ts)
        for name in ("high", "low", "close", "quote_volume"):
            mask &= np.isfinite(columns[name])
        if not mask.any():
            return False
        ts_i = (ts[mask] // step * step).astype(np.int64)
        close = columns["close"][mask]
        high = columns["high"][mask]
        low = columns["low"][mask]
        open_ = columns["open"][mask]
        open_ = np.where(np.isfinite(open_), open_, close)
        quote_volume = columns["quote_volume"][mask]
        rows = [
            (
                clean_symbol,
                clean_market,
                int(ts_i[i]),
                float(open_[i]),
                float(high[i]),
                float(low[i]),
                float(close[i]),
                float(quote_volume[i]),
                now,
            )
            for i in range(len(ts_i))
        ]

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO klines(symbol, market, open_time_ms, open, high, low, "
                "close, quote_volume, updated_at_ms) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol, market, open_time_ms) DO UPDATE SET "
                "open=excluded.open, high=excluded.high, low=excluded.low, "
                "close=excluded.close, quote_volume=excluded.quote_volume, "
                "updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM klines WHERE symbol=? AND market=?",
                (clean_symbol, clean_market),
            ).fetchone()["c"]
            if count > self._max_bars:
                conn.execute(
                    "DELETE FROM klines WHERE symbol=? AND market=? AND open_time_ms IN ("
                    "SELECT open_time_ms FROM klines WHERE symbol=? AND market=? "
                    "ORDER BY open_time_ms DESC LIMIT -1 OFFSET ?)",
                    (
                        clean_symbol,
                        clean_market,
                        clean_symbol,
                        clean_market,
                        self._max_bars,
                    ),
                )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def kline_bounds(self, symbol: str, market: str) -> tuple[int | None, int | None]:
        """(first_ms, last_ms) сохранённых свечей символа/рынка."""
        clean = str(symbol).strip().upper()

        def run(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
            row = conn.execute(
                "SELECT MIN(open_time_ms) AS a, MAX(open_time_ms) AS b "
                "FROM klines WHERE symbol=? AND market=?",
                (clean, str(market)),
            ).fetchone()
            if row is None or row["a"] is None:
                return None, None
            return int(row["a"]), int(row["b"])

        return self._execute(run, write=False, fallback=(None, None))

    # -------------------- UNIVERSE --------------------

    def save_universe(self, universe: list[UniverseCoin], *, now_ms: int) -> bool:
        if not universe:
            return False
        now = int(now_ms)
        rows = [
            (
                coin.symbol,
                coin.base_asset,
                coin.tier,
                int(coin.rank),
                coin.market_cap_usd,
                float(coin.quote_volume_24h_usd),
                int(coin.has_spot),
                int(coin.has_futures),
                coin.rank_source,
                now,
            )
            for coin in universe
        ]

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO universe(symbol, base_asset, tier, rank, market_cap_usd, "
                "quote_volume_24h_usd, has_spot, has_futures, rank_source, updated_at_ms) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET base_asset=excluded.base_asset, "
                "tier=excluded.tier, rank=excluded.rank, "
                "market_cap_usd=excluded.market_cap_usd, "
                "quote_volume_24h_usd=excluded.quote_volume_24h_usd, "
                "has_spot=excluded.has_spot, has_futures=excluded.has_futures, "
                "rank_source=excluded.rank_source, updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            keep = [coin.symbol for coin in universe]
            placeholders = ",".join("?" for _ in keep)
            conn.execute(
                f"DELETE FROM universe WHERE symbol NOT IN ({placeholders})", keep
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def load_universe(self) -> list[UniverseCoin]:
        def run(conn: sqlite3.Connection) -> list[UniverseCoin]:
            rows = conn.execute(
                "SELECT symbol, base_asset, tier, rank, market_cap_usd, "
                "quote_volume_24h_usd, has_spot, has_futures, rank_source "
                "FROM universe ORDER BY rank ASC, symbol ASC"
            ).fetchall()
            return [
                UniverseCoin(
                    symbol=str(row["symbol"]),
                    base_asset=str(row["base_asset"]),
                    rank=int(row["rank"]),
                    tier=str(row["tier"]),
                    market_cap_usd=(
                        float(row["market_cap_usd"])
                        if row["market_cap_usd"] is not None
                        else None
                    ),
                    quote_volume_24h_usd=float(row["quote_volume_24h_usd"]),
                    has_spot=bool(row["has_spot"]),
                    has_futures=bool(row["has_futures"]),
                    rank_source=str(row["rank_source"]),
                )
                for row in rows
            ]

        return list(self._execute(run, write=False, fallback=[]))

    # -------------------- STABLECOIN MCAP --------------------

    def upsert_stablecoin_series(
        self, series: pd.Series | None, *, now_ms: int
    ) -> bool:
        if series is None or len(series) == 0:
            return False
        clean = pd.to_numeric(series, errors="coerce")
        clean = clean[np.isfinite(clean.to_numpy(dtype=np.float64, na_value=np.nan))]
        if clean.empty:
            return False
        clean = clean.groupby(level=0).last().sort_index()
        ts = clean.index.to_numpy(dtype=np.int64)
        values = clean.to_numpy(dtype=np.float64)
        now = int(now_ms)
        rows = [
            (int(ts[i]), float(values[i]), now) for i in range(len(ts))
        ]

        def run(conn: sqlite3.Connection) -> bool:
            conn.executemany(
                "INSERT INTO stablecoin_mcap(ts_ms, total_usd, updated_at_ms) "
                "VALUES(?,?,?) ON CONFLICT(ts_ms) DO UPDATE SET "
                "total_usd=excluded.total_usd, updated_at_ms=excluded.updated_at_ms",
                rows,
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def load_stablecoin_series(self) -> pd.Series:
        def run(conn: sqlite3.Connection) -> pd.Series:
            rows = conn.execute(
                "SELECT ts_ms, total_usd FROM stablecoin_mcap ORDER BY ts_ms ASC"
            ).fetchall()
            if not rows:
                return pd.Series(dtype=float)
            index = np.array([int(r["ts_ms"]) for r in rows], dtype=np.int64)
            values = np.array([float(r["total_usd"]) for r in rows], dtype=np.float64)
            return pd.Series(values, index=index, dtype=float).sort_index()

        return self._execute(run, write=False, fallback=pd.Series(dtype=float))

    # -------------------- DERIV / MACRO SNAPSHOTS --------------------

    def upsert_deriv_snapshot(
        self,
        day_ms: int,
        *,
        btc_funding_apr: float | None,
        alt_funding_apr_median: float | None,
        alt_funding_high_pct: float | None,
        btc_oi_usd: float | None,
        alt_oi_usd: float | None,
        alt_oi_share: float | None,
        now_ms: int,
    ) -> bool:
        def _clean(value: float | None) -> float | None:
            if value is None:
                return None
            number = float(value)
            return number if np.isfinite(number) else None

        def run(conn: sqlite3.Connection) -> bool:
            conn.execute(
                "INSERT INTO deriv_snapshots(day_ms, btc_funding_apr, "
                "alt_funding_apr_median, alt_funding_high_pct, btc_oi_usd, "
                "alt_oi_usd, alt_oi_share, updated_at_ms) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(day_ms) DO UPDATE SET "
                "btc_funding_apr=excluded.btc_funding_apr, "
                "alt_funding_apr_median=excluded.alt_funding_apr_median, "
                "alt_funding_high_pct=excluded.alt_funding_high_pct, "
                "btc_oi_usd=excluded.btc_oi_usd, alt_oi_usd=excluded.alt_oi_usd, "
                "alt_oi_share=excluded.alt_oi_share, "
                "updated_at_ms=excluded.updated_at_ms",
                (
                    int(day_ms),
                    _clean(btc_funding_apr),
                    _clean(alt_funding_apr_median),
                    _clean(alt_funding_high_pct),
                    _clean(btc_oi_usd),
                    _clean(alt_oi_usd),
                    _clean(alt_oi_share),
                    int(now_ms),
                ),
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def load_deriv_series(self) -> pd.DataFrame:
        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            rows = conn.execute(
                "SELECT day_ms, btc_funding_apr, alt_funding_apr_median, "
                "alt_funding_high_pct, btc_oi_usd, alt_oi_usd, alt_oi_share "
                "FROM deriv_snapshots ORDER BY day_ms ASC"
            ).fetchall()
            if not rows:
                return pd.DataFrame()
            frame = pd.DataFrame([dict(row) for row in rows])
            frame = frame.set_index("day_ms").sort_index()
            frame.index = frame.index.astype("int64")
            return frame

        return self._execute(run, write=False, fallback=pd.DataFrame())

    def upsert_macro_snapshot(
        self,
        day_ms: int,
        *,
        btc_d: float | None,
        eth_d: float | None,
        btc_d_ex_stables: float | None,
        now_ms: int,
    ) -> bool:
        def _clean(value: float | None) -> float | None:
            if value is None:
                return None
            number = float(value)
            return number if np.isfinite(number) else None

        def run(conn: sqlite3.Connection) -> bool:
            conn.execute(
                "INSERT INTO macro_snapshots(day_ms, btc_d, eth_d, btc_d_ex_stables, "
                "updated_at_ms) VALUES(?,?,?,?,?) "
                "ON CONFLICT(day_ms) DO UPDATE SET btc_d=excluded.btc_d, "
                "eth_d=excluded.eth_d, btc_d_ex_stables=excluded.btc_d_ex_stables, "
                "updated_at_ms=excluded.updated_at_ms",
                (
                    int(day_ms),
                    _clean(btc_d),
                    _clean(eth_d),
                    _clean(btc_d_ex_stables),
                    int(now_ms),
                ),
            )
            conn.commit()
            return True

        return bool(self._execute(run, write=True, fallback=False))

    def load_macro_series(self) -> pd.DataFrame:
        def run(conn: sqlite3.Connection) -> pd.DataFrame:
            rows = conn.execute(
                "SELECT day_ms, btc_d, eth_d, btc_d_ex_stables "
                "FROM macro_snapshots ORDER BY day_ms ASC"
            ).fetchall()
            if not rows:
                return pd.DataFrame()
            frame = pd.DataFrame([dict(row) for row in rows])
            frame = frame.set_index("day_ms").sort_index()
            frame.index = frame.index.astype("int64")
            return frame

        return self._execute(run, write=False, fallback=pd.DataFrame())

