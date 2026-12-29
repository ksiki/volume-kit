"""Тесты Stage 5B CVD & OI Flow.

Покрытие: Basis/Premium pipeline, веса панелей и легаси-миграция, строго
причинная аналитика (режимы + абсорбция), ленивое кэширование, offscreen
рендер (включая LOD 5000 баров), якорь CVD, тулбар и smoke всех фич 5A+5B.
"""

from __future__ import annotations

import copy
import os
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.core.config import DEFAULT_CONFIG, AppSettings, normalize_config
from app.services.cvd_oi_flow.analytics import (
    REGIME_LONG_BUILD,
    REGIME_LONG_FLUSH,
    REGIME_NEUTRAL,
    REGIME_SHORT_BUILD,
    REGIME_SHORT_COVER,
    classify_regime,
    detect_absorption,
)
from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.fetcher import DashboardFetcher
from app.services.cvd_oi_flow.models import DashboardParams, DashboardRaw
from app.services.cvd_oi_flow.store import CvdOiStore
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.cvd_anchor import index_for_ts, rebase_at_index
from app.tools.cvd_oi_flow.labels import (
    PANEL_ORDER,
    PANEL_TITLES,
    PANEL_WEIGHTS,
    format_anchor,
)
from tests.test_cvd_oi_flow_data import (
    FakeService,
    _make_fetcher,
    make_market_frame,
    oi_series,
)

