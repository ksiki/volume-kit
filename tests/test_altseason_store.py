"""Тесты SQLite-хранилища Altseason: roundtrip, WAL, self-heal, многопоточность."""

from __future__ import annotations

import threading

import numpy as np
import pandas as pd

from app.services.altseason.models import UniverseCoin
from app.services.altseason.store import AltseasonStore, close_thread_connection

DAY_MS = 86_400_000


def _frame(n: int = 10, start: int = 1_700_000_000_000 // DAY_MS * DAY_MS) -> pd.DataFrame:
    index = np.array([start + i * DAY_MS for i in range(n)], dtype=np.int64)
    return pd.DataFrame(
        {
            "open": np.linspace(100.0, 110.0, n),
            "high": np.linspace(101.0, 112.0, n),
            "low": np.linspace(99.0, 108.0, n),
            "close": np.linspace(100.5, 111.0, n),
            "quote_volume": np.full(n, 1_000_000.0),
        },
        index=index,
    )


def _coin(symbol: str = "SOLUSDT", tier: str = "major", rank: int = 1) -> UniverseCoin:
    return UniverseCoin(
        symbol=symbol,
        base_asset=symbol[:-4],
        rank=rank,
        tier=tier,
        market_cap_usd=1e9,
        quote_volume_24h_usd=5e7,
        has_spot=True,
        has_futures=True,
        rank_source="coingecko",
    )


def test_klines_roundtrip_and_bounds(tmp_path) -> None:
    store = AltseasonStore(cache_dir=tmp_path)
    frame = _frame(12)
    assert store.upsert_klines("SOLUSDT", "spot", frame, now_ms=frame.index[-1] + DAY_MS)
    loaded = store.load_klines("SOLUSDT", "spot")
    assert len(loaded) == 12
    assert list(loaded.columns) == [
        "open",
        "high",
        "low",
        "close",
        "quote_volume",
    ]
    first, last = store.kline_bounds("SOLUSDT", "spot")
    assert first == int(frame.index[0])
    assert last == int(frame.index[-1])
    assert store.load_klines("NOPE", "spot").empty

    store.upsert_klines("BTCUSDT", "futures", frame, now_ms=frame.index[-1])
    all_k = store.load_all_klines()
    assert "SOLUSDT" in all_k["spot"]
    assert "BTCUSDT" in all_k["futures"]
    store.close_thread_connection()


def test_universe_roundtrip_and_prune(tmp_path) -> None:
    store = AltseasonStore(cache_dir=tmp_path)
    coins = [_coin("SOLUSDT", "major", 1), _coin("LINKUSDT", "mid", 2)]
    assert store.save_universe(coins, now_ms=1)
    loaded = store.load_universe()
    assert [c.symbol for c in loaded] == ["SOLUSDT", "LINKUSDT"]
    assert loaded[1].tier == "mid"
    # повторное сохранение меньшего списка удаляет старые символы
    store.save_universe([_coin("SOLUSDT", "major", 1)], now_ms=2)
    assert [c.symbol for c in store.load_universe()] == ["SOLUSDT"]
    store.close_thread_connection()


def test_stablecoin_and_snapshots_roundtrip(tmp_path) -> None:
    store = AltseasonStore(cache_dir=tmp_path)
    base = 1_700_000_000_000 // DAY_MS * DAY_MS
    series = pd.Series(
        [1.0e11, 1.01e11, 1.02e11],
        index=np.array([base, base + DAY_MS, base + 2 * DAY_MS], dtype=np.int64),
    )
    assert store.upsert_stablecoin_series(series, now_ms=base)
    loaded = store.load_stablecoin_series()
    assert len(loaded) == 3
    assert loaded.iloc[-1] == 1.02e11

    store.upsert_deriv_snapshot(
        base,
        btc_funding_apr=5.0,
        alt_funding_apr_median=15.0,
        alt_funding_high_pct=30.0,
        btc_oi_usd=1e9,
        alt_oi_usd=2e9,
        alt_oi_share=2.0 / 3.0,
        now_ms=base,
    )
    deriv = store.load_deriv_series()
    assert len(deriv) == 1
    assert deriv.iloc[0]["alt_oi_share"] == 2.0 / 3.0

    store.upsert_macro_snapshot(
        base, btc_d=55.0, eth_d=12.0, btc_d_ex_stables=65.0, now_ms=base
    )
    macro = store.load_macro_series()
    assert float(macro.iloc[0]["btc_d_ex_stables"]) == 65.0
    store.close_thread_connection()


def test_self_heal_on_corrupt_db(tmp_path) -> None:
    db_path = tmp_path / "altseason.sqlite3"
    db_path.write_bytes(b"this is not a sqlite database at all" * 10)
    warnings: list[str] = []
    store = AltseasonStore(cache_dir=tmp_path, on_warning=warnings.append)
    # первое обращение провоцирует quick_check -> recover -> новая БД
    assert store.set_meta("k", "v") is True
    assert store.get_meta("k") == "v"
    assert any("Altseason" in w for w in warnings)
    backups = list(tmp_path.glob("altseason.sqlite3.corrupt-*"))
    assert backups, "повреждённый файл должен быть переименован"
    store.close_thread_connection()


def test_concurrent_writes_from_two_threads(tmp_path) -> None:
    errors: list[BaseException] = []
    ready = threading.Barrier(2)

    def worker(symbol: str) -> None:
        try:
            store = AltseasonStore(cache_dir=tmp_path)
            frame = _frame(30)
            ready.wait(timeout=5)
            for _ in range(3):
                store.upsert_klines(symbol, "spot", frame, now_ms=frame.index[-1])
            store.close_thread_connection()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("SOLUSDT",)),
        threading.Thread(target=worker, args=("LINKUSDT",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors, errors
    store = AltseasonStore(cache_dir=tmp_path)
    assert len(store.load_klines("SOLUSDT", "spot")) == 30
    assert len(store.load_klines("LINKUSDT", "spot")) == 30
    store.close_thread_connection()
    close_thread_connection()
