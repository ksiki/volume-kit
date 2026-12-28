"""Тесты Stage 2 CVD & OI Flow: LOD, масштабы, колоночные данные, кэш рендера."""

from __future__ import annotations

import os
import time

import numpy as np
import pandas as pd
import pytest

from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.models import (
    DashboardBar,
    DashboardBundle,
    DashboardParams,
    DashboardRaw,
)
from app.services.market_data.api_models import PremiumIndex
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.lod import (
    LOD_SLOT_MIN_PX,
    decimate_candles,
    decimate_funding,
    decimate_histogram,
    decimate_line_m4,
    funding_step_arrays,
    funding_visible_slice,
    should_decimate,
    x_coords,
)
from app.tools.cvd_oi_flow.scaling import (
    PanelScale,
    fmt_price,
    nice_step,
    times_to_x_float,
    value_to_y,
    values_to_y,
    y_bounds,
    y_bounds_np,
)
from app.tools.cvd_oi_flow.tooltip import build_tooltip_html
from app.tools.cvd_oi_flow.viewport import (
    DEFAULT_RIGHT_OFFSET_BARS,
    TimeViewport,
)

STEP = 3_600_000
NOW = (1_700_000_000_000 // STEP) * STEP + STEP // 2
LIVE_OPEN = (NOW // STEP) * STEP


class _Rect:
    """Минимальный duck-type QRectF для проверки value_to_y без Qt."""

    def __init__(self, top: float, height: float) -> None:
        self._top = top
        self._height = height

    def top(self) -> float:
        return self._top

    def bottom(self) -> float:
        return self._top + self._height

    def height(self) -> float:
        return self._height

    def center(self):
        class _Point:
            def __init__(self, y: float) -> None:
                self._y = y

            def y(self) -> float:
                return self._y

        return _Point(self._top + self._height / 2.0)


def _frame(opens: np.ndarray) -> pd.DataFrame:
    n = len(opens)
    base = 100.0 + np.arange(n, dtype=np.float64) * 0.5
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


def _make_opens(n_closed: int) -> np.ndarray:
    return LIVE_OPEN - np.arange(n_closed, -1, -1, dtype=np.int64) * STEP


def _make_raw(n_closed: int = 120) -> DashboardRaw:
    opens = _make_opens(n_closed)
    fut = _frame(opens)
    spot = _frame(opens[10:])
    bin_ts = np.delete(opens[20:], 3) if len(opens[20:]) > 3 else opens[20:]
    binance = pd.Series(
        np.arange(len(bin_ts), dtype=np.float64) + 1000.0,
        index=pd.Index(bin_ts, dtype="int64"),
    )
    bybit = pd.Series(
        np.arange(len(opens[5:]), dtype=np.float64) + 700.0,
        index=pd.Index(opens[5:], dtype="int64"),
    )
    funding = pd.Series(
        [0.01, -0.02, 0.015],
        index=pd.Index(
            [opens[-1] - 5 * STEP, opens[-1] - 2 * STEP, opens[-1]],
            dtype="int64",
        ),
    )
    return DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=fut,
        spot_klines=spot,
        spot_available=True,
        spot_symbol="BTCUSDT",
        oi_by_exchange={"binance": binance, "bybit": bybit},
        oi_available={"binance": True, "bybit": True},
        live_oi_by_exchange={"binance": 1234.5, "bybit": 123.0},
        funding_series=funding,
        premium=PremiumIndex(
            mark_price=100.0,
            index_price=99.5,
            last_funding_rate_pct=0.01,
            next_funding_time_ms=NOW + STEP,
        ),
        enabled_exchanges=("binance", "bybit"),
        fetched_at_ms=NOW,
        anchor_open_ms=int(opens[0]),
    )


def _make_bundle(n_closed: int = 120, *, include_bars: bool = True):
    raw = _make_raw(n_closed)
    params = DashboardParams(
        timeframe="1h", history_bars=n_closed, visible_bars=100
    )
    return build_dashboard_bundle(raw, params, include_bars=include_bars)


# ==================== SCALING ====================


def test_nice_step_cases() -> None:
    assert nice_step(0.0) == 1.0
    assert nice_step(-5.0) == 1.0
    assert nice_step(float("nan")) == 1.0
    assert nice_step(float("inf")) == 1.0
    assert nice_step(10.0, 5) == 2.0
    assert nice_step(1.0, 5) == 0.2
    assert nice_step(1e-3, 5) == pytest.approx(2e-4)
    assert nice_step(1.7, 5) == pytest.approx(0.5)


def test_y_bounds_variants() -> None:
    assert y_bounds([]) is None
    assert y_bounds([float("nan"), None]) is None
    low, high = y_bounds([], include_zero=True)
    assert low < 0.0 < high
    low, high = y_bounds([1.0, 2.0], pad_ratio=0.0)
    assert (low, high) == (1.0, 2.0)
    low, high = y_bounds([1.0, 2.0], pad_ratio=0.0, min_span=4.0)
    assert low == pytest.approx(-0.5)
    assert high == pytest.approx(3.5)
    low, high = y_bounds([5.0, 5.0], pad_ratio=0.0)
    assert low < 5.0 < high
    low, high = y_bounds([2.0, 3.0], include_zero=True, pad_ratio=0.0)
    assert (low, high) == (0.0, 3.0)


def test_y_bounds_np_matches_y_bounds() -> None:
    rng = np.random.default_rng(7)
    for _ in range(20):
        values = rng.normal(0.0, 10.0, size=50)
        values[rng.random(50) < 0.2] = np.nan
        expected = y_bounds(values.tolist(), include_zero=True, pad_ratio=0.11)
        actual = y_bounds_np(values, include_zero=True, pad_ratio=0.11)
        assert expected is not None and actual is not None
        assert expected[0] == pytest.approx(actual[0], abs=1e-12)
        assert expected[1] == pytest.approx(actual[1], abs=1e-12)
    assert y_bounds([], include_zero=False) is None
    assert y_bounds_np(np.empty(0), include_zero=False) is None


def test_values_to_y_matches_scalar() -> None:
    rect = _Rect(10.0, 200.0)
    values = [0.0, 1.5, -2.25, 10.0]
    vec = values_to_y(values, 10.0, 200.0, -3.0, 11.0)
    for i, value in enumerate(values):
        assert vec[i] == pytest.approx(
            value_to_y(value, rect, -3.0, 11.0), abs=1e-12
        )
    assert value_to_y(5.0, rect, 1.0, 1.0) == rect.center().y()
    degenerate = values_to_y([1.0, 2.0], 10.0, 200.0, 1.0, 1.0)
    assert list(degenerate) == [110.0, 110.0]


def test_fmt_price() -> None:
    assert fmt_price(1234.5, 10.0) == "1,234"
    assert fmt_price(1.2345, 0.001) == "1.234"
    assert fmt_price(1.0, 0.0) == "1"


def test_panel_scale_auto_and_manual() -> None:
    scale = PanelScale()
    assert scale.resolve((1.0, 2.0)) == (1.0, 2.0)
    manual = PanelScale(auto=False, min_val=0.0, max_val=5.0)
    assert manual.resolve((1.0, 2.0)) == (0.0, 5.0)
    invalid = PanelScale(auto=False, min_val=5.0, max_val=1.0)
    assert invalid.resolve((1.0, 2.0)) == (1.0, 2.0)
    assert PanelScale().resolve(None) is None


def _scalar_index_pos(times: np.ndarray, ts_ms: int, step: int) -> float:
    n = len(times)
    pos = int(np.searchsorted(times, ts_ms, side="right")) - 1
    if pos < 0:
        return float(pos + 1) + (ts_ms - int(times[0])) / max(1, step)
    if pos >= n - 1:
        return float(pos) + (ts_ms - int(times[pos])) / max(1, step)
    span = int(times[pos + 1]) - int(times[pos])
    frac = (ts_ms - int(times[pos])) / span if span > 0 else 0.0
    return float(pos) + frac


def test_times_to_x_float_matches_scalar() -> None:
    times = np.array(
        [1_000, 4_600_000, 8_200_000, 15_400_000, 25_000_000], dtype=np.int64
    )
    start = 0.4
    slot = 2.5
    left = 10.0
    queries = np.array(
        [
            0,
            999,
            1_000,
            2_800_000,
            4_600_000,
            9_000_000,
            25_000_000,
            30_000_000,
        ],
        dtype=np.int64,
    )
    xs = times_to_x_float(queries, times, STEP, start, slot, left)
    for i, ts in enumerate(queries):
        expected = left + (
            _scalar_index_pos(times, int(ts), STEP) - start + 0.5
        ) * slot
        assert xs[i] == pytest.approx(expected, abs=1e-9)
    empty_times = np.empty(0, dtype=np.int64)
    assert list(times_to_x_float([1, 2], empty_times, STEP, 0.0, 1.0, 7.0)) == [
        7.0,
        7.0,
    ]


def test_x_coords_matches_formula() -> None:
    idx = np.array([3, 4, 5], dtype=np.int64)
    xs = x_coords(idx, start=1.25, slot=0.75, left=10.0)
    for i, index in enumerate(idx):
        assert xs[i] == pytest.approx(10.0 + (index - 1.25 + 0.5) * 0.75)


# ==================== VIEWPORT ====================


def test_viewport_edge_cases() -> None:
    vp = TimeViewport()
    assert vp.right_offset_bars == DEFAULT_RIGHT_OFFSET_BARS
    vp.clamp(0)
    assert vp.visible_count == 20.0 and vp.anchor_from_end == 0.0
    vp.reset(0)
    assert vp.visible_count == 20.0
    assert vp.view_start_end(0) == (0.0, 0.0)
    assert vp.slot_width(100.0, 0) == 0.0
    assert vp.index_at_x(50.0, 0.0, 100.0, 0) is None

    vp.reset(1)
    assert vp.visible_count == 1.0
    # При одном баре паддинг = 0 (бар по центру)
    assert vp.anchor_from_end == 0.0
    assert vp.view_start_end(1) == (0.0, 0.0)
    assert vp.x_for_index(0, 10.0, 100.0, 1) == pytest.approx(60.0)

    vp.reset(50)
    assert vp.visible_count == 50.0
    # Все 50 баров помещаются в окне — future-паддинг не сдвигает данные.
    assert vp.anchor_from_end == 0.0
    vp.reset(500)
    assert vp.visible_count == 110.0
    assert vp.anchor_from_end == pytest.approx(-DEFAULT_RIGHT_OFFSET_BARS)
    start, end = vp.view_start_end(500)
    assert vp.default_right_padding(500) == pytest.approx(
        DEFAULT_RIGHT_OFFSET_BARS
    )
    assert start == pytest.approx(500 - 110.0 + DEFAULT_RIGHT_OFFSET_BARS)
    assert end == pytest.approx(499.0 + DEFAULT_RIGHT_OFFSET_BARS)
    assert vp.slot_width(1100.0, 500) == pytest.approx(10.0)
    x = vp.x_for_index(450, 10.0, 1100.0, 500)
    assert vp.index_at_x(x, 10.0, 1100.0, 500) == 450
    assert vp.index_at_x(-5000.0, 10.0, 1100.0, 500) is None
    assert vp.index_at_x(5000.0, 10.0, 1100.0, 500) is None

    # zoom: якорь под курсором остаётся на месте
    vp.reset(500)
    vp.anchor_from_end = 100.0
    before_start, _ = vp.view_start_end(500)
    fraction = 0.3
    anchor_index = before_start + fraction * vp.visible_count
    vp.zoom(0.5, fraction, 500)
    after_start, _ = vp.view_start_end(500)
    assert after_start + fraction * vp.visible_count == pytest.approx(
        anchor_index
    )
    for _ in range(30):
        vp.zoom(0.5, 0.5, 500)
    assert vp.visible_count == 20.0
    for _ in range(30):
        vp.zoom(1.5, 0.5, 500)
    assert vp.visible_count == 500.0
    # Правый паддинг (отрицательный anchor) в пределах future-лимита
    assert 0.0 >= vp.anchor_from_end >= -vp.max_future()
    vp.reset(500)
    vp.pan(1e6, 1100.0, 500)
    assert vp.anchor_from_end == pytest.approx(500.0 - vp.visible_count)
    vp.pan(-1e6, 1100.0, 500)
    assert vp.anchor_from_end == pytest.approx(-vp.max_future())
    # right_offset_bars не влияет напрямую на математику view_start_end
    vp2 = TimeViewport(right_offset_bars=5.0)
    vp3 = TimeViewport()
    assert vp2.view_start_end(500) == vp3.view_start_end(500)
    assert vp2.slot_width(1100.0, 500) == vp3.slot_width(1100.0, 500)


def test_should_decimate_threshold() -> None:
    assert LOD_SLOT_MIN_PX == 1.0
    assert should_decimate(1400.0, 1400.0) is False
    assert should_decimate(1401.0, 1400.0) is True
    assert should_decimate(5000.0, 1400.0) is True
    assert should_decimate(110.0, 1400.0) is False
    assert should_decimate(0.0, 1400.0) is False
    assert should_decimate(100.0, 0.0) is False


# ==================== LOD ====================


def test_decimate_candles_preserves_extrema() -> None:
    xs = np.array([10.2, 10.6, 10.9, 11.4, 12.1, 12.8], dtype=np.float64)
    opens = np.array([10.0, 11.0, 10.5, 10.2, 12.0, 12.5])
    highs = np.array([10.5, 15.0, 11.2, 10.8, 12.4, 12.9])
    lows = np.array([9.5, 10.2, 8.0, 10.0, 11.7, 12.2])
    closes = np.array([10.8, 10.6, 10.9, 10.4, 12.3, 12.4])
    lod = decimate_candles(xs, opens, highs, lows, closes)
    # колонки: 10 (3 бара), 11 (1), 12 (2)
    assert list(lod.cols) == [10, 11, 12]
    assert lod.open[0] == 10.0
    assert lod.high[0] == 15.0
    assert lod.low[0] == 8.0
    assert lod.close[0] == 10.9
    assert bool(lod.up[0]) is True
    assert lod.open[1] == 10.2
    assert lod.high[1] == 10.8
    assert lod.low[1] == 10.0
    assert lod.close[1] == 10.4
    assert bool(lod.up[1]) is True
    assert lod.open[2] == 12.0
    assert lod.close[2] == 12.4
    assert bool(lod.up[2]) is True
    empty = decimate_candles(
        np.empty(0), np.empty(0), np.empty(0), np.empty(0), np.empty(0)
    )
    assert empty.cols.size == 0


def test_decimate_line_m4_peaks_nan_and_breaks() -> None:
    xs = np.arange(20, dtype=np.float64)
    ys = np.array(
        [
            1.0, 2.0, 30.0, 1.5, 1.2, 1.1, -25.0, 1.3, 1.0, 1.1,
            np.nan, 5.0, 4.0, 50.0, 4.5, 4.2, 4.1, 4.0, 4.3, 4.4,
        ]
    )
    breaks = np.zeros(20, dtype=bool)
    breaks[12] = True
    lod = decimate_line_m4(xs, ys, breaks)
    # сегменты: [0..9], одиночная точка idx 11, [12..19] после break
    assert len(lod.single_points) == 1
    assert lod.single_points[0][1] == pytest.approx(5.0)
    assert len(lod.segments) == 2
    seg0_x, seg0_y = lod.segments[0]
    assert seg0_y.max() == pytest.approx(30.0)
    assert seg0_y.min() == pytest.approx(-25.0)
    assert list(seg0_x) == sorted(seg0_x)
    assert seg0_x.max() < 10.0
    seg1_x, seg1_y = lod.segments[1]
    assert seg1_y.max() == pytest.approx(50.0)
    assert list(seg1_x) == sorted(seg1_x)
    assert seg1_x.min() > 10.0


def test_decimate_line_m4_long_run_keeps_m4_points() -> None:
    # 10 баров в одну колонку 5: first=0, max=7(idx 2), min=-9(idx 4), last=1
    xs = np.full(10, 5.43, dtype=np.float64)
    ys = np.array([0.0, 3.0, 7.0, 2.0, -9.0, 1.0, -2.0, 4.0, 0.5, 1.0])
    lod = decimate_line_m4(xs, ys, None)
    assert len(lod.segments) == 1
    seg_x, seg_y = lod.segments[0]
    assert list(seg_y) == [0.0, 7.0, -9.0, 1.0]
    assert all(x == pytest.approx(5.43) for x in seg_x)


def test_decimate_line_m4_all_nan() -> None:
    xs = np.arange(5, dtype=np.float64)
    lod = decimate_line_m4(xs, np.full(5, np.nan), None)
    assert lod.segments == [] and lod.single_points == []


def test_decimate_histogram_preserves_signed_spikes() -> None:
    xs = np.array([10.1, 10.4, 10.8, 11.2, 11.7], dtype=np.float64)
    vals = np.array([100.0, -250.0, 5.0, -3.0, np.nan])
    lod = decimate_histogram(xs, vals)
    assert list(lod.cols) == [10, 11]
    assert lod.up[0] == pytest.approx(100.0)
    assert lod.down[0] == pytest.approx(-250.0)
    assert lod.up[1] == pytest.approx(0.0)
    assert lod.down[1] == pytest.approx(-3.0)
    empty = decimate_histogram(np.arange(5.0), np.full(5, np.nan))
    assert empty.cols.size == 0


# ==================== FUNDING LOD ====================


def test_funding_visible_slice_boundaries() -> None:
    times = np.array([1000, 2000, 3000, 4000, 5000], dtype=np.int64)
    window = funding_visible_slice(times, 2000, 5000)
    # событие == t_start -> prev_event, в срез не входит
    assert window.prev_idx == 1
    assert window.vis_start == 2
    # событие == t_end включено (bisect_right)
    assert window.vis_end == 5
    before = funding_visible_slice(times, 0, 6000)
    assert before.prev_idx == -1
    assert (before.vis_start, before.vis_end) == (0, 5)
    empty = funding_visible_slice(times, 100, 200)
    assert empty.prev_idx == -1 and empty.vis_start == empty.vis_end


def test_funding_step_arrays_parity() -> None:
    times = np.array([1000, 2000, 3000, 4000, 5000], dtype=np.int64)
    rates = np.array([0.01, 0.02, 0.02, -0.03, 0.04])
    window = funding_visible_slice(times, 2000, 5000)
    step = funding_step_arrays(times, rates, window, 2000, 5000)
    assert list(step.seg_starts) == [2000.0, 3000.0, 4000.0, 5000.0]
    assert list(step.seg_ends) == [3000.0, 4000.0, 5000.0, 5000.0]
    assert list(step.seg_rates) == [0.02, 0.02, -0.03, 0.04]
    assert list(step.trans_times) == [3000.0, 4000.0, 5000.0]
    assert list(step.trans_from) == [0.02, 0.02, -0.03]
    assert list(step.trans_to) == [0.02, -0.03, 0.04]
    assert list(step.marker_rates) == [0.02, -0.03, 0.04]

    no_prev = funding_visible_slice(times, 0, 6000)
    step2 = funding_step_arrays(times, rates, no_prev, 0, 6000)
    assert list(step2.seg_starts) == [1000.0, 2000.0, 3000.0, 4000.0, 5000.0]
    assert list(step2.seg_ends) == [
        2000.0, 3000.0, 4000.0, 5000.0, 6000.0,
    ]
    assert list(step2.seg_rates) == [0.01, 0.02, 0.02, -0.03, 0.04]
    assert len(step2.trans_times) == 4
    assert step2.marker_rates.size == 5

    empty_window = funding_visible_slice(times, 100, 200)
    step3 = funding_step_arrays(times, rates, empty_window, 100, 200)
    assert step3.seg_starts.size == 0 and step3.marker_times.size == 0


def _manual_step(seg_rates, trans_from, trans_to, marker_rates):
    from app.tools.cvd_oi_flow.lod import FundingStepData

    m = len(seg_rates)
    return FundingStepData(
        seg_starts=np.arange(m, dtype=np.float64),
        seg_ends=np.arange(1, m + 1, dtype=np.float64),
        seg_rates=np.asarray(seg_rates, dtype=np.float64),
        trans_times=np.arange(len(trans_from), dtype=np.float64),
        trans_from=np.asarray(trans_from, dtype=np.float64),
        trans_to=np.asarray(trans_to, dtype=np.float64),
        marker_times=np.arange(len(marker_rates), dtype=np.float64),
        marker_rates=np.asarray(marker_rates, dtype=np.float64),
        has_prev=True,
    )


def test_decimate_funding_merges_constant_runs_and_edges() -> None:
    step = _manual_step(
        [0.01, 0.01, 0.02], [0.01, 0.01], [0.01, 0.02], [0.01, 0.02]
    )
    x1 = np.array([10.0, 20.0, 30.0])
    x2 = np.array([20.0, 30.0, 40.0])
    tx = np.array([20.0, 30.0])
    mx = np.array([20.0, 30.0])
    lod = decimate_funding(
        step, x1, x2, tx, mx,
        decimate=True, left=0.0, right=50.0,
        first_edge_left=True, last_edge_right=True,
    )
    assert list(lod.seg_rates) == [0.01, 0.02]
    assert list(lod.seg_x1) == [0.0, 30.0]
    assert list(lod.seg_x2) == [30.0, 50.0]
    raw = decimate_funding(
        step, x1, x2, tx, mx,
        decimate=False, left=0.0, right=50.0,
        first_edge_left=True, last_edge_right=True,
    )
    assert list(raw.seg_rates) == [0.01, 0.01, 0.02]
    assert raw.seg_x1[0] == 0.0 and raw.seg_x2[-1] == 50.0


def test_decimate_funding_preserves_sign_flips_and_markers() -> None:
    step = _manual_step(
        [0.01],
        [0.01, 0.02, -0.01, 0.03],
        [0.02, -0.01, 0.03, 0.04],
        [0.01, 0.03, -0.02, 0.05],
    )
    trans_x = np.array([10.0, 10.2, 10.4, 10.6])
    lod = decimate_funding(
        step,
        np.array([0.0]),
        np.array([15.0]),
        trans_x,
        trans_x,
        decimate=True,
        left=0.0,
        right=20.0,
        first_edge_left=False,
        last_edge_right=True,
    )
    # все 4 перехода в одной колонке 10 -> first, last, widest
    assert lod.trans_x.size == 3
    assert lod.trans_to[-1] == pytest.approx(0.04)
    # маркеры в колонке 10: min (-0.02) и max (0.05)
    assert lod.marker_rates.max() == pytest.approx(0.05)
    assert lod.marker_rates.min() == pytest.approx(-0.02)
    assert set(np.sign(lod.marker_rates).tolist()) == {-1.0, 1.0}
    assert lod.seg_x2[-1] == 20.0


# ==================== CHART DATA ====================


def test_chart_data_matches_bundle_bars() -> None:
    bundle = _make_bundle(60)
    data = ChartData.from_bundle(bundle)
    n = len(bundle)
    assert n == len(bundle.bars) == bundle.times_ms.size
    assert data.n == n
    assert data.open[3] == pytest.approx(bundle.bars[3].open)
    assert data.close[-1] == pytest.approx(bundle.bars[-1].close)
    np.testing.assert_allclose(
        data.fut_cvd,
        [
            np.nan if b.fut_cvd_usd is None else b.fut_cvd_usd
            for b in bundle.bars
        ],
        equal_nan=True,
    )
    np.testing.assert_array_equal(
        data.fut_breaks, [b.fut_cvd_break_before for b in bundle.bars]
    )
    assert list(data.oi_by_exchange) == list(bundle.oi_by_exchange)
    assert data.live_index == n - 1
    assert data.live_progress == pytest.approx(bundle.bars[-1].live_progress)
    assert data.is_live(n - 1) is True
    assert data.is_live(0) is False
    for ts in (int(bundle.times_ms[0]) - 1, int(bundle.times_ms[10]), NOW):
        assert data.funding_rate_asof(ts) == bundle.funding_rate_asof(ts)
    assert data.oi_series(None) is data.oi_total
    missing = data.oi_series("okx")
    assert missing.shape == (n,) and np.isnan(missing).all()
    assert data.funding_rate_asof(int(bundle.funding_times_ms[0]) - 1) is None


def test_chart_data_without_bars_parity() -> None:
    with_bars = _make_bundle(60, include_bars=True)
    without_bars = _make_bundle(60, include_bars=False)
    assert without_bars.bars == []
    assert len(with_bars.bars) == without_bars.bar_count == len(without_bars)
    d1 = ChartData.from_bundle(with_bars)
    d2 = ChartData.from_bundle(without_bars)
    for field in (
        "times_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "fut_delta",
        "spot_delta",
        "fut_cvd",
        "spot_cvd",
        "fut_breaks",
        "spot_breaks",
        "oi_total",
        "oi_delta",
        "funding_times",
        "funding_rates",
    ):
        np.testing.assert_array_equal(
            getattr(d1, field), getattr(d2, field), err_msg=field
        )
    assert d1.live_index == d2.live_index
    assert d1.live_progress == pytest.approx(d2.live_progress)
    assert d2.funding_times.size == 3
    assert without_bars.last_price == pytest.approx(with_bars.last_price)


def _legacy_bundle() -> DashboardBundle:
    bars = []
    for i in range(4):
        bars.append(
            DashboardBar(
                open_time_ms=(i + 1) * STEP,
                close_time_ms=(i + 2) * STEP,
                open=100.0 + i,
                high=101.0 + i,
                low=99.0 + i,
                close=100.5 + i,
                volume=10.0,
                quote_volume=1000.0,
                taker_buy=6.0,
                taker_buy_quote=600.0,
                fut_delta_usd=200.0,
                spot_delta_usd=None if i == 0 else 100.0,
                fut_cvd_usd=None if i == 0 else 50.0 * i,
                spot_cvd_usd=None,
                fut_cvd_break_before=False,
                spot_cvd_break_before=False,
                oi_total=None if i < 2 else 2000.0 + i,
                oi_by_exchange={} if i < 2 else {"binance": 1500.0 + i},
                is_live=(i == 3),
                live_progress=0.4,
            )
        )
    return DashboardBundle(
        symbol="BTCUSDT",
        base_asset="BTC",
        timeframe="1h",
        params=DashboardParams(),
        bars=bars,
        step_ms=STEP,
        oi_available_from_ms=3 * STEP,
        oi_active_exchanges=["binance"],
    )


def test_chart_data_fallback_from_bars() -> None:
    bundle = _legacy_bundle()
    assert len(bundle) == 4
    data = ChartData.from_bundle(bundle)
    assert data.n == 4
    np.testing.assert_array_equal(
        data.times_ms, [STEP, 2 * STEP, 3 * STEP, 4 * STEP]
    )
    assert data.live_index == 3
    assert data.live_progress == pytest.approx(0.4)
    assert np.isnan(data.spot_delta[0])
    assert data.spot_delta[1] == pytest.approx(100.0)
    assert np.isnan(data.oi_total[0])
    np.testing.assert_allclose(
        data.oi_delta, [np.nan, np.nan, np.nan, 1.0], equal_nan=True
    )
    assert np.isnan(data.oi_by_exchange["binance"][0])
    assert data.oi_by_exchange["binance"][2] == pytest.approx(1502.0)
    assert data.funding_times.size == 0


# ==================== TOOLTIP ====================


def test_tooltip_html_matches_old_format() -> None:
    bundle = _make_bundle(60)
    data = ChartData.from_bundle(bundle)
    index = len(bundle.bars) - 1
    html = build_tooltip_html(data, bundle, index)
    assert "LIVE" in html and str(bundle.timeframe) in html
    assert "O: " in html and " · H: " in html and " · L: " in html
    assert " · C: " in html
    assert "Spot delta" in html
    assert "Futures delta: <b>" in html
    assert "Futures CVD:" in html and "Spot CVD:" in html
    assert "Bin " in html and "Byb " in html
    assert "Фандинг:" in html
    assert "$" in html


def test_tooltip_unavailable_states() -> None:
    bundle = _legacy_bundle()
    data = ChartData.from_bundle(bundle)
    html0 = build_tooltip_html(data, bundle, 0)
    assert "Spot: недоступен" in html0
    assert "OI: нет истории (>30д)" in html0
    html2 = build_tooltip_html(data, bundle, 2)
    assert "OI: <b>2.0K BTC</b>" in html2
    assert "Bin 1.5K" in html2
    html3 = build_tooltip_html(data, bundle, 3)
    assert "LIVE 40%" in html3
    html1 = build_tooltip_html(data, bundle, 1)
    assert "LIVE" not in html1


# ==================== ENGINE include_bars ====================


def test_include_bars_parity_engine() -> None:
    params = DashboardParams(
        timeframe="1h", history_bars=80, visible_bars=100
    )
    bundle_true = build_dashboard_bundle(_make_raw(80), params)
    bundle_false = build_dashboard_bundle(
        _make_raw(80), params, include_bars=False
    )
    assert bundle_true.bars
    assert bundle_false.bars == []
    assert bundle_true.bar_count == bundle_false.bar_count
    assert bundle_true.bar_count == len(bundle_true.bars)
    assert len(bundle_true) == len(bundle_false) == len(bundle_true.bars)
    for name in (
        "times_ms",
        "open_arr",
        "high_arr",
        "low_arr",
        "close_arr",
        "volume_arr",
        "quote_volume_arr",
        "fut_delta_usd",
        "spot_delta_usd",
        "fut_cvd_usd",
        "spot_cvd_usd",
        "fut_cvd_breaks",
        "spot_cvd_breaks",
        "oi_total",
        "oi_delta",
        "oi_usd_total",
        "funding_times_ms",
        "funding_rates_pct",
    ):
        np.testing.assert_array_equal(
            getattr(bundle_true, name),
            getattr(bundle_false, name),
            err_msg=name,
        )
    assert list(bundle_false.oi_by_exchange) == list(bundle_true.oi_by_exchange)
    for ex in bundle_true.oi_by_exchange:
        np.testing.assert_array_equal(
            bundle_true.oi_by_exchange[ex], bundle_false.oi_by_exchange[ex]
        )
    assert bundle_false.last_price == pytest.approx(
        bundle_true.bars[-1].close
    )
    assert bundle_false.live_open_time_ms == bundle_true.live_open_time_ms
    assert bundle_false.oi_available_from_ms == bundle_true.oi_available_from_ms
    assert bundle_false.funding_available == bundle_true.funding_available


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


def _make_chart(qapp, bundle, width: int = 800, height: int = 600):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()
    return chart


def test_render_cache_hits_and_invalidations(qapp, monkeypatch) -> None:
    import app.tools.cvd_oi_flow.chart_widget as chart_widget_module

    calls: list[int] = []
    original_html = chart_widget_module.build_tooltip_html

    def _counting_html(*args, **kwargs):
        calls.append(1)
        return original_html(*args, **kwargs)

    monkeypatch.setattr(
        chart_widget_module, "build_tooltip_html", _counting_html
    )
    from PySide6.QtCore import QPointF

    chart = _make_chart(qapp, _make_bundle(120), 800, 600)
    assert chart._base_build_count == 1
    assert chart._overlay_paint_count == 1

    chart.grab()
    assert chart._base_build_count == 1
    assert chart._overlay_paint_count == 2

    rect = chart._panel_rects()[0][1]
    pos = QPointF(rect.left() + rect.width() * 0.5, rect.center().y())
    chart._update_hover_from_pos(pos)
    assert chart.viewport.hover_index is not None
    # Popup tooltip выключен по умолчанию (только Alt): HTML не строится.
    assert len(calls) == 0
    chart.grab()
    assert chart._base_build_count == 1
    assert chart._overlay_paint_count == 3

    # Alt зажат: HTML строится, база не инвалидируется.
    chart._alt_down = True
    chart._update_tooltip()
    assert len(calls) == 1
    # Тот же индекс и Y-сдвиг: HTML не пересобирается, base не инвалидируется.
    chart._update_hover_from_pos(QPointF(pos.x() + 0.5, pos.y() + 0.5))
    assert len(calls) == 1
    chart._alt_down = False
    chart.grab()
    assert chart._base_build_count == 1
    assert chart._overlay_paint_count == 4

    chart.viewport.zoom(0.8, 0.5, chart._data.n)
    chart.grab()
    assert chart._base_build_count == 2

    chart.set_panel_visibility(
        {
            "price": True,
            "oi": False,
            "spot_cvd": True,
            "fut_cvd": True,
            "funding": False,
        }
    )
    chart.grab()
    assert chart._base_build_count == 3

    chart.set_display_modes(
        price_mode="line", oi_mode="delta", oi_show_exchanges=True
    )
    chart.grab()
    assert chart._base_build_count == 4

    chart.resize(900, 620)
    chart.grab()
    assert chart._base_build_count == 5

    chart._test_dpr = 1.5
    chart.grab()
    assert chart._base_build_count == 6
    assert chart._base_pixmap is not None
    assert chart._base_pixmap.devicePixelRatio() == pytest.approx(1.5)
    assert chart._base_pixmap.width() == 1350
    assert chart._base_pixmap.height() == 930

    chart.set_bundle(_make_bundle(120), reset_view=False)
    chart.grab()
    assert chart._base_build_count == 7

    chart.invalidate_render_cache()
    chart.grab()
    assert chart._base_build_count == 8


def test_legacy_bundle_chart_smoke(qapp) -> None:
    from PySide6.QtCore import QPointF

    bundle = _legacy_bundle()
    chart = _make_chart(qapp, bundle, 700, 500)
    assert chart._data is not None and chart._data.n == 4
    assert chart._base_build_count == 1
    assert not chart.grab().isNull()
    rect = chart._panel_rects()[0][1]
    chart._update_hover_from_pos(
        QPointF(rect.left() + rect.width() * 0.05, rect.center().y())
    )
    assert chart.viewport.hover_index == 0
    assert chart._base_build_count == 1
    # Popup tooltip доступен только при зажатом Alt.
    assert chart._tooltip_label.text() == ""
    chart._alt_down = True
    chart._update_tooltip()
    assert "Spot: недоступен" in chart._tooltip_label.text()


def test_offscreen_page_5000_bars(qapp) -> None:
    from PySide6.QtCore import QPointF

    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    bundle = _make_bundle(5000, include_bars=False)
    assert bundle.bars == []
    assert len(bundle) == 5001
    params = DashboardParams(
        timeframe="1h", history_bars=5000, visible_bars=100
    )
    page = CvdOiFlowPage(params, 60, config=None)
    page.resize(1400, 900)
    page.layout().activate()
    page.chart.resize(1400, 800)
    page.apply_bundle(bundle)
    chart = page.chart
    chart.viewport.visible_count = float(chart._data.n)
    chart.viewport.clamp(chart._data.n)
    pixmap = page.grab()
    assert not pixmap.isNull()
    assert chart._base_build_count == 1
    overlays_before = chart._overlay_paint_count
    rect = chart._panel_rects()[0][1]
    pos = QPointF(rect.left() + rect.width() * 0.5, rect.center().y())
    chart._update_hover_from_pos(pos)
    assert chart.viewport.hover_index is not None
    second = chart.grab()
    assert not second.isNull()
    assert chart._base_build_count == 1
    assert chart._overlay_paint_count == overlays_before + 1
    page.deleteLater()


def test_benchmark_render_pipeline(qapp) -> None:
    import warnings

    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    raw = _make_raw(5000)
    params = DashboardParams(
        timeframe="1h", history_bars=5000, visible_bars=100
    )
    build_dashboard_bundle(raw, params)  # прогрев

    def _avg_ms(fn, repeats: int = 2) -> float:
        samples = []
        for _ in range(repeats):
            started = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - started) * 1000.0)
        return sum(samples) / len(samples)

    true_ms = _avg_ms(
        lambda: build_dashboard_bundle(raw, params, include_bars=True)
    )
    false_ms = _avg_ms(
        lambda: build_dashboard_bundle(raw, params, include_bars=False)
    )
    bundle = build_dashboard_bundle(raw, params, include_bars=False)
    chart = CvdOiFlowChart()
    chart.resize(1400, 800)
    chart.set_bundle(bundle, reset_view=True)
    n = chart._data.n
    lines: list[str] = []
    for dpr in (1.0, 1.5):
        chart._test_dpr = dpr
        for visible in (110, 1000, 5000):
            chart.viewport.visible_count = float(visible)
            chart.viewport.anchor_from_end = 0.0
            chart.viewport.clamp(n)
            chart.viewport.hover_index = None
            chart.invalidate_render_cache()
            chart.grab()  # прогрев QPixmap/шрифтов
            base_samples = []
            for _ in range(2):
                chart.invalidate_render_cache()
                started = time.perf_counter()
                chart.grab()
                base_samples.append((time.perf_counter() - started) * 1000.0)
            base_ms = sum(base_samples) / len(base_samples)
            hover_index = chart._visible_indices()[1]
            overlay_samples = []
            for k in range(4):
                chart.viewport.hover_index = hover_index if k % 2 == 0 else None
                started = time.perf_counter()
                chart.grab()
                overlay_samples.append(
                    (time.perf_counter() - started) * 1000.0
                )
            overlay_ms = sum(overlay_samples) / len(overlay_samples)
            lines.append(
                f"dpr={dpr:.1f} visible={visible}: "
                f"base={base_ms:.2f} ms, overlay={overlay_ms:.2f} ms"
            )
    report = (
        "BENCHMARK build_dashboard_bundle 5000 bars: "
        f"include_bars=True {true_ms:.2f} ms, "
        f"include_bars=False {false_ms:.2f} ms; render (1400x800): "
        + "; ".join(lines)
    )
    print(report)
    warnings.warn(report, UserWarning, stacklevel=1)
    assert false_ms <= true_ms + 5.0
