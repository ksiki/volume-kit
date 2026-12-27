"""Тесты сетапов (MFE/MAE, R:R, без выжившего) и SQLite-архива."""

from __future__ import annotations

import pandas as pd
import pytest

from app.services.oi_regime.engine import trap_level_candidates
from app.services.oi_regime.models import CandleBar, RegimeParams
from app.services.oi_regime.setups import (
    compute_setup_stats,
    evaluate_rr,
    trade_extremes,
)
from app.services.store.oi_store import OiStore
from app.services.store.repository import OiStoreRepository, open_repository


def make_bar(
    index: int,
    *,
    open_: float = 100.0,
    high: float = 102.0,
    low: float = 98.0,
    close: float = 101.0,
    atr14: float | None = 1.0,
    z_doi: float | None = 0.0,
    z_fut: float | None = 0.0,
    is_anomaly: bool = False,
    regime_key: str | None = None,
    has_oi: bool = True,
    is_live: bool = False,
) -> CandleBar:
    open_time = 1_700_000_000_000 + index * 3_600_000
    return CandleBar(
        open_time_ms=open_time,
        close_time_ms=open_time + 3_600_000 - 1,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume_base=1000.0,
        taker_buy_base=500.0,
        fut_delta=10.0,
        spot_available=False,
        spot_delta=None,
        delta_oi_total=100.0,
        is_live=is_live,
        live_start_estimated=False,
        is_warmup=False,
        has_oi=has_oi,
        z_doi=z_doi,
        z_fut_delta=z_fut,
        z_spot_delta=None,
        regime_key=regime_key,
        regime_label=regime_key,
        marker=None,
        color="#10B981" if regime_key else None,
        is_anomaly=is_anomaly,
        is_absorption=False,
        absorption_side=None,
        absorption_reason=None,
        spot_status="UNAVAILABLE",
        delta_oi_pct=0.1,
        atr14=atr14,
    )


# ==================== MFE / MAE / R:R ====================


def test_trade_extremes_invariants_long_and_short() -> None:
    long_res = trade_extremes(100.0, "LONG", max_high=110.0, min_low=95.0, exit_close=105.0)
    assert long_res is not None
    mfe, mae, close = long_res
    assert mfe >= 0.0 and mae <= 0.0
    assert mfe == pytest.approx(10.0)
    assert mae == pytest.approx(-5.0)
    assert close == pytest.approx(5.0)

    short_res = trade_extremes(100.0, "SHORT", max_high=110.0, min_low=95.0, exit_close=105.0)
    assert short_res is not None
    mfe_s, mae_s, close_s = short_res
    assert mfe_s >= 0.0 and mae_s <= 0.0
    assert mfe_s == pytest.approx(5.0)
    assert mae_s == pytest.approx(-10.0)
    assert close_s == pytest.approx(-5.0)

    # Цена не пошла в плюс — MFE ровно 0, не отрицательный
    flat = trade_extremes(100.0, "LONG", max_high=99.0, min_low=95.0, exit_close=97.0)
    assert flat is not None and flat[0] == 0.0
    invalid = trade_extremes(0.0, "LONG", 10.0, 5.0, 7.0)
    assert invalid is None


def test_evaluate_rr_conservative_sl_tie_breaker() -> None:
    bars = [
        make_bar(0, open_=99.0, high=101.0, low=98.5, close=100.0, atr14=2.0),
        # На одной свече задеты и SL (<=98), и TP (>=103): засчитывается SL
        make_bar(1, open_=100.0, high=104.0, low=97.0, close=103.5, atr14=2.0),
        make_bar(2, open_=103.0, high=105.0, low=102.0, close=104.0, atr14=2.0),
    ]
    result = evaluate_rr(bars, anchor_pos=0, side="LONG", rr=1.5, max_horizon=2)
    assert result == ("sl", -1.0)

    # Без касания SL на той же свече — TP
    bars_tp = [
        make_bar(0, open_=99.0, high=101.0, low=98.5, close=100.0, atr14=2.0),
        make_bar(1, open_=100.0, high=104.0, low=99.5, close=103.5, atr14=2.0),
        make_bar(2, open_=103.0, high=105.0, low=102.0, close=104.0, atr14=2.0),
    ]
    assert evaluate_rr(bars_tp, anchor_pos=0, side="LONG", rr=1.5, max_horizon=2) == (
        "tp",
        1.5,
    )

    # Нет ATR — R-метрики пропускаются
    bars_no_atr = [
        make_bar(0, close=100.0, atr14=None),
        make_bar(1, close=101.0, atr14=1.0),
        make_bar(2, close=102.0, atr14=1.0),
    ]
    assert evaluate_rr(bars_no_atr, 0, "LONG", 1.5, 2) is None


def test_setup_stats_include_mitigated_trap_zones_no_survivorship() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(0, regime_key="LONG_BUILD", is_anomaly=True, z_doi=4.0, low=99.0, close=100.5),
        # Позже цена пробивает поддержку — зона митигирована, но должна попасть в статистику
        make_bar(1, open_=100.0, high=100.2, low=94.0, close=95.0),
        make_bar(2, open_=95.0, high=96.0, low=94.0, close=95.5),
        make_bar(3, open_=95.5, high=96.5, low=95.0, close=96.0),
        make_bar(4, open_=96.0, high=97.0, low=95.5, close=96.5),
    ]
    levels = trap_level_candidates(bars, params)
    assert len(levels) == 1 and levels[0].is_mitigated is True

    stats = compute_setup_stats(bars, params, horizons=(2,))
    trap_rows = stats.rows_for("trap_formation")
    by_key = {row.key: row for row in trap_rows}
    assert "trap_form_build_support" in by_key
    assert by_key["trap_form_build_support"].count == 1