STEP = 3_600_000
NOW = (1_700_000_000_000 // STEP) * STEP + STEP // 2
LIVE_OPEN = (NOW // STEP) * STEP


def _floor(ts_ms: int, step_ms: int = STEP) -> int:
    return (int(ts_ms) // int(step_ms)) * int(step_ms)


def _opens(n_closed: int) -> np.ndarray:
    return LIVE_OPEN - np.arange(n_closed, -1, -1, dtype=np.int64) * STEP


class PremiumFakeService(FakeService):
    """FakeService + premiumIndexKlines (DataFrame с колонкой basis_pct)."""

    def __init__(self, *, premium_klines: pd.DataFrame | None = None, **kw):
        super().__init__(**kw)
        self.premium_klines = premium_klines

    def get_premium_index_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check=None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> pd.DataFrame:
        self._record(
            "get_premium_index_klines",
            symbol=symbol,
            interval=interval,
            limit=int(limit),
            start_ms=start_ms,
            end_ms=end_ms,
        )
        src = self.premium_klines
        if src is None or src.empty:
            return pd.DataFrame()
        frame = src
        if start_ms is not None:
            frame = frame.loc[frame.index >= int(start_ms)]
        if end_ms is not None:
            frame = frame.loc[frame.index <= int(end_ms)]
        return frame.tail(int(limit)).copy()


def _basis_frame(opens: np.ndarray, values) -> pd.DataFrame:
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 0:
        arr = np.full(len(opens), float(arr))
    return pd.DataFrame(
        {"basis_pct": arr},
        index=pd.Index(np.asarray(opens, dtype=np.int64), dtype="int64"),
    )


# ==================== КОНФИГ / ВЕСА ПАНЕЛЕЙ ====================


def test_stage5b_config_keys_defaults_and_normalize() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    for key in ("CVD_SHOW_BASIS", "CVD_SHOW_REGIME", "CVD_SHOW_ABSORPTION"):
        assert raw[key] is False
    clean = normalize_config(raw)
    for key in ("CVD_SHOW_BASIS", "CVD_SHOW_REGIME", "CVD_SHOW_ABSORPTION"):
        assert clean[key] is False
    assert normalize_config({"CVD_SHOW_BASIS": True})["CVD_SHOW_BASIS"] is True
    assert normalize_config({"CVD_SHOW_REGIME": True})["CVD_SHOW_REGIME"] is True
    assert (
        normalize_config({"CVD_SHOW_ABSORPTION": True})["CVD_SHOW_ABSORPTION"]
        is True
    )
    settings = AppSettings.from_raw(clean, Path("m.json"))
    assert settings.cvd_show_basis is False
    assert settings.cvd_show_regime is False
    assert settings.cvd_show_absorption is False
    custom = AppSettings.from_raw(
        {
            "CVD_SHOW_BASIS": True,
            "CVD_SHOW_REGIME": True,
            "CVD_SHOW_ABSORPTION": True,
        },
        Path("m.json"),
    )
    assert custom.cvd_show_basis is True
    assert custom.cvd_show_regime is True
    assert custom.cvd_show_absorption is True

    # Легаси-конфиг без новых ключей получает дефолты при normalize.
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    for key in ("CVD_SHOW_BASIS", "CVD_SHOW_REGIME", "CVD_SHOW_ABSORPTION"):
        legacy.pop(key)
    merged = normalize_config(legacy)
    for key in ("CVD_SHOW_BASIS", "CVD_SHOW_REGIME", "CVD_SHOW_ABSORPTION"):
        assert merged[key] is False


def test_stage5b_panel_order_weights_and_legacy_five_key_migration() -> None:
    assert PANEL_ORDER == (
        "price",
        "oi",
        "spot_cvd",
        "fut_cvd",
        "funding",
        "basis",
    )
    assert PANEL_TITLES["basis"] == "Basis / Premium"
    assert sum(PANEL_WEIGHTS.values()) == pytest.approx(1.0, abs=1e-12)
    old = {
        "price": 0.32,
        "oi": 0.17,
        "spot_cvd": 0.20,
        "fut_cvd": 0.20,
        "funding": 0.11,
    }
    hidden_total = sum(PANEL_WEIGHTS[k] for k in old)
    for key, value in old.items():
        assert PANEL_WEIGHTS[key] / hidden_total == pytest.approx(
            value, abs=1e-12
        )

    # Легаси 5-ключевой словарь без basis: basis=0.100 добавляется и вся
    # шестёрка нормализуется; пропорции видимых 5 панелей идентичны.
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy["CVD_PANEL_WEIGHTS"] = dict(old)
    weights = normalize_config(legacy)["CVD_PANEL_WEIGHTS"]
    assert set(weights) == set(PANEL_ORDER)
    assert sum(weights.values()) == pytest.approx(1.0, abs=2e-6)
    assert weights["basis"] == pytest.approx(0.100 / 1.100, abs=1e-6)
    visible_sum = sum(weights[k] for k in old)
    for key, value in old.items():
        assert weights[key] / visible_sum == pytest.approx(value, abs=1e-6)
        assert weights[key] == pytest.approx(value / 1.1, abs=1e-5)
    settings = AppSettings.from_raw(legacy, Path("m.json"))
    assert set(settings.cvd_panel_weights) == set(PANEL_ORDER)


def test_hidden_basis_preserves_exact_five_panel_rects() -> None:
    from app.tools.cvd_oi_flow.renderers import compute_panel_rects

    keys5 = [k for k in PANEL_ORDER if k != "basis"]
    legacy = {
        "price": 0.32,
        "oi": 0.17,
        "spot_cvd": 0.20,
        "fut_cvd": 0.20,
        "funding": 0.11,
    }
    new_rects = compute_panel_rects(1400.0, 800.0, keys5, weights=PANEL_WEIGHTS)
    old_rects = compute_panel_rects(1400.0, 800.0, keys5, weights=legacy)
    for (k1, r1), (k2, r2) in zip(new_rects, old_rects):
        assert k1 == k2
        assert r1.top() == pytest.approx(r2.top(), abs=1e-6)
        assert r1.height() == pytest.approx(r2.height(), abs=1e-6)
        assert r1.bottom() == pytest.approx(r2.bottom(), abs=1e-6)

    # С basis панели 6, пропорции 5 старых сохранены относительно друг друга.
    rects6 = compute_panel_rects(1400.0, 800.0, list(PANEL_ORDER))
    by_key = {key: rect.height() for key, rect in rects6}
    assert by_key["basis"] > 0.0
    assert by_key["price"] / by_key["oi"] == pytest.approx(
        0.32 / 0.17, rel=1e-6
    )


# ==================== BASIS PIPELINE ====================


def test_basis_pipeline_fetch_full_store_load_cached_live(
    monkeypatch, tmp_path
) -> None:
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=100)
    fut = make_market_frame(200)
    opens = fut.index.to_numpy(dtype=np.int64)
    basis_values = np.linspace(0.02, 0.45, len(opens))
    service = PremiumFakeService(
        fut=fut,
        premium_klines=_basis_frame(opens, basis_values),
        oi={"binance": oi_series([1000.0, 1001.0], start_open_ms=LIVE_OPEN - STEP)},
    )
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()

    calls = service.calls_of("get_premium_index_klines")
    assert len(calls) == 1
    assert calls[0]["limit"] == 5000
    assert calls[0]["start_ms"] is not None and calls[0]["end_ms"] is not None
    assert raw.premium_klines is not None and len(raw.premium_klines) == len(opens)
    assert float(raw.premium_klines["basis_pct"].iloc[-1]) == pytest.approx(
        0.45
    )
    assert not any("premiumIndexKlines" in w for w in raw.warnings)

    # SQLite-кэш: upsert + load_premium_klines + load_cached снимок.
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    cached_frame = store.load_premium_klines("1h")
    assert list(cached_frame.columns) == ["basis_pct"]
    assert len(cached_frame) == len(opens)
    assert float(cached_frame["basis_pct"].iloc[0]) == pytest.approx(0.02)
    store.close_thread_connection()

    snapshot = DashboardFetcher(
        service=service, use_cache=True, cache_dir=tmp_path
    )
    cached_raw = snapshot.load_cached("BTCUSDT", params)
    snapshot.close()
    assert cached_raw is not None
    assert cached_raw.premium_klines is not None
    assert len(cached_raw.premium_klines) == len(opens)

    # fetch_live: limit=5, merge + upsert нового хвоста.
    last_ts = int(opens[-1])
    tail_ts = np.array([last_ts + STEP], dtype=np.int64)
    service.premium_klines = _basis_frame(
        np.concatenate([opens, tail_ts]),
        np.concatenate([basis_values, np.array([0.52])]),
    )
    live_raw = snapshot.fetch_live(raw, params)
    snapshot.close()
    live_calls = service.calls_of("get_premium_index_klines")
    assert live_calls[-1]["limit"] == 5
    assert live_raw.premium_klines is not None
    assert int(live_raw.premium_klines.index[-1]) == int(tail_ts[0])
    store2 = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    assert int(store2.load_premium_klines("1h").index[-1]) == int(tail_ts[0])
    store2.close_thread_connection()


def test_basis_pipeline_graceful_failure_preserves_cache(
    monkeypatch, tmp_path
) -> None:
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=100)
    fut = make_market_frame(200)
    opens = fut.index.to_numpy(dtype=np.int64)
    basis = _basis_frame(opens, np.linspace(0.01, 0.2, len(opens)))
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    assert store.upsert_premium_klines("1h", basis, now_ms=NOW)
    store.close_thread_connection()

    # Ошибка premiumIndexKlines: общий load не падает, кэш сохранён.
    failing = PremiumFakeService(
        fut=fut,
        premium_klines=basis,
        oi={"binance": oi_series([1000.0], start_open_ms=LIVE_OPEN - STEP)},
    )
    failing.fail["get_premium_index_klines"] = RuntimeError("premium boom")
    monkeypatch.setattr("app.services.cvd_oi_flow.fetcher.now_ms", lambda: NOW)
    fetcher = DashboardFetcher(
        service=failing, use_cache=True, cache_dir=tmp_path
    )
    raw = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()
    assert raw.fut_klines is not None and not raw.fut_klines.empty
    assert raw.premium_klines is not None and len(raw.premium_klines) == len(opens)
    assert any("premiumIndexKlines" in w for w in raw.warnings)
    assert any("premium boom" in w for w in raw.warnings)

    # Пустой ответ (неподдерживаемый символ) — warning, кэш сохранён.
    empty_service = PremiumFakeService(
        fut=fut,
        premium_klines=pd.DataFrame(),
        oi={"binance": oi_series([1000.0], start_open_ms=LIVE_OPEN - STEP)},
    )
    fetcher2 = DashboardFetcher(
        service=empty_service, use_cache=True, cache_dir=tmp_path
    )
    raw2 = fetcher2.fetch_full("BTCUSDT", params)
    fetcher2.close()
    assert raw2.premium_klines is not None
    assert len(raw2.premium_klines) == len(opens)
    assert any("premiumIndexKlines" in w for w in raw2.warnings)

    # Live: ошибка не ломает load, cached premium_klines сохраняется.
    failing_live = PremiumFakeService(
        fut=fut,
        premium_klines=basis,
        oi={"binance": oi_series([1000.0], start_open_ms=LIVE_OPEN - STEP)},
    )
    failing_live.fail["get_premium_index_klines"] = RuntimeError("live basis boom")
    fetcher3 = DashboardFetcher(
        service=failing_live, use_cache=True, cache_dir=tmp_path
    )
    live_raw = fetcher3.fetch_live(raw, params)
    fetcher3.close()
    assert live_raw.premium_klines is not None
    assert len(live_raw.premium_klines) >= len(opens)
    assert any("Live premiumIndexKlines" in w for w in live_raw.warnings)


def test_bundle_basis_available_and_chart_data_exposes_basis() -> None:
    n_closed = 59
    opens = _opens(n_closed)
    fut = make_market_frame(n_closed)
    basis = _basis_frame(opens, np.linspace(-0.1, 0.1, len(opens)))
    raw = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=fut,
        spot_klines=None,
        spot_available=False,
        spot_symbol=None,
        fetched_at_ms=NOW,
        premium_klines=basis,
        anchor_open_ms=int(fut.index[0]),
    )
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=100)
    bundle = build_dashboard_bundle(raw, params)
    assert bundle.basis_available is True
    assert bundle.premium_basis_pct is not None
    assert np.isfinite(bundle.premium_basis_pct).any()

    data = ChartData.from_bundle(bundle)
    assert data.basis_available is True
    assert data.premium_basis.size == data.n
    np.testing.assert_allclose(
        data.premium_basis, bundle.premium_basis_pct, equal_nan=True
    )

    plain = build_dashboard_bundle(replace(raw, premium_klines=None), params)
    assert plain.basis_available is False
    plain_data = ChartData.from_bundle(plain)
    assert plain_data.basis_available is False
    assert not np.isfinite(plain_data.premium_basis).any()


