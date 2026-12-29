"""Тесты Stage 5A CVD & OI Flow.

Покрытие:
* step-free pairwise ΔOI и двунаправленная сегментная сшивка oi_total/oi_usd_total
  (поздний вход OKX, временная потеря биржи на live-баре, внутренняя дыра);
* нативный USD-агрегат (Bybit исключён);
* `exhausted` у клиентов OI vs упор в max_pages + одноразовая SQLite-миграция
  `oi_backfill_logic`;
* CVD-якоря: недельный сброс (пн 00:00 UTC) и `rebase_visible` (NaN-safe,
  нулевой пересчёт движка при pan/zoom);
* Bar Delta LOD (сохранение обоих выбросов колонки) и offscreen-рендер
  `line_delta` + `oi_unit="usd"` + `visible` + частичное покрытие;
* СКМ-линейка: drag > 4px и click-to-click, сохранение активного инструмента,
  0 пересборок базового QPixmap;
* Measure HUD в USD vs coin;
* компоновка тулбара на 1000/1200 px, отсутствие чипа «Линейка»,
  меню «Слои ▾» и персистентность настроек.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.fetcher import DashboardFetcher
from app.services.cvd_oi_flow.models import DashboardParams, DashboardRaw
from app.services.cvd_oi_flow.store import (
    OI_BACKFILL_LOGIC_VERSION,
    CvdOiStore,
)
from app.services.market_data.api_client import MarketDataClient
from app.services.market_data.api_models import OIHistoryResult
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.cvd_anchor import rebase_visible
from app.tools.cvd_oi_flow.lod import decimate_histogram

STEP = 3_600_000
NOW = (1_700_000_000_000 // STEP) * STEP + STEP // 2
LIVE_OPEN = (NOW // STEP) * STEP


def _params(n_closed: int, **overrides) -> DashboardParams:
    base = DashboardParams(
        timeframe="1h",
        history_bars=n_closed + 5,
        visible_bars=n_closed + 5,
    )
    return replace(base, **overrides) if overrides else base


def _opens(n_closed: int) -> np.ndarray:
    return LIVE_OPEN - np.arange(n_closed, -1, -1, dtype=np.int64) * STEP


def _frame(opens: np.ndarray, start_price: float = 100.0) -> pd.DataFrame:
    n = len(opens)
    base = start_price + np.arange(n, dtype=np.float64) * 0.5
    return pd.DataFrame(
        {
            "open": base,
            "high": base + 1.0,
            "low": base - 1.0,
            "close": base + 0.25,
            "volume": np.full(n, 10.0),
            "quote_volume": base * 10.0,
            "taker_buy": np.full(n, 6.0),
            "taker_buy_quote": base * 6.0,
        },
        index=pd.Index(opens, dtype="int64"),
    )


def _series(values, opens) -> pd.Series:
    arr = np.asarray(values, dtype=np.float64)
    return pd.Series(
        arr, index=pd.Index(np.asarray(opens, dtype=np.int64), dtype="int64")
    )


def _raw(
    *,
    n_closed: int,
    oi: dict[str, pd.Series] | None = None,
    oi_usd: dict[str, pd.Series] | None = None,
    live_oi: dict[str, float | None] | None = None,
    live_oi_usd: dict[str, float | None] | None = None,
) -> DashboardRaw:
    opens = _opens(n_closed)
    return DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=_frame(opens),
        spot_klines=_frame(opens),
        spot_available=True,
        spot_symbol="BTCUSDT",
        oi_by_exchange=oi or {},
        oi_available={ex: True for ex in (oi or {})},
        live_oi_by_exchange=live_oi or {},
        funding_series=None,
        premium=None,
        enabled_exchanges=tuple((oi or {}).keys()) or ("binance",),
        fetched_at_ms=NOW,
        oi_usd_by_exchange=oi_usd or {},
        live_oi_usd_by_exchange=live_oi_usd or {},
        anchor_open_ms=int(opens[0]),
    )


# ==================== OI-АГРЕГАЦИЯ ====================


def test_step_free_delta_chain_and_okx_late_join_boundary() -> None:
    n_closed = 59
    opens = _opens(n_closed)
    m = len(opens)
    binance = 100.0 + np.arange(m, dtype=float) * 1.0
    bybit = 50.0 + np.arange(m, dtype=float) * 0.5
    join = 40
    okx_vals = 30.0 + np.arange(m - join, dtype=float) * 0.25
    raw = _raw(
        n_closed=n_closed,
        oi={
            "binance": _series(binance, opens),
            "bybit": _series(bybit, opens),
            "okx": _series(okx_vals, opens[join:]),
        },
    )
    bundle = build_dashboard_bundle(raw, _params(n_closed))
    assert len(bundle.times_ms) == m
    delta = bundle.oi_delta
    total = bundle.oi_total
    assert np.isnan(delta[0])
    np.testing.assert_allclose(delta[1 : join + 1], 1.5, atol=1e-9)
    # На баре входа OKX его уровень НЕ входит в дельту — ступеньки нет.
    assert delta[join] == pytest.approx(
        (binance[join] - binance[join - 1]) + (bybit[join] - bybit[join - 1])
    )
    assert np.nanmax(np.abs(delta[1:])) == pytest.approx(1.75)
    # Сшивка непрерывна на всём протяжении.
    np.testing.assert_allclose(total[1:] - total[:-1], delta[1:], atol=1e-9)
    # Трейлинговое полное покрытие == точная raw-сумма бит-в-бит.
    np.testing.assert_allclose(
        total[join:], binance[join:] + bybit[join:] + okx_vals, rtol=0, atol=1e-9
    )
    # Левее входа OKX — непрерывное продолжение с условным уровнем OKX.
    assert total[join - 1] == pytest.approx(
        binance[join - 1] + bybit[join - 1] + okx_vals[0]
    )
    np.testing.assert_array_equal(
        bundle.oi_coverage_count[:join], np.full(join, 2, dtype=np.uint8)
    )
    np.testing.assert_array_equal(
        bundle.oi_coverage_count[join:], np.full(m - join, 3, dtype=np.uint8)
    )
    assert bundle.oi_partial_before_ms == int(bundle.times_ms[join])
    assert bundle.oi_exchange_from_ms["okx"] == int(bundle.times_ms[join])
    assert bundle.oi_exchange_from_ms["binance"] == int(bundle.times_ms[0])
    # Сырые per-exchange ряды не изменены.
    np.testing.assert_allclose(bundle.oi_by_exchange["okx"][join:], okx_vals)
    assert np.isnan(bundle.oi_by_exchange["okx"][join - 1])


def test_temporary_live_bar_exchange_drop_keeps_history_anchored() -> None:
    n_closed = 40
    opens = _opens(n_closed)
    m = len(opens)  # последний бар — live
    binance = 100.0 + np.arange(m, dtype=float) * 1.0
    bybit = 50.0 + np.arange(m, dtype=float) * 0.5
    okx_closed = 30.0 + np.arange(m - 1, dtype=float) * 0.25
    raw = _raw(
        n_closed=n_closed,
        oi={
            "binance": _series(binance, opens),
            "bybit": _series(bybit, opens),
            "okx": _series(okx_closed, opens[:-1]),
        },
        live_oi={
            "binance": float(binance[-1]),
            "bybit": float(bybit[-1]),
            "okx": None,
        },
    )
    bundle = build_dashboard_bundle(raw, _params(n_closed))
    total = bundle.oi_total
    delta = bundle.oi_delta
    # Якорь — последний бар максимального покрытия (n-2), хвост досшит вперёд.
    raw_sum_live = binance[-1] + bybit[-1]
    assert np.isfinite(total[-1])
    assert total[-1] - raw_sum_live == pytest.approx(okx_closed[-1])
    # История до live-бара не изменилась (полное покрытие == raw-сумма).
    np.testing.assert_allclose(
        total[:-1], binance[:-1] + bybit[:-1] + okx_closed, atol=1e-9
    )
    assert delta[-1] == pytest.approx(1.5)  # OKX на live-баре не конечен
    assert total[-1] - total[-2] == pytest.approx(delta[-1])
    assert int(bundle.oi_coverage_count[-1]) == 2
    assert int(bundle.oi_coverage_count[-2]) == 3
    assert bundle.oi_partial_before_ms is None


def test_internal_gap_propagates_through_segments() -> None:
    n_closed = 59
    opens = _opens(n_closed)
    m = len(opens)
    binance = 100.0 + np.arange(m, dtype=float) * 1.0
    bybit = 50.0 + np.arange(m, dtype=float) * 0.5
    gap = 20
    join = 30
    bin_ts = np.delete(opens, gap)
    bin_vals = np.delete(binance, gap)
    okx_vals = 30.0 + np.arange(m - join, dtype=float) * 0.25
    raw = _raw(
        n_closed=n_closed,
        oi={
            "binance": _series(bin_vals, bin_ts),
            "bybit": _series(bybit, opens),
            "okx": _series(okx_vals, opens[join:]),
        },
    )
    bundle = build_dashboard_bundle(raw, _params(n_closed))
    total = bundle.oi_total
    assert np.isnan(total[gap])
    assert np.isnan(bundle.oi_by_exchange["binance"][gap])
    # Первый сегмент (0..gap-1, покрытие 2) сохранён и равен raw-сумме.
    np.testing.assert_allclose(
        total[:gap], binance[:gap] + bybit[:gap], atol=1e-9
    )
    # Второй сегмент сшивается от полного хвоста — на gap+1 нет ступеньки OKX.
    assert total[gap + 1] == pytest.approx(
        binance[gap + 1] + bybit[gap + 1] + okx_vals[0]
    )
    np.testing.assert_allclose(
        total[join:], binance[join:] + bybit[join:] + okx_vals, atol=1e-9
    )
    assert bundle.oi_partial_before_ms == int(bundle.times_ms[join])


def test_usd_aggregate_is_native_and_excludes_bybit() -> None:
    n_closed = 59
    opens = _opens(n_closed)
    m = len(opens)
    bin_coin = 100.0 + np.arange(m, dtype=float) * 1.0
    bin_usd = bin_coin * 1000.0
    byb_coin = 50.0 + np.arange(m, dtype=float) * 0.5
    join = 40
    okx_coin = 30.0 + np.arange(m - join, dtype=float) * 0.25
    okx_usd = okx_coin * 900.0
    raw = _raw(
        n_closed=n_closed,
        oi={
            "binance": _series(bin_coin, opens),
            "bybit": _series(byb_coin, opens),
            "okx": _series(okx_coin, opens[join:]),
        },
        oi_usd={
            "binance": _series(bin_usd, opens),
            "okx": _series(okx_usd, opens[join:]),
        },
    )
    bundle = build_dashboard_bundle(raw, _params(n_closed))
    assert bundle.oi_usd_active_exchanges == ["binance", "okx"]
    assert set(bundle.oi_usd_by_exchange) == {"binance", "okx"}
    assert "bybit" not in bundle.oi_usd_by_exchange
    total_usd = bundle.oi_usd_total
    delta_usd = bundle.oi_delta_usd
    assert np.isfinite(total_usd).all()
    np.testing.assert_allclose(delta_usd[1 : join + 1], 1000.0, atol=1e-6)
    assert delta_usd[join] == pytest.approx(bin_usd[join] - bin_usd[join - 1])
    np.testing.assert_allclose(
        delta_usd[join + 1 :], 1000.0 + 225.0, atol=1e-6
    )
    np.testing.assert_allclose(
        total_usd[join:], bin_usd[join:] + okx_usd, atol=1e-6
    )
    # Coin-агрегат по-прежнему включает Bybit.
    assert bundle.oi_active_exchanges == ["binance", "bybit", "okx"]


# ==================== EXHAUSTED / FETCHER / STORE ====================


def test_okx_and_bybit_exhausted_flag_vs_page_cap(monkeypatch) -> None:
    step = STEP
    now = 1_700_000_000_000 // step * step
    desired_start = now - 5000 * step

    # ---- OKX ----
    okx_client = MarketDataClient()
    okx_calls: list[dict] = []

    def fake_okx(url, params, cancel_check=None):
        okx_calls.append(dict(params))
        end = int(params.get("end", now))
        rows = [
            [str(end - i * step), "1", str(1000.0 + i), str(50000.0 + i)]
            for i in range(100)
        ]
        return {"code": "0", "data": rows}

    monkeypatch.setattr(okx_client, "_get_json", fake_okx)
    capped = okx_client.get_okx_oi_history_result(
        "BTC-USDT-SWAP", "1H", 5000, desired_start, max_pages=3
    )
    assert len(okx_calls) == 3
    assert capped.exhausted is False  # упёрлись в max_pages, не в историю
    okx_calls.clear()
    full = okx_client.get_okx_oi_history_result(
        "BTC-USDT-SWAP", "1H", 5000, desired_start
    )
    assert full.exhausted is True  # дошли до desired_start
    assert len(okx_calls) >= 45

    def fake_okx_short(url, params, cancel_check=None):
        end = int(params.get("end", now))
        rows = [
            [str(end - i * step), "1", str(1.0 + i), str(2.0 + i)]
            for i in range(40)
        ]
        return {"code": "0", "data": rows}

    monkeypatch.setattr(okx_client, "_get_json", fake_okx_short)
    short = okx_client.get_okx_oi_history_result(
        "BTC-USDT-SWAP", "1H", 5000, desired_start, max_pages=3
    )
    assert short.exhausted is True  # короткая страница = история кончилась

    # ---- Bybit ----
    bybit_client = MarketDataClient()
    bybit_calls: list[dict] = []

    def fake_bybit(url, params, cancel_check=None):
        bybit_calls.append(dict(params))
        end = int(params.get("endTime", now))
        rows = [
            {"openInterest": str(700.0 + i), "timestamp": str(end - i * step)}
            for i in range(200)
        ]
        return {"retCode": 0, "result": {"list": rows, "nextPageCursor": "cur"}}

    monkeypatch.setattr(bybit_client, "_get_json", fake_bybit)
    b_capped = bybit_client.get_bybit_oi_history_result(
        "BTCUSDT", "1h", 5000, desired_start, max_pages=2
    )
    assert len(bybit_calls) == 2
    assert b_capped.exhausted is False

    def fake_bybit_last(url, params, cancel_check=None):
        end = int(params.get("endTime", now))
        rows = [
            {"openInterest": "1", "timestamp": str(end - i * step)}
            for i in range(200)
        ]
        return {"retCode": 0, "result": {"list": rows, "nextPageCursor": ""}}

    monkeypatch.setattr(bybit_client, "_get_json", fake_bybit_last)
    b_end = bybit_client.get_bybit_oi_history_result(
        "BTCUSDT", "1h", 5000, desired_start, max_pages=2
    )
    assert b_end.exhausted is True  # пустой курсор


def test_fetcher_done_uses_exhausted_not_chunk_length(tmp_path) -> None:
    target = NOW - 4000 * STEP
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    fetcher = DashboardFetcher(service=object(), use_cache=False)
    first_base = LIVE_OPEN - 1500 * STEP
    series = pd.Series(
        np.arange(1500, dtype=float) + 10.0,
        index=pd.Index(
            first_base + np.arange(1500, dtype=np.int64) * STEP, dtype="int64"
        ),
    )
    plan = {
        "ex": "okx",
        "mode": "backfill",
        "need": 1500,
        "start": target,
        "target": target,
        "end_ms": first_base - STEP,
        "max_pages": 15,
    }

    def apply(payload: pd.Series, exhausted: bool):
        fetcher._apply_oi_result(
            "oi_bf_okx",
            ex="okx",
            plan=plan,
            result=OIHistoryResult(
                series=payload, available=True, exhausted=exhausted
            ),
            error=None,
            is_backfill=True,
            oi_by_exchange={},
            oi_usd_by_exchange={},
            oi_available={},
            oi_limited_before={},
            store=store,
            tf="1h",
            step_ms=STEP,
            now=NOW,
            history_start=target,
            warnings=[],
        )
        meta = store.get_sync_meta("1h", "oi_okx")
        assert meta is not None
        return meta

    # Упёрлись в max_pages (1500 точек), но история не исчерпана -> НЕ done.
    meta = apply(series, exhausted=False)
    assert meta.backfill_done is False
    # API явно исчерпан -> done.
    meta = apply(series, exhausted=True)
    assert meta.backfill_done is True

    # Дошли до цели (merged_first <= target + step) даже без exhausted -> done.
    reached = pd.Series(
        np.arange(1500, dtype=float) + 10.0,
        index=pd.Index(
            target + np.arange(1500, dtype=np.int64) * STEP, dtype="int64"
        ),
    )
    assert store.set_backfill_state("1h", "oi_okx", done=False) is True
    meta = apply(reached, exhausted=False)
    assert meta.backfill_done is True
    store.close_thread_connection()


def test_store_one_time_oi_backfill_logic_migration(tmp_path) -> None:
    series = pd.Series(
        [1.0, 2.0],
        index=pd.Index([LIVE_OPEN - STEP, LIVE_OPEN], dtype="int64"),
    )
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    for ex in ("okx", "bybit"):
        store.upsert_oi(
            "1h",
            ex,
            series,
            None,
            step_ms=STEP,
            now_ms=NOW,
            backfill=(int(series.index[0]), True),
        )
    assert store.get_meta("oi_backfill_logic") == OI_BACKFILL_LOGIC_VERSION
    assert store.get_sync_meta("1h", "oi_okx").backfill_done is True
    assert store.get_sync_meta("1h", "oi_bybit").backfill_done is True
    store.close_thread_connection()

    # Симулируем легаси-БД: метки версии нет, а флаги «залипли» в 1.
    conn = sqlite3.connect(str(store.db_path))
    conn.execute("DELETE FROM meta WHERE key='oi_backfill_logic'")
    conn.commit()
    conn.close()

    reopened = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    assert reopened.get_meta("oi_backfill_logic") == OI_BACKFILL_LOGIC_VERSION
    meta_okx = reopened.get_sync_meta("1h", "oi_okx")
    meta_byb = reopened.get_sync_meta("1h", "oi_bybit")
    assert meta_okx is not None and meta_okx.backfill_done is False
    assert meta_byb is not None and meta_byb.backfill_done is False

    # Миграция одноразовая: выставленный после неё done=True сохраняется.
    reopened.set_backfill_state("1h", "oi_okx", done=True)
    reopened.close_thread_connection()
    again = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    assert again.get_sync_meta("1h", "oi_okx").backfill_done is True
    again.close_thread_connection()


# ==================== CVD-ЯКОРЯ ====================


def test_week_mode_resets_monday_utc_and_visible_equals_window() -> None:
    from datetime import UTC, datetime

    # Воскресенье 2024-01-07 22:00 UTC; понедельник начинается в 00:00.
    sun22 = int(datetime(2024, 1, 7, 22, tzinfo=UTC).timestamp() * 1000)
    opens = np.array(
        [sun22, sun22 + STEP, sun22 + 2 * STEP, sun22 + 3 * STEP],
        dtype=np.int64,
    )
    now = int(opens[-1]) + STEP // 2
    fut = _frame(opens)
    raw = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=fut,
        spot_klines=None,
        spot_available=False,
        spot_symbol=None,
        fetched_at_ms=now,
    )
    params = DashboardParams(
        timeframe="1h", history_bars=50, visible_bars=10, cvd_mode="week"
    )
    bundle = build_dashboard_bundle(raw, params)
    deltas = (
        2.0 * fut["taker_buy_quote"].to_numpy(dtype=float)
        - fut["quote_volume"].to_numpy(dtype=float)
    )
    expected = np.array(
        [
            deltas[0],
            deltas[0] + deltas[1],
            deltas[2],
            deltas[2] + deltas[3],
        ]
    )
    np.testing.assert_allclose(bundle.fut_cvd_usd, expected, atol=1e-9)
    assert list(bundle.fut_cvd_breaks) == [True, False, True, False]

    window_b = build_dashboard_bundle(raw, replace(params, cvd_mode="window"))
    visible_b = build_dashboard_bundle(raw, replace(params, cvd_mode="visible"))
    # visible в движке считается как window — ре-якорь только при отрисовке.
    np.testing.assert_allclose(visible_b.fut_cvd_usd, window_b.fut_cvd_usd, atol=0)
    assert not visible_b.fut_cvd_breaks.any()


def test_rebase_visible_nan_gap_safety() -> None:
    cvd = np.array([np.nan, np.nan, 12.0, 18.0, 25.0])
    delta = np.array([np.nan, np.nan, 7.0, 6.0, 7.0])
    offset = rebase_visible(cvd, delta, 2, 4)
    assert offset == pytest.approx(5.0)  # cvd[2] - delta[2] = 12 - 7
    assert cvd[2] - offset == pytest.approx(delta[2])

    # NaN на k-1 не влияет: формула не опирается на cvd[k-1].
    cvd2 = np.array([5.0, np.nan, 12.0, 18.0])
    delta2 = np.array([5.0, np.nan, 7.0, 6.0])
    off2 = rebase_visible(cvd2, delta2, 2, 3)
    assert off2 == pytest.approx(5.0)
    assert cvd2[2] - off2 == pytest.approx(delta2[2])

    # Нет конечных значений / пустое окно / инвертированный диапазон.
    assert rebase_visible(cvd, delta, 0, 1) == 0.0
    assert rebase_visible(np.array([]), np.array([]), 0, 0) == 0.0
    assert rebase_visible(cvd, delta, 3, 2) == 0.0
    # delta[k] NaN -> offset = cvd[k].
    assert rebase_visible(
        cvd2, np.array([5.0, np.nan, np.nan, 6.0]), 2, 3
    ) == pytest.approx(12.0)


# ==================== QT OFFSCREEN ====================


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    created = False
    if app is None:
        app = QApplication([])
        created = True
    yield app
    if created:
        app.quit()


def _make_chart(bundle, width: int = 1000, height: int = 700):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()
    return chart


def test_bar_delta_lod_preserves_both_spikes() -> None:
    xs = np.arange(0.0, 10.0, 0.1)
    vals = np.zeros(xs.size, dtype=float)
    vals[10] = 5.0
    vals[11] = -6.0
    lod = decimate_histogram(xs, vals)
    col = lod.cols.tolist().index(1)
    assert float(lod.up[col]) == pytest.approx(5.0)
    assert float(lod.down[col]) == pytest.approx(-6.0)


def test_measure_stats_and_hud_unit_formatting() -> None:
    from app.tools.cvd_oi_flow.drawing_renderer import measure_hud_rows
    from app.tools.cvd_oi_flow.drawings import compute_measure_stats

    n = 5
    data = ChartData(
        n=n,
        times_ms=LIVE_OPEN + np.arange(n, dtype=np.int64) * STEP,
        open=np.full(n, 100.0),
        high=np.full(n, 101.0),
        low=np.full(n, 99.0),
        close=np.array([100.0, 101.0, 102.0, 103.0, 104.0]),
        volume=np.ones(n),
        quote_volume=np.full(n, 1000.0),
        fut_delta=np.full(n, 10.0),
        spot_delta=np.full(n, 5.0),
        fut_cvd=np.arange(1, n + 1, dtype=float) * 10.0,
        spot_cvd=np.arange(1, n + 1, dtype=float) * 5.0,
        fut_breaks=np.zeros(n, dtype=bool),
        spot_breaks=np.zeros(n, dtype=bool),
        oi_total=np.array([1000.0, 1100.0, 1200.0, 1300.0, 1400.0]),
        oi_delta=np.array([np.nan, 100.0, 100.0, 100.0, 100.0]),
        oi_by_exchange={},
        funding_times=np.empty(0, dtype=np.int64),
        funding_rates=np.empty(0, dtype=np.float64),
        step_ms=STEP,
        updated_at_ms=int(LIVE_OPEN + 5 * STEP),
        oi_total_usd=np.array([1.0e9, 1.1e9, 1.2e9, 1.3e9, 1.4e9]),
        oi_delta_usd=np.array([np.nan, 1.0e8, 1.0e8, 1.0e8, 1.0e8]),
    )
    coin = compute_measure_stats(data, None, 1, 4)
    usd = compute_measure_stats(data, None, 1, 4, oi_unit="usd")
    assert coin.oi_delta_abs == pytest.approx(300.0)
    assert coin.oi_delta_pct == pytest.approx(300.0 / 1100.0 * 100.0)
    assert usd.oi_delta_abs == pytest.approx(3.0e8)
    assert usd.oi_delta_pct == pytest.approx(3.0e8 / 1.1e9 * 100.0)
    rows_coin = measure_hud_rows(coin, oi_unit="coin")
    rows_usd = measure_hud_rows(usd, oi_unit="usd")
    assert rows_coin[1][0] == rows_usd[1][0] == "OI Δ"
    assert "$" not in rows_coin[1][1]
    assert rows_usd[1][1].startswith("+$") and "%" in rows_usd[1][1]


def test_line_delta_usd_visible_bar_delta_partial_coverage_offscreen(qapp) -> None:
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    n_closed = 119
    opens = _opens(n_closed)
    m = len(opens)
    join = 90
    bin_coin = 100.0 + np.arange(m, dtype=float) * 1.0
    okx_coin = 30.0 + np.arange(m - join, dtype=float) * 0.25
    raw = _raw(
        n_closed=n_closed,
        oi={
            "binance": _series(bin_coin, opens),
            "bybit": _series(50.0 + np.arange(m, dtype=float) * 0.5, opens),
            "okx": _series(okx_coin, opens[join:]),
        },
        oi_usd={
            "binance": _series(bin_coin * 1000.0, opens),
            "okx": _series(okx_coin * 900.0, opens[join:]),
        },
    )
    params = DashboardParams(
        timeframe="1h", history_bars=200, visible_bars=m, cvd_mode="visible"
    )
    bundle = build_dashboard_bundle(raw, params)
    assert bundle.oi_partial_before_ms == int(bundle.times_ms[join])
    chart = CvdOiFlowChart()
    chart.resize(1000, 700)
    chart.set_bundle(bundle, reset_view=True)
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="usd",
        show_bar_delta=True,
    )
    pix = chart.grab()
    assert not pix.isNull()
    assert chart._base_build_count == 1
    assert chart._data.oi_partial_before_ms == bundle.oi_partial_before_ms
    # Смена единиц OI сбрасывает ручную шкалу и инвалидирует базу.
    chart._panel_scales["oi"].set_manual((1.0, 2.0))
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=True,
    )
    assert chart._panel_scales["oi"].auto is True
    chart.grab()
    assert chart._base_build_count == 2
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=False,
    )
    chart.grab()
    assert chart._base_build_count == 3
    chart.deleteLater()


def test_bar_delta_band_lod_render_no_exception(qapp) -> None:
    from tests.test_cvd_oi_flow_render import _make_bundle

    bundle = _make_bundle(600)
    chart = _make_chart(bundle, 240, 620)
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=True,
    )
    chart.viewport.visible_count = float(chart._data.n)
    chart.viewport.clamp(chart._data.n)
    pix = chart.grab()
    assert not pix.isNull()
    chart.deleteLater()


def test_visible_cvd_viewport_pan_zero_engine_recompute(qapp, monkeypatch) -> None:
    import app.services.cvd_oi_flow.engine as engine_module
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart
    from app.tools.cvd_oi_flow.headers import build_panel_header
    from app.tools.cvd_oi_flow.labels import fmt_usd
    from tests.test_cvd_oi_flow_render import _make_raw

    raw = _make_raw(120)
    params = DashboardParams(
        timeframe="1h", history_bars=120, visible_bars=40, cvd_mode="visible"
    )
    bundle = build_dashboard_bundle(raw, params)
    chart = CvdOiFlowChart()
    chart.resize(1000, 700)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()

    calls = {"n": 0}
    original = engine_module.build_dashboard_bundle

    def _spy(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(engine_module, "build_dashboard_bundle", _spy)
    builds = chart._base_build_count
    chart.viewport.visible_count = 40.0
    chart.viewport.anchor_from_end = 30.0
    chart.viewport.clamp(chart._data.n)
    chart.grab()
    assert calls["n"] == 0  # движок/сеть не пересчитывались
    assert chart._base_build_count == builds + 1

    data = chart._data
    first, last = chart._visible_indices()
    offset = rebase_visible(data.fut_cvd, data.fut_delta, first, last)
    assert data.fut_cvd[first] - offset == pytest.approx(data.fut_delta[first])
    header = build_panel_header(data, bundle, "fut_cvd", first, first=first, last=last)
    expected_token = fmt_usd(float(data.fut_delta[first]), signed=True)
    assert any(expected_token in token.text for token in header.tokens)
    chart.deleteLater()


# ==================== СКМ-ЛИНЕЙКА ====================


def test_mmb_drag_measure_freezes_without_base_rebuild(qapp) -> None:
    from PySide6.QtCore import QPointF, Qt

    from tests.test_cvd_oi_flow_stage4 import _mouse, _new_chart, _point

    chart = _new_chart()
    chart.set_tool_mode("hline")  # активный инструмент должен сохраниться
    builds = chart._base_build_count
    anchor = chart.viewport.anchor_from_end
    p_start = _point(chart, "price", 0.3, 0.5)
    p_end = QPointF(p_start.x() + 120.0, p_start.y() - 40.0)
    middle = Qt.MouseButton.MiddleButton

    # Нажатие СКМ: сессия замара, линейка ещё не создана, pan не начат.
    _mouse(chart, "press", p_start, button=middle, buttons=middle)
    assert chart._mmb_start is not None
    assert chart._mmb_panel == "price"
    assert chart._measure is None
    assert chart._panning is False
    assert chart.tool_mode == "hline"

    # Движение ниже порога 4px — линейка не стартует.
    _mouse(
        chart,
        "move",
        QPointF(p_start.x() + 2.0, p_start.y()),
        buttons=middle,
    )
    assert chart._measure is None
    assert chart._mmb_start is not None

    # Превышение порога — старт drag-линейки без смены инструмента.
    _mouse(chart, "move", p_end, buttons=middle)
    assert chart._measure is not None
    assert chart._measure_dragging is True
    assert chart._measure_live is True
    assert chart.tool_mode == "hline"
    assert chart._panning is False
    assert chart._base_build_count == builds
    chart.grab()
    assert chart._base_build_count == builds

    # Отпускание СКМ — фиксация readout.
    _mouse(chart, "release", p_end, button=middle)
    assert chart.has_measure
    assert chart._measure_live is False
    assert chart._measure_dragging is False
    assert chart._mmb_start is None and chart._mmb_panel is None
    assert chart.tool_mode == "hline"
    assert chart.drawing_count == 0
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    assert chart._base_build_count == builds
    measure = chart._measure
    assert measure is not None and measure.t1_ms != measure.t2_ms
    chart.grab()
    assert chart._base_build_count == builds
    chart.deleteLater()


def test_mmb_short_click_arms_click_to_click_and_freezes(qapp) -> None:
    from PySide6.QtCore import QPointF, Qt

    from tests.test_cvd_oi_flow_stage4 import _key, _mouse, _new_chart, _point

    chart = _new_chart()
    chart.set_tool_mode("hline")
    builds = chart._base_build_count
    p1 = _point(chart, "price", 0.3, 0.5)
    p2 = _point(chart, "price", 0.7, 0.45)
    middle = Qt.MouseButton.MiddleButton

    # Короткий клик СКМ (<=4px) -> click-to-click.
    _mouse(chart, "press", p1, button=middle, buttons=middle)
    _mouse(
        chart,
        "move",
        QPointF(p1.x() + 1.0, p1.y()),
        buttons=middle,
    )
    assert chart._measure is None
    _mouse(chart, "release", p1, button=middle)
    assert chart._measure is not None
    assert chart._measure_live is True
    assert chart._mmb_armed_click is True
    assert chart._mmb_start is None

    # Ведём мышь — второй конец линейки следует за курсором.
    t2_before = chart._measure.t2_ms
    _mouse(chart, "move", p2, buttons=middle)
    assert chart._measure.t2_ms != t2_before
    assert chart._base_build_count == builds

    # ЛКМ фиксирует линейку и НЕ рисует hline / не начинает pan.
    anchor = chart.viewport.anchor_from_end
    _mouse(chart, "press", p2)
    _mouse(chart, "release", p2)
    assert chart.has_measure
    assert chart._measure_live is False
    assert chart._mmb_armed_click is False
    assert chart.tool_mode == "hline"
    assert chart.drawing_count == 0
    assert chart._panning is False
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    assert chart._base_build_count == builds
    chart.grab()
    assert chart._base_build_count == builds

    # Вариант с фиксацией вторым СКМ-кликом.
    _mouse(chart, "press", p1, button=middle, buttons=middle)
    _mouse(chart, "release", p1, button=middle)
    assert chart._mmb_armed_click is True and chart._measure_live is True
    _mouse(chart, "press", p2, button=middle, buttons=middle)
    _mouse(chart, "release", p2, button=middle)
    assert chart.has_measure
    assert chart._measure_live is False
    assert chart._mmb_armed_click is False
    assert chart.drawing_count == 0
    assert chart._base_build_count == builds

    # Esc полностью очищает линейку.
    _key(chart, Qt.Key.Key_Escape)
    assert not chart.has_measure
    chart.deleteLater()


# ==================== ТУЛБАР / КОНФИГ ====================


def _load_page_font(page) -> bool:
    """Подгружает реальный системный шрифт (offscreen-Qt не поставляет шрифтов)."""
    from PySide6.QtGui import QFont, QFontDatabase

    candidates = (
        r"C:\Windows\Fonts\segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/Library/Fonts/Arial.ttf",
    )
    for path in candidates:
        if not os.path.exists(path):
            continue
        font_id = QFontDatabase.addApplicationFont(path)
        if font_id < 0:
            continue
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            page.setFont(QFont(families[0], 9))
            return True
    return False


def _fit_checks(bar, width: int, *, font_ok: bool) -> None:
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QLabel, QPushButton

    outer = bar.layout()
    assert outer.count() == 2
    available = width - 32  # margins 16*2
    for row_idx in range(2):
        row = outer.itemAt(row_idx).layout()
        assert row.minimumSize().width() <= available
        widgets = []
        for i in range(row.count()):
            widget = row.itemAt(i).widget()
            if widget is not None and not widget.isHidden():
                widgets.append(widget)
        spans = sorted(
            (w.geometry().left(), w.geometry().right(), w) for w in widgets
        )
        for i in range(len(spans) - 1):
            _, r1, w1 = spans[i]
            l2, _, w2 = spans[i + 1]
            assert r1 <= l2 + 1, (w1.objectName(), w2.objectName())
        assert spans[0][0] >= 0
        assert spans[-1][1] <= width + 1
        if not font_ok:
            continue
        for widget in widgets:
            if not isinstance(widget, (QLabel, QPushButton)):
                continue
            text = widget.text()
            if not text:
                continue
            advance = QFontMetrics(widget.font()).horizontalAdvance(text)
            if isinstance(widget, QPushButton):
                assert widget.width() >= advance + 8, (text, widget.width(), advance)
            else:
                assert widget.width() >= advance, (text, widget.width(), advance)


def test_toolbar_layout_fits_and_layers_toggle(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QFrame

    from app.core.config import ConfigService
    from app.tools.cvd_oi_flow.page import CvdOiFlowPage
    from tests.test_cvd_oi_flow_render import _make_bundle

    config = ConfigService(tmp_path / "config.json")
    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=config)
    font_ok = _load_page_font(page)
    page.apply_bundle(_make_bundle(300))

    # Чипа «Линейка» больше нет; инструменты прежние.
    assert "measure" not in page._tool_buttons
    assert set(page._tool_buttons) == {"cursor", "hline", "trend", "vline"}
    assert all(btn.text() != "Линейка" for btn in page._tool_buttons.values())
    # Меню «Слои ▾»: три переключателя Stage 5A + два Stage 5B.
    assert [a.text() for a in page._layers_menu.actions()] == [
        "Bar Delta (Δ бара)",
        "Биржи OI",
        "OI в USD ($)",
        "Режим OI (лента)",
        "Абсорбция",
    ]
    anchors = [
        page._cvd_anchor_combo.itemText(i)
        for i in range(page._cvd_anchor_combo.count())
    ]
    assert anchors == ["Окно", "Видимое", "День UTC", "Неделя UTC"]
    assert page._oi_combo.itemText(2) == "Линия + ΔOI"
    assert page._refresh_btn.text() == "↻"
    assert page._reset_btn.text() == "↺"
    assert page._refresh_btn.toolTip() and page._reset_btn.toolTip()

    bar = page.findChild(QFrame, "OiToolbar")
    assert bar is not None
    for width, height in ((1000, 700), (1200, 800)):
        page.resize(width, height)
        page.layout().activate()
        page.grab()
        if font_ok:
            # Layout не должен «распирать» страницу шире запрошенного окна.
            assert page.width() == width
            assert bar.width() == width
            _fit_checks(bar, width, font_ok=True)
        else:
            # Без системного шрифта ширины искажены — проверяем только
            # отсутствие перекрытий/выхода за границы бара.
            _fit_checks(bar, bar.width(), font_ok=False)

    # Переключатели слоёв -> режимы графика + персистентность.
    page._oi_unit_action.setChecked(True)
    assert page.chart._oi_unit == "usd"
    page._bar_delta_action.setChecked(False)
    assert page.chart._show_bar_delta is False
    page._oi_exchanges_action.setChecked(True)
    assert page.chart._oi_show_exchanges is True
    page._oi_combo.setCurrentIndex(page._oi_combo.findData("line_delta"))
    assert page.chart._oi_mode == "line_delta"
    page._cvd_anchor_combo.setCurrentIndex(
        page._cvd_anchor_combo.findData("week")
    )
    assert page.current_params.cvd_mode == "week"
    page._save_toolbar_state()
    raw = config.load_raw()
    assert raw["CVD_OI_UNIT"] == "usd"
    assert raw["CVD_SHOW_BAR_DELTA"] is False
    assert raw["CVD_OI_MODE"] == "line_delta"
    assert raw["CVD_CVD_MODE"] == "week"
    assert raw["CVD_OI_SHOW_EXCHANGES"] is True

    page._reset_toolbar_defaults()
    assert page.chart._oi_unit == "coin"
    assert page.chart._show_bar_delta is True
    assert page.chart._oi_mode == "line"
    assert page.chart._oi_show_exchanges is False
    assert page.current_params.cvd_mode == "window"
    page.deleteLater()