# ==================== SQLITE-АРХИВ ====================


def _bars_frame(
    index: list[int],
    *,
    oi_end: float | None = 1000.0,
    close: float = 100.0,
    is_closed: bool = True,
) -> pd.DataFrame:
    data = {
        "open": [100.0] * len(index),
        "high": [101.0] * len(index),
        "low": [99.0] * len(index),
        "close": [close] * len(index),
        "oi_binance_start": [900.0] * len(index),
        "oi_binance_end": [oi_end] * len(index),
        "is_closed": [is_closed] * len(index),
    }
    frame = pd.DataFrame(data, index=pd.Index(index, name="open_time_ms"))
    return frame


def test_oi_store_upsert_is_idempotent(tmp_path) -> None:
    store = OiStore(tmp_path / "oi.sqlite")
    frame = _bars_frame([1_000, 2_000])
    assert store.upsert_bars("BTCUSDT", "1h", frame) == 2
    first = store.read_bars("BTCUSDT", "1h")
    assert len(first) == 2
    assert list(first.index) == [1_000, 2_000]

    # Повторная запись тех же баров не плодит дубликаты
    assert store.upsert_bars("BTCUSDT", "1h", frame) == 2
    second = store.read_bars("BTCUSDT", "1h")
    assert len(second) == 2
    assert second["close"].tolist() == pytest.approx([100.0, 100.0])
    assert second["oi_binance_end"].tolist() == pytest.approx([1000.0, 1000.0])

    # Другой тикер/ТФ хранятся изолированно
    assert store.upsert_bars("ETHUSDT", "15m", frame) == 2
    assert len(store.read_bars("BTCUSDT", "1h")) == 2
    assert len(store.read_bars("ETHUSDT", "15m")) == 2
    first_ts, last_ts, oi_bars, total_bars = store.get_oi_coverage("BTCUSDT", "1h")
    assert (first_ts, last_ts, oi_bars, total_bars) == (1_000, 2_000, 2, 2)


def test_oi_store_protects_oi_and_closed_bars_from_overwrite(tmp_path) -> None:
    store = OiStore(tmp_path / "oi.sqlite")
    store.upsert_bars("BTCUSDT", "1h", _bars_frame([1_000, 2_000]))

    # Live-бар с NULL OI не затирает закрытый бар и сохранённый OI
    live_frame = _bars_frame([1_000, 2_000], oi_end=None, close=55.0, is_closed=False)
    store.upsert_bars("BTCUSDT", "1h", live_frame)
    bars = store.read_bars("BTCUSDT", "1h")
    assert bars["close"].tolist() == pytest.approx([100.0, 100.0])
    assert bars["oi_binance_end"].tolist() == pytest.approx([1000.0, 1000.0])
    assert bars["is_closed"].tolist() == [1, 1]

    # Закрытый бар с NULL OI: обычные поля обновляются, OI остаётся
    closed_frame = _bars_frame([1_000], oi_end=None, close=120.0, is_closed=True)
    store.upsert_bars("BTCUSDT", "1h", closed_frame)
    bars = store.read_bars("BTCUSDT", "1h")
    row = bars.loc[1_000]
    assert float(row["close"]) == pytest.approx(120.0)
    assert float(row["oi_binance_end"]) == pytest.approx(1000.0)


# ==================== РЕПОЗИТОРИЙ ====================


def test_repository_facade_read_methods(tmp_path) -> None:
    store = OiStore(tmp_path / "oi.sqlite")
    store.upsert_bars("BTCUSDT", "1h", _bars_frame([1_000, 2_000]))
    store.upsert_setups(
        "BTCUSDT",
        "1h",
        "hash1",
        setups=[
            {
                "setup_id": "old",
                "kind": "regime_LONG_BUILD",
                "direction": "LONG",
                "anchor_time_ms": 1_000,
            },
            {
                "setup_id": "new",
                "kind": "regime_SHORT_BUILD",
                "direction": "SHORT",
                "anchor_time_ms": 2_000,
            },
        ],
        outcomes=[],
    )
    repo = OiStoreRepository(store)
    from app.services.store.repository import BarsRepository

    assert isinstance(repo, BarsRepository)
    assert repo.path == store.path
    assert len(repo.read_bars("BTCUSDT", "1h")) == 2
    assert repo.get_oi_coverage("BTCUSDT", "1h") == (1_000, 2_000, 2, 2)

    latest = repo.get_latest_setups("BTCUSDT", "1h", limit=1)
    assert len(latest) == 1
    assert latest.iloc[0]["setup_id"] == "new"

    all_setups = repo.get_latest_setups("BTCUSDT", "1h", limit=10)
    assert list(all_setups["setup_id"]) == ["new", "old"]

    # Фабрика по явному пути создаёт отдельный репозиторий
    other = open_repository(tmp_path / "oi.sqlite")
    assert other.path == tmp_path / "oi.sqlite"
    assert len(other.read_bars("BTCUSDT", "1h")) == 2