# ==================== СТРОГО ПРИЧИННАЯ АНАЛИТИКА ====================


def _regime_inputs() -> tuple[np.ndarray, np.ndarray]:
    n = 120
    close = np.full(n, 100.0)
    oi = np.tile([0.05, -0.05], n // 2 + 1)[:n]
    spikes = (
        (60, 1.10, 50.0),  # Long Build
        (70, 0.90, 50.0),  # Short Build
        (80, 1.10, -50.0),  # Short Cover
        (90, 0.90, -50.0),  # Long Flush
    )
    for idx, factor, oi_val in spikes:
        close[idx:] = close[idx:] * factor
        oi[idx] = oi_val
    return close, oi


def test_classify_regime_four_regimes_and_neutral_on_flat_noise() -> None:
    close, oi = _regime_inputs()
    codes = classify_regime(close, oi, window=50, min_periods=10)
    assert codes.dtype == np.int8
    assert codes[60] == REGIME_LONG_BUILD
    assert codes[70] == REGIME_SHORT_BUILD
    assert codes[80] == REGIME_SHORT_COVER
    assert codes[90] == REGIME_LONG_FLUSH
    # Между спайками цена не меняется — шум/нейтраль.
    assert np.all(codes[61:70] == REGIME_NEUTRAL)

    # Плоская цена + шумный OI => строго Neutral на всех барах.
    flat_close = np.full(80, 100.0)
    noisy_oi = np.random.default_rng(4).normal(0, 5.0, 80)
    flat_codes = classify_regime(flat_close, noisy_oi)
    assert np.all(flat_codes == REGIME_NEUTRAL)


def test_classify_regime_strict_causality() -> None:
    close, oi = _regime_inputs()
    base = classify_regime(close, oi)
    k = 75
    close2 = close.copy()
    oi2 = oi.copy()
    close2[k + 1 :] = close2[k + 1 :] * 5.0
    oi2[k + 1 :] = oi2[k + 1 :] * -7.0
    mutated = classify_regime(close2, oi2)
    np.testing.assert_array_equal(base[: k + 1], mutated[: k + 1])
    # Будущее реально влияет на будущие метки (тест не вырожден).
    assert not np.array_equal(base[k + 1 :], mutated[k + 1 :])


def test_classify_regime_safety_nan_short_zero_mad_no_warnings() -> None:
    import warnings

    rng = np.random.default_rng(7)
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        assert classify_regime(np.array([]), np.array([])).size == 0
        assert classify_regime(np.array([100.0]), np.array([1.0])).tolist() == [0]
        short_c = np.array([100.0, 101.0, np.nan, 99.0])
        short_o = np.array([1.0, np.nan, 2.0])
        out = classify_regime(short_c, short_o, window=3, min_periods=2)
        assert out.shape == (4,)
        zeros = np.zeros(100)
        assert np.all(classify_regime(zeros, zeros) == REGIME_NEUTRAL)
        c = rng.normal(100.0, 1.0, 50)
        c[::7] = np.nan
        o = rng.normal(0.0, 1.0, 50)
        o[::11] = np.nan
        res = classify_regime(c, o, window=10, min_periods=5)
        assert res.size == 50
    runtime_warnings = [w for w in captured if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == [], [str(w.message) for w in runtime_warnings]


def test_classify_regime_5000_bars_under_15ms() -> None:
    rng = np.random.default_rng(11)
    n = 5000
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.1, n))
    oi = rng.normal(0.0, 1.0, n)
    oi[0] = np.nan
    classify_regime(close, oi)  # прогрев
    timings: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        classify_regime(close, oi)
        timings.append((time.perf_counter() - start) * 1000.0)
    assert min(timings) < 15.0, timings


def _absorption_inputs():
    n = 30
    open_ = np.full(n, 100.0)
    close = np.full(n, 100.0)
    high = np.full(n, 101.0)
    low = np.full(n, 99.0)
    delta = np.tile([1.0, -1.0], n // 2 + 1)[:n]
    # 20: тяжёлые продажи (-10) при остановившемся теле => side=-1.
    delta[20] = -10.0
    # 21: тяжёлые покупки (+10) при trap-закрытии (close < open) => side=+1.
    delta[21] = 10.0
    open_[21], close[21], high[21], low[21] = 100.0, 97.0, 100.2, 96.5
    # 22: тяжёлые покупки при трендовой свече (большое тело) => НЕ триггер.
    delta[22] = 10.0
    open_[22], close[22], high[22], low[22] = 98.0, 104.0, 104.5, 97.5
    return open_, high, low, close, delta


def test_detect_absorption_stalled_trap_trend_and_side() -> None:
    open_, high, low, close, delta = _absorption_inputs()
    flags, side, strength = detect_absorption(open_, high, low, close, delta)
    assert flags.shape == side.shape == strength.shape == (30,)
    assert side.dtype == np.int8
    assert bool(flags[20]) is True and int(side[20]) == -1
    assert bool(flags[21]) is True and int(side[21]) == 1
    assert bool(flags[22]) is False and int(side[22]) == 0
    assert float(strength[20]) > 2.5 and float(strength[22]) == 0.0
    assert int(side[0]) == 0 and bool(flags[0]) is False


def test_detect_absorption_strict_causality() -> None:
    open_, high, low, close, delta = _absorption_inputs()
    base_flags, base_side, base_strength = detect_absorption(
        open_, high, low, close, delta
    )
    k = 21
    delta2 = delta.copy()
    delta2[k + 1 :] = delta2[k + 1 :] * 100.0
    close2 = close.copy()
    close2[k + 1 :] = close2[k + 1 :] - 5.0
    mutated_flags, mutated_side, mutated_strength = detect_absorption(
        open_, high, low, close2, delta2
    )
    np.testing.assert_array_equal(base_flags[: k + 1], mutated_flags[: k + 1])
    np.testing.assert_array_equal(base_side[: k + 1], mutated_side[: k + 1])
    np.testing.assert_allclose(
        base_strength[: k + 1], mutated_strength[: k + 1], atol=0.0
    )


def test_detect_absorption_zero_mad_flat_safety() -> None:
    import warnings

    n = 80
    open_ = np.full(n, 100.0)
    close = np.full(n, 100.0)
    high = np.full(n, 101.0)
    low = np.full(n, 99.0)
    delta = np.zeros(n)
    delta[60] = 50.0  # выброс на фоне плоских нулей: MAD == 0 => не триггер
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        flags, side, strength = detect_absorption(
            open_, high, low, close, delta
        )
        empty = detect_absorption(
            np.array([]), np.array([]), np.array([]), np.array([]), np.array([])
        )
        assert empty[0].size == 0
        short = detect_absorption(
            np.array([100.0]),
            np.array([101.0]),
            np.array([99.0]),
            np.array([100.0]),
            np.array([5.0]),
        )
        assert short[0].size == 1
    assert not flags.any()
    assert not side.any()
    assert np.all(strength == 0.0)
    runtime_warnings = [w for w in captured if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == [], [str(w.message) for w in runtime_warnings]


def test_lazy_analytics_not_computed_in_bundle_and_cached_on_chart_data(
    monkeypatch,
) -> None:
    import app.tools.cvd_oi_flow.chart_data as chart_data_module

    calls = {"regime": 0, "absorption": 0}
    orig_regime = chart_data_module.classify_regime
    orig_abs = chart_data_module.detect_absorption

    def spy_regime(*args, **kwargs):
        calls["regime"] += 1
        return orig_regime(*args, **kwargs)

    def spy_abs(*args, **kwargs):
        calls["absorption"] += 1
        return orig_abs(*args, **kwargs)

    monkeypatch.setattr(chart_data_module, "classify_regime", spy_regime)
    monkeypatch.setattr(chart_data_module, "detect_absorption", spy_abs)

    n_closed = 59
    opens = _opens(n_closed)
    fut = make_market_frame(n_closed)
    raw = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=fut,
        spot_klines=None,
        spot_available=False,
        spot_symbol=None,
        oi_by_exchange={
            "binance": oi_series(
                np.arange(len(opens), dtype=float) + 1000.0,
                start_open_ms=int(opens[0]),
            )
        },
        oi_available={"binance": True},
        fetched_at_ms=NOW,
        anchor_open_ms=int(fut.index[0]),
    )
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=100)
    bundle = build_dashboard_bundle(raw, params)
    assert calls == {"regime": 0, "absorption": 0}
    data = ChartData.from_bundle(bundle)
    assert calls == {"regime": 0, "absorption": 0}
    codes = data.regime_codes()
    assert calls["regime"] == 1
    assert codes.size == data.n
    assert data.regime_codes() is codes
    assert calls["regime"] == 1
    first_abs = data.absorption()
    assert calls["absorption"] == 1
    assert data.absorption() is first_abs
    assert calls["absorption"] == 1


# ==================== BUNDLE / QT OFFSCREEN ====================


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


def _kline_frame(opens, open_, high, low, close, delta) -> pd.DataFrame:
    n = len(opens)
    qv = np.full(n, 1000.0)
    tbq = (qv + np.asarray(delta, dtype=np.float64)) / 2.0
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": qv / 100.0,
            "quote_volume": qv,
            "taker_buy": tbq / 100.0,
            "taker_buy_quote": tbq,
        },
        index=pd.Index(np.asarray(opens, dtype=np.int64), dtype="int64"),
    )


def _feature_raw(n_closed: int, *, basis_kind: str = "wave"):
    from app.services.market_data.api_models import PremiumIndex

    opens = _opens(n_closed)
    n = len(opens)
    base = 100.0 + np.arange(n, dtype=np.float64) * 0.02
    open_ = base.copy()
    close = base + 0.01
    high = base + 0.5
    low = base - 0.5
    delta = np.tile([30.0, -30.0], n // 2 + 1)[:n]
    oi_values = 1000.0 + np.arange(n, dtype=np.float64) * 0.5
    spike = max(1, n - 2)
    # Trap + большой Δ (покупки), обвал цены, скачок OI:
    # Short Build + абсорбция side=+1.
    delta[spike] = 5000.0
    open_[spike] = base[spike] + 5.0
    close[spike] = base[spike] - 5.0
    high[spike] = open_[spike] + 1.0
    low[spike] = close[spike] - 1.0
    oi_values[spike:] += 500.0
    if basis_kind == "wave":
        basis_vals = 0.3 * np.sin(np.linspace(0.0, 6.0 * np.pi, n))
    elif basis_kind == "contango":
        basis_vals = np.linspace(0.05, 0.25, n)
    else:
        basis_vals = np.linspace(-0.25, -0.05, n)
    frame = _kline_frame(opens, open_, high, low, close, delta)
    spot = _kline_frame(opens, open_, high, low, close, delta * 0.5)
    oi_series_data = pd.Series(
        oi_values, index=pd.Index(opens, dtype="int64"), dtype=float
    )
    raw = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=frame,
        spot_klines=spot,
        spot_available=True,
        spot_symbol="BTCUSDT",
        oi_by_exchange={"binance": oi_series_data},
        oi_available={"binance": True},
        funding_series=None,
        premium=PremiumIndex(
            mark_price=100.0,
            index_price=99.5,
            last_funding_rate_pct=0.01,
            next_funding_time_ms=NOW + STEP,
        ),
        enabled_exchanges=("binance",),
        fetched_at_ms=NOW,
        premium_klines=_basis_frame(opens, basis_vals),
        anchor_open_ms=int(opens[0]),
    )
    return raw, spike


def _feature_bundle(n_closed: int = 120, *, basis_kind: str = "wave"):
    raw, spike = _feature_raw(n_closed, basis_kind=basis_kind)
    params = DashboardParams(
        timeframe="1h",
        history_bars=n_closed + 5,
        visible_bars=n_closed + 5,
        cvd_mode="window",
    )
    return build_dashboard_bundle(raw, params), spike


def _make_chart(bundle, width: int = 1200, height: int = 800, **modes):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(bundle, reset_view=True)
    base_modes = {
        "price_mode": "candles",
        "oi_mode": "line",
        "oi_show_exchanges": False,
        "oi_unit": "coin",
        "show_bar_delta": True,
    }
    base_modes.update(modes)
    chart.set_display_modes(**base_modes)
    chart.grab()
    return chart


# ==================== ЗАГОЛОВКИ ====================


def test_basis_and_price_regime_absorption_inline_headers() -> None:
    from app.tools.cvd_oi_flow.headers import build_panel_header
    from app.tools.cvd_oi_flow.labels import fmt_pct

    bundle, spike = _feature_bundle(120)
    data = ChartData.from_bundle(bundle)
    n = data.n

    basis_header = build_panel_header(data, bundle, "basis", n - 1)
    assert basis_header.title == "Basis / Premium"
    texts = [t.text for t in basis_header.tokens]
    assert texts[0].startswith("Basis ")
    assert texts[0].endswith("%")
    expected = f"Basis {fmt_pct(float(data.premium_basis[n - 1]), 3)}"
    assert texts[0] == expected
    # Mark/Index premium: (100 / 99.5 - 1) * 100 = +0.5025% -> +0.503%.
    assert any(t.startswith("Mark +0.503%") for t in texts)

    price_spike = build_panel_header(
        data, bundle, "price", spike, show_regime=True, show_absorption=True
    )
    price_texts = [t.text for t in price_spike.tokens]
    assert "Short Build" in price_texts
    assert "Абсорбция ▼" in price_texts

    # Без флагов слоёв — токенов режима/абсорбции нет.
    plain = build_panel_header(data, bundle, "price", spike)
    plain_texts = [t.text for t in plain.tokens]
    assert "Short Build" not in plain_texts
    assert not any(t.startswith("Абсорбция") for t in plain_texts)

    # Sell-абсорбция (side=-1) => зелёный «Абсорбция ▲».
    flags = np.ones(n, dtype=bool)
    side = np.zeros(n, dtype=np.int8)
    side[1] = -1
    data._absorption_cache = (flags, side, np.ones(n, dtype=np.float64))
    sell = build_panel_header(
        data, bundle, "price", 1, show_absorption=True
    )
    assert "Абсорбция ▲" in [t.text for t in sell.tokens]

    # Недоступный basis: заглушка «недоступен».
    unavailable = replace(bundle, basis_available=False, premium_basis_pct=None)
    data2 = ChartData.from_bundle(unavailable)
    missing = build_panel_header(data2, unavailable, "basis", 0)
    assert missing.title == "Basis / Premium"
    assert any(t.text == "недоступен" for t in missing.tokens)


# ==================== OFFSCREEN RENDER ====================


@pytest.mark.parametrize("basis_kind", ["contango", "backwardation"])
def test_offscreen_basis_panel_contango_and_backwardation(
    qapp, basis_kind
) -> None:
    bundle, _spike = _feature_bundle(120, basis_kind=basis_kind)
    chart = _make_chart(bundle, 1200, 800, show_regime=False, show_absorption=False)
    assert chart._base_build_count == 1
    pix = chart.grab()
    assert not pix.isNull()
    # Повторный grab без изменений — база из кэша.
    chart.grab()
    assert chart._base_build_count == 1
    assert chart._data.basis_available is True
    chart.deleteLater()


def test_offscreen_regime_ribbon_and_absorption_with_5000_bars_lod(qapp) -> None:
    bundle, spike = _feature_bundle(5000, basis_kind="wave")
    chart = _make_chart(
        bundle,
        1400,
        800,
        show_regime=True,
        show_absorption=True,
        oi_mode="line_delta",
        oi_unit="usd",
    )
    n = chart._data.n
    chart.viewport.visible_count = float(n)
    chart.viewport.anchor_from_end = -chart.viewport.default_right_padding(n)
    chart.viewport.clamp(n)
    rect = chart._panel_rects()[0][1]
    slot = chart.viewport.slot_width(float(rect.width()), n)
    assert slot < 1.0  # LOD активен
    chart.grab()
    builds = chart._base_build_count
    pix = chart.grab()
    assert not pix.isNull()
    assert chart._base_build_count == builds  # кэш базы
    codes = chart._data.regime_codes()
    assert codes.size == n
    assert np.any(codes != REGIME_NEUTRAL)
    flags, side, _strength = chart._data.absorption()
    assert bool(flags[spike]) is True and int(side[spike]) == 1
    chart.deleteLater()


def test_offscreen_absorption_marker_non_lod_smoke(qapp) -> None:
    bundle, _spike = _feature_bundle(120)
    chart = _make_chart(bundle, 1000, 700, show_absorption=True)
    rect = chart._panel_rects()[0][1]
    slot = chart.viewport.slot_width(float(rect.width()), chart._data.n)
    assert slot >= 1.0  # не-LOD путь отрисовки ромбов
    chart.grab()
    assert not chart.grab().isNull()
    chart.deleteLater()


# ==================== ЯКОРЬ CVD ====================


def test_rebase_at_index_nan_safety_and_timestamp_lookup() -> None:
    cvd = np.array([np.nan, np.nan, 12.0, 18.0, 25.0])
    delta = np.array([np.nan, np.nan, 7.0, 6.0, 7.0])
    assert rebase_at_index(cvd, delta, 2) == pytest.approx(5.0)
    assert rebase_at_index(cvd, delta, 1) == pytest.approx(5.0)
    assert rebase_at_index(cvd, delta, 99) == pytest.approx(18.0)
    assert rebase_at_index(cvd, delta, -5) == pytest.approx(5.0)
    assert rebase_at_index(np.array([]), np.array([]), 0) == 0.0
    assert rebase_at_index(np.array([np.nan]), np.array([np.nan]), 0) == 0.0
    assert rebase_at_index(
        cvd, np.array([np.nan, np.nan, np.nan, 6.0, 7.0]), 2
    ) == pytest.approx(12.0)

    times = np.array([100, 200, 300], dtype=np.int64)
    assert index_for_ts(times, 200) == 1
    assert index_for_ts(times, 250) is None
    assert index_for_ts(times, None) is None
    assert index_for_ts(np.empty(0, dtype=np.int64), 100) is None


def test_cvd_anchor_updates_curve_headers_and_clears(qapp) -> None:
    from app.tools.cvd_oi_flow.headers import build_panel_header
    from app.tools.cvd_oi_flow.labels import fmt_usd

    bundle, _spike = _feature_bundle(120)
    chart = _make_chart(bundle, 1000, 700)
    data = chart._data
    n = data.n
    anchor_idx = n - 5
    ts = int(data.times_ms[anchor_idx])
    builds = chart._base_build_count
    chart.set_cvd_anchor_ts(ts)
    assert chart.cvd_anchor_ts_ms == ts
    chart.grab()
    assert chart._base_build_count == builds + 1
    for key, arr, delta_arr in (
        ("spot_cvd", data.spot_cvd, data.spot_delta),
        ("fut_cvd", data.fut_cvd, data.fut_delta),
    ):
        header = build_panel_header(
            data, bundle, key, anchor_idx, cvd_anchor_ts_ms=ts
        )
        texts = [t.text for t in header.tokens]
        assert texts[0] == fmt_usd(float(delta_arr[anchor_idx]), signed=True)
        assert f"Якорь {format_anchor(ts, 0)}" in texts
        offset = rebase_at_index(arr, delta_arr, anchor_idx)
        assert float(arr[anchor_idx]) - offset == pytest.approx(
            float(delta_arr[anchor_idx])
        )

    chart.clear_cvd_anchor()
    assert chart.cvd_anchor_ts_ms is None
    plain = build_panel_header(data, bundle, "fut_cvd", anchor_idx)
    assert not any(t.text.startswith("Якорь") for t in plain.tokens)

    chart.set_cvd_anchor_ts(ts)
    chart.reset_view()
    assert chart.cvd_anchor_ts_ms is None

    chart.set_cvd_anchor_ts(ts)
    chart.set_bundle(replace(bundle, symbol="ETHUSDT"), reset_view=True)
    assert chart.cvd_anchor_ts_ms is None
    chart.deleteLater()


def test_cvd_anchor_priority_over_visible_and_utc_ignored() -> None:
    from app.tools.cvd_oi_flow.headers import build_panel_header
    from app.tools.cvd_oi_flow.labels import fmt_usd

    raw, _spike = _feature_raw(120)
    params = DashboardParams(
        timeframe="1h", history_bars=200, visible_bars=100, cvd_mode="visible"
    )
    bundle = build_dashboard_bundle(raw, params)
    data = ChartData.from_bundle(bundle)
    n = data.n
    anchor_idx = n - 10
    ts = int(data.times_ms[anchor_idx])
    header = build_panel_header(
        data,
        bundle,
        "fut_cvd",
        anchor_idx,
        first=40,
        last=n - 1,
        cvd_anchor_ts_ms=ts,
    )
    assert header.tokens[0].text == fmt_usd(
        float(data.fut_delta[anchor_idx]), signed=True
    )
    assert any(t.text.startswith("Якорь ") for t in header.tokens)

    utc_bundle = build_dashboard_bundle(raw, replace(params, cvd_mode="utc"))
    utc_data = ChartData.from_bundle(utc_bundle)
    utc_header = build_panel_header(
        utc_data,
        utc_bundle,
        "fut_cvd",
        anchor_idx,
        first=40,
        last=n - 1,
        cvd_anchor_ts_ms=ts,
    )
    assert not any(t.text.startswith("Якорь") for t in utc_header.tokens)


def test_context_menu_on_cvd_panel_sets_and_resets_anchor(
    qapp, monkeypatch
) -> None:
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QContextMenuEvent

    import app.tools.cvd_oi_flow.chart_widget as cw

    captured: list = []

    class _Signal:
        def __init__(self):
            self.slots: list = []

        def connect(self, slot):
            self.slots.append(slot)

    class _Action:
        def __init__(self, text):
            self.text = text
            self.enabled = True
            self.triggered = _Signal()

        def setEnabled(self, value):
            self.enabled = bool(value)

    class _Menu:
        def __init__(self, parent=None):
            self._actions: list[_Action] = []

        def addAction(self, text):
            action = _Action(text)
            self._actions.append(action)
            return action

        def isEmpty(self):
            return not self._actions

        def exec(self, *_args):
            captured.extend(self._actions)

    monkeypatch.setattr(cw, "QMenu", _Menu)
    bundle, _spike = _feature_bundle(120)
    chart = _make_chart(bundle, 1000, 700)
    rect = next(r for k, r in chart._panel_rects() if k == "spot_cvd")
    pos = QPoint(int(rect.center().x()), int(rect.center().y()))
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, pos)
    chart.contextMenuEvent(event)
    assert [a.text for a in captured] == ["Закрепить CVD = 0 на этом баре"]
    captured.clear()
    chart.contextMenuEvent(event)
    action = captured[0]
    action.triggered.slots[0](False)
    assert chart.cvd_anchor_ts_ms is not None
    assert index_for_ts(chart._data.times_ms, chart.cvd_anchor_ts_ms) is not None

    captured.clear()
    chart.contextMenuEvent(event)
    texts = [a.text for a in captured]
    assert texts == ["Закрепить CVD = 0 на этом баре", "Сбросить якорь CVD"]
    reset_action = captured[1]
    reset_action.triggered.slots[0](False)
    assert chart.cvd_anchor_ts_ms is None

    captured.clear()
    price_rect = next(r for k, r in chart._panel_rects() if k == "price")
    price_pos = QPoint(
        int(price_rect.center().x()), int(price_rect.center().y())
    )
    price_event = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, price_pos, price_pos
    )
    chart.contextMenuEvent(price_event)
    assert captured == []

    # В режиме utc — disabled информационный пункт.
    raw, _ = _feature_raw(120)
    utc_bundle = build_dashboard_bundle(
        raw, DashboardParams(timeframe="1h", history_bars=200, visible_bars=100, cvd_mode="utc")
    )
    utc_chart = _make_chart(utc_bundle, 1000, 700)
    utc_rect = next(r for k, r in utc_chart._panel_rects() if k == "fut_cvd")
    utc_pos = QPoint(int(utc_rect.center().x()), int(utc_rect.center().y()))
    captured.clear()
    utc_chart.contextMenuEvent(
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, utc_pos, utc_pos)
    )
    assert [a.text for a in captured] == [
        "Якорь CVD доступен в режиме Окно / Видимое"
    ]
    assert captured[0].enabled is False
    utc_chart.deleteLater()
    chart.deleteLater()


# ==================== ТУЛБАР / SMOKE ====================


def test_toolbar_stage5b_panels_layers_fit_and_persistence(
    qapp, tmp_path
) -> None:
    from PySide6.QtWidgets import QFrame

    from app.core.config import ConfigService
    from app.tools.cvd_oi_flow.page import CvdOiFlowPage
    from tests.test_cvd_oi_flow_render import _make_bundle
    from tests.test_cvd_oi_flow_stage5a import _fit_checks, _load_page_font

    config = ConfigService(tmp_path / "config.json")
    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=config)
    font_ok = _load_page_font(page)
    page.apply_bundle(_make_bundle(300))

    assert [a.text() for a in page._panels_menu.actions()] == [
        "Price",
        "OI",
        "Spot CVD",
        "Futures CVD",
        "Funding Rate",
        "Basis / Premium",
    ]
    assert [a.text() for a in page._layers_menu.actions()][-2:] == [
        "Режим OI (лента)",
        "Абсорбция",
    ]
    assert page._panel_actions["basis"].isChecked() is False
    assert page.chart._visible_panels["basis"] is False

    page._panel_actions["basis"].setChecked(True)
    assert page.chart._visible_panels["basis"] is True
    page._regime_action.setChecked(True)
    page._absorption_action.setChecked(True)
    assert page.chart._show_regime is True
    assert page.chart._show_absorption is True

    bar = page.findChild(QFrame, "OiToolbar")
    assert bar is not None
    for width, height in ((1000, 700), (1400, 800)):
        page.resize(width, height)
        page.layout().activate()
        page.grab()
        if font_ok:
            assert page.width() == width
            assert bar.width() == width
            _fit_checks(bar, width, font_ok=True)
        else:
            _fit_checks(bar, bar.width(), font_ok=False)

    page._save_toolbar_state()
    raw = config.load_raw()
    assert raw["CVD_SHOW_BASIS"] is True
    assert raw["CVD_SHOW_REGIME"] is True
    assert raw["CVD_SHOW_ABSORPTION"] is True

    page2 = CvdOiFlowPage(params, 60, config=config)
    assert page2._panel_actions["basis"].isChecked() is True
    assert page2._regime_action.isChecked() is True
    assert page2._absorption_action.isChecked() is True
    assert page2.chart._show_regime is True
    assert page2.chart._show_absorption is True
    assert page2.chart._visible_panels["basis"] is True

    page2._reset_toolbar_defaults()
    assert page2.chart._show_regime is False
    assert page2.chart._show_absorption is False
    assert page2.chart._visible_panels["basis"] is False
    page2.deleteLater()
    page.deleteLater()


def test_offscreen_smoke_all_stage5a_5b_features_5000_bars_lod(
    qapp, tmp_path
) -> None:
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtWidgets import QFrame

    from app.core.config import ConfigService
    from app.tools.cvd_oi_flow.page import CvdOiFlowPage
    from tests.test_cvd_oi_flow_stage4 import _mouse
    from tests.test_cvd_oi_flow_stage5a import _fit_checks, _load_page_font

    bundle, _spike = _feature_bundle(5000, basis_kind="wave")
    params = bundle.params
    for width, height in ((1000, 700), (1400, 800)):
        config = ConfigService(tmp_path / f"cfg_{width}.json")
        page = CvdOiFlowPage(params, 60, config=config)
        font_ok = _load_page_font(page)
        page.resize(width, height)
        page.layout().activate()
        page.apply_bundle(bundle)
        chart = page.chart

        # Все фичи Stage 5A + 5B одновременно.
        page._panel_actions["basis"].setChecked(True)
        page._regime_action.setChecked(True)
        page._absorption_action.setChecked(True)
        page._bar_delta_action.setChecked(True)
        page._oi_unit_action.setChecked(True)
        page._oi_combo.setCurrentIndex(page._oi_combo.findData("line_delta"))
        n = chart._data.n
        anchor_ts = int(chart._data.times_ms[n - 100])
        chart.set_cvd_anchor_ts(anchor_ts)
        chart.viewport.visible_count = float(n)
        chart.viewport.anchor_from_end = -chart.viewport.default_right_padding(n)
        chart.viewport.clamp(n)
        page.layout().activate()
        pix = page.grab()
        assert not pix.isNull()
        assert chart._show_regime is True
        assert chart._show_absorption is True
        assert chart._show_bar_delta is True
        assert chart._oi_mode == "line_delta"
        assert chart._oi_unit == "usd"
        assert chart.cvd_anchor_ts_ms == anchor_ts
        assert chart._visible_panels["basis"] is True
        rect = chart._panel_rects()[0][1]
        slot = chart.viewport.slot_width(float(rect.width()), n)
        assert slot < 1.0  # 5000 баров в LOD
        builds = chart._base_build_count
        assert builds >= 1

        # Hover: 0 пересборок базового слоя.
        chart._update_hover_from_pos(
            QPointF(rect.left() + rect.width() * 0.5, rect.center().y())
        )
        chart.grab()
        assert chart._base_build_count == builds

        # СКМ-линейка: 0 пересборок базового слоя.
        p_start = QPointF(rect.left() + rect.width() * 0.3, rect.center().y())
        p_end = QPointF(p_start.x() + 80.0, p_start.y() - 30.0)
        middle = Qt.MouseButton.MiddleButton
        _mouse(chart, "press", p_start, button=middle, buttons=middle)
        _mouse(chart, "move", p_end, buttons=middle)
        _mouse(chart, "release", p_end, button=middle)
        assert chart.has_measure
        assert not chart.grab().isNull()
        assert chart._base_build_count == builds

        bar = page.findChild(QFrame, "OiToolbar")
        assert bar is not None
        if font_ok:
            assert page.width() == width
            assert bar.width() == width
            _fit_checks(bar, width, font_ok=True)
        else:
            _fit_checks(bar, bar.width(), font_ok=False)
        page.deleteLater()










