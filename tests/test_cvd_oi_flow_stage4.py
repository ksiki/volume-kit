"""Тесты Stage 4 CVD & OI Flow: рисунки (HLine/TrendLine/VLine) и линейка потока рынка."""

from __future__ import annotations

import os

import numpy as np
import pytest

from app.services.cvd_oi_flow.models import DashboardParams
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.drawing_renderer import (
    HUD_TOP_MARGIN,
    compute_hud_rect,
    measure_hud_rows,
    measure_hud_summary,
)
from app.tools.cvd_oi_flow.drawings import (
    BODY_HIT_PX,
    HANDLE_HIT_PX,
    HLine,
    MeasureStats,
    PanelGeometry,
    TrendLine,
    VLine,
    compute_measure_stats,
    dragged_trend_body,
    dragged_vline_ts,
    format_duration,
    geom_value_to_y,
    geom_y_to_value,
    hit_test_drawings,
    is_drawing_visible,
    point_segment_distance,
    scope_for_panel,
    snap_to_ohlc,
    snap_ts_ms,
    ts_to_bar_index,
    ts_to_x,
    x_to_ts_ms,
)

HOUR_MS = 3_600_000


def _make_data(
    n: int = 6,
    *,
    step_ms: int = HOUR_MS,
    start_ms: int = 1_704_132_000_000,  # 2024-01-05 22:00 UTC
    close=None,
    oi_total=None,
    fut_delta=None,
    spot_delta=None,
    fut_cvd=None,
    spot_cvd=None,
) -> ChartData:
    times = start_ms + np.arange(n, dtype=np.int64) * step_ms
    base_close = np.arange(1, n + 1, dtype=np.float64) * 100.0
    close_arr = np.asarray(
        close if close is not None else base_close, dtype=np.float64
    )
    open_arr = close_arr - 1.0
    fut_delta_arr = np.asarray(
        fut_delta if fut_delta is not None else np.ones(n) * 10.0, dtype=np.float64
    )
    spot_delta_arr = np.asarray(
        spot_delta if spot_delta is not None else np.ones(n) * 5.0, dtype=np.float64
    )
    fut_cvd_arr = np.asarray(
        fut_cvd if fut_cvd is not None else np.cumsum(fut_delta_arr), dtype=np.float64
    )
    spot_cvd_arr = np.asarray(
        spot_cvd if spot_cvd is not None else np.cumsum(spot_delta_arr),
        dtype=np.float64,
    )
    oi_arr = np.asarray(
        oi_total if oi_total is not None else np.ones(n) * 1000.0,
        dtype=np.float64,
    )
    empty_i = np.empty(0, dtype=np.int64)
    empty_f = np.empty(0, dtype=np.float64)
    return ChartData(
        n=n,
        times_ms=times,
        open=open_arr,
        high=close_arr + 2.0,
        low=open_arr - 2.0,
        close=close_arr,
        volume=np.ones(n),
        quote_volume=np.ones(n) * 1000.0,
        fut_delta=fut_delta_arr,
        spot_delta=spot_delta_arr,
        fut_cvd=fut_cvd_arr,
        spot_cvd=spot_cvd_arr,
        fut_breaks=np.zeros(n, dtype=bool),
        spot_breaks=np.zeros(n, dtype=bool),
        oi_total=oi_arr,
        oi_delta=np.zeros(n),
        oi_by_exchange={},
        funding_times=empty_i,
        funding_rates=empty_f,
        step_ms=step_ms,
        updated_at_ms=int(times[-1]) + step_ms if n else 0,
    )


# ==================== ЧИСТАЯ МАТЕМАТИКА ЛИНЕЙКИ ====================


def test_measure_stats_basic_forward_and_bar_bounds() -> None:
    data = _make_data(
        5,
        close=[100.0, 110.0, 120.0, 130.0, 150.0],
        oi_total=[1000.0, 1100.0, 1200.0, 1300.0, 1400.0],
        fut_delta=[1.0, 2.0, 3.0, 4.0, 5.0],
        spot_delta=[10.0, 20.0, 30.0, 40.0, 50.0],
    )
    stats = compute_measure_stats(data, None, 1, 3)
    assert stats.bars_count == 3
    assert stats.duration_ms == 3 * HOUR_MS
    assert stats.price_delta_abs == pytest.approx(20.0)  # close[3]-close[1]
    assert stats.price_delta_pct == pytest.approx(20.0 / 110.0 * 100.0)
    assert stats.oi_delta_abs == pytest.approx(200.0)
    assert stats.oi_delta_pct == pytest.approx(200.0 / 1100.0 * 100.0)
    assert stats.fut_cvd_delta_usd == pytest.approx(2.0 + 3.0 + 4.0)
    assert stats.spot_cvd_delta_usd == pytest.approx(20.0 + 30.0 + 40.0)


def test_measure_stats_window_mode_equals_cvd_b_minus_cvd_a_minus_1() -> None:
    data = _make_data(
        5,
        fut_delta=[1.0, 2.0, 3.0, 4.0, 5.0],
        spot_delta=[10.0, 20.0, 30.0, 40.0, 50.0],
    )
    stats = compute_measure_stats(data, None, 2, 4)
    assert stats.fut_cvd_delta_usd == pytest.approx(data.fut_cvd[4] - data.fut_cvd[1])
    assert stats.spot_cvd_delta_usd == pytest.approx(
        data.spot_cvd[4] - data.spot_cvd[1]
    )
    first = compute_measure_stats(data, None, 0, 4)
    assert first.fut_cvd_delta_usd == pytest.approx(data.fut_cvd[4])  # a == 0


def test_measure_stats_utc_day_reset_uses_delta_sum() -> None:
    # 22:00, 23:00 (день 1); 00:00, 01:00, 02:00 (день 2, CVD сброшен в 0).
    fut_delta = [10.0, 20.0, 30.0, 40.0, 50.0]
    fut_cvd_utc = [10.0, 30.0, 30.0, 70.0, 120.0]  # cumsum по дням
    spot_delta = [1.0, 2.0, 3.0, 4.0, 5.0]
    spot_cvd_utc = [1.0, 3.0, 3.0, 7.0, 12.0]
    data = _make_data(
        5,
        fut_delta=fut_delta,
        fut_cvd=fut_cvd_utc,
        spot_delta=spot_delta,
        spot_cvd=spot_cvd_utc,
    )
    stats = compute_measure_stats(data, None, 0, 4)
    # Сумма дельт (150) != cvd[4] - cvd[0] (110) через сброс в 00:00 UTC.
    assert stats.fut_cvd_delta_usd == pytest.approx(150.0)
    assert stats.fut_cvd_delta_usd != pytest.approx(fut_cvd_utc[4] - fut_cvd_utc[0])
    assert stats.spot_cvd_delta_usd == pytest.approx(15.0)
    assert stats.spot_cvd_delta_usd != pytest.approx(spot_cvd_utc[4] - spot_cvd_utc[0])
    # Поддиапазон, пересекающий полночь: 23:00..01:00.
    mid = compute_measure_stats(data, None, 1, 3)
    assert mid.fut_cvd_delta_usd == pytest.approx(20.0 + 30.0 + 40.0)
    assert mid.spot_cvd_delta_usd == pytest.approx(2.0 + 3.0 + 4.0)


def test_measure_stats_reverse_drag_directional_consistency() -> None:
    data = _make_data(
        5,
        close=[100.0, 110.0, 120.0, 130.0, 150.0],
        oi_total=[1000.0, 1100.0, 1200.0, 1300.0, 1400.0],
        fut_delta=[1.0, 2.0, 3.0, 4.0, 5.0],
        spot_delta=[10.0, 20.0, 30.0, 40.0, 50.0],
    )
    fwd = compute_measure_stats(data, None, 1, 3)
    rev = compute_measure_stats(data, None, 3, 1)
    assert rev.bars_count == fwd.bars_count == 3
    assert rev.duration_ms == fwd.duration_ms
    assert rev.price_delta_abs == pytest.approx(-fwd.price_delta_abs)
    assert rev.oi_delta_abs == pytest.approx(-fwd.oi_delta_abs)
    assert rev.fut_cvd_delta_usd == pytest.approx(-fwd.fut_cvd_delta_usd)
    assert rev.spot_cvd_delta_usd == pytest.approx(-fwd.spot_cvd_delta_usd)


def test_measure_stats_nan_oi_and_spot_nan() -> None:
    data = _make_data(
        4,
        oi_total=[1000.0, np.nan, 1200.0, 1300.0],
        spot_delta=[1.0, np.nan, 3.0, np.nan],
    )
    stats = compute_measure_stats(data, None, 1, 3)
    assert stats.oi_delta_abs is None
    assert stats.oi_delta_pct is None
    assert stats.spot_cvd_delta_usd == pytest.approx(3.0)  # только конечные [1..3]
    # Срез целиком из NaN -> None.
    single = compute_measure_stats(data, None, 1, 1)
    assert single.spot_cvd_delta_usd is None
    assert single.bars_count == 1
    assert single.duration_ms == HOUR_MS


def test_measure_stats_price_from_v_and_zero_base() -> None:
    data = _make_data(3, close=[100.0, 110.0, 120.0])
    stats = compute_measure_stats(data, None, 0, 2, v1=200.0, v2=210.0)
    assert stats.price_delta_abs == pytest.approx(10.0)
    assert stats.price_delta_pct == pytest.approx(5.0)
    zero = compute_measure_stats(data, None, 0, 2, v1=0.0, v2=10.0)
    assert zero.price_delta_abs == pytest.approx(10.0)
    assert zero.price_delta_pct is None
    # v переданы, но один NaN -> fallback на close-to-close.
    fallback = compute_measure_stats(data, None, 0, 2, v1=float("nan"), v2=210.0)
    assert fallback.price_delta_abs == pytest.approx(20.0)


def test_measure_stats_empty_data() -> None:
    data = _make_data(0)
    stats = compute_measure_stats(data, None, 0, 0)
    assert stats == MeasureStats(0, 0)


def test_format_duration_cases() -> None:
    assert format_duration(45 * 60_000) == "45м"
    assert format_duration(HOUR_MS) == "1ч 0м"
    assert format_duration(14 * HOUR_MS + 15 * 60_000) == "14ч 15м"
    assert format_duration(3 * 24 * HOUR_MS + 4 * HOUR_MS) == "3д 4ч"


# ==================== ГЕОМЕТРИЯ, ВРЕМЯ, ХИТ-ТЕСТ, МАГНИТ ====================


def test_time_mapping_roundtrip_and_future_padding() -> None:
    times = (np.arange(10, dtype=np.int64) + 100) * HOUR_MS
    start, slot, left = 0.0, 20.0, 10.0
    for index in range(10):
        x = ts_to_x(int(times[index]), times, HOUR_MS, start, slot, left)
        assert x == pytest.approx(left + (index + 0.5) * slot)
        assert x_to_ts_ms(x, times, HOUR_MS, start, slot, left) == int(times[index])
    # Future-паддинг: экстраполяция шагом бара.
    x_future = left + (12.5 + 0.5) * slot  # index_pos = 12.5
    expected = int(times[-1]) + round(3.5 * HOUR_MS)
    assert x_to_ts_ms(x_future, times, HOUR_MS, start, slot, left) == expected
    assert ts_to_x(expected, times, HOUR_MS, start, slot, left) == pytest.approx(
        x_future
    )
    # Согласованность с векторным аналогом scaling.times_to_x_float.
    from app.tools.cvd_oi_flow.scaling import times_to_x_float

    probe = np.array([times[0] - HOUR_MS, times[3], expected], dtype=np.float64)
    vector = times_to_x_float(probe, times, HOUR_MS, start, slot, left)
    for ts, xv in zip(probe, vector):
        assert ts_to_x(int(ts), times, HOUR_MS, start, slot, left) == pytest.approx(
            float(xv)
        )


def test_snap_ts_and_bar_index() -> None:
    times = (np.arange(10, dtype=np.int64) + 100) * HOUR_MS
    assert snap_ts_ms(times, HOUR_MS, int(times[2]) + 10 * 60_000) == int(times[2])
    assert snap_ts_ms(times, HOUR_MS, int(times[2]) + 40 * 60_000) == int(times[3])
    future = snap_ts_ms(times, HOUR_MS, int(times[-1]) + 2 * HOUR_MS + 123_000)
    assert future == int(times[-1]) + 2 * HOUR_MS
    assert ts_to_bar_index(times, HOUR_MS, int(times[-1]) + 50 * HOUR_MS) == 9
    assert ts_to_bar_index(times, HOUR_MS, 0) == 0


def test_point_segment_distance() -> None:
    assert point_segment_distance(5.0, 3.0, 0.0, 0.0, 10.0, 0.0) == pytest.approx(3.0)
    assert point_segment_distance(-3.0, 4.0, 0.0, 0.0, 10.0, 0.0) == pytest.approx(5.0)
    assert point_segment_distance(2.0, 2.0, 2.0, 2.0, 2.0, 2.0) == pytest.approx(0.0)


def _geom() -> PanelGeometry:
    return PanelGeometry(0.0, 0.0, 100.0, 100.0, 0.0, 10.0)


def test_hit_test_drawings_hlines_vlines_trendlines_and_handles() -> None:
    geom = _geom()
    geoms = {"price": geom}
    ts_x = float
    hline = HLine(id="h1", panel_key="price", value=5.0)  # y = 50
    vline = VLine(id="v1", t_ms=30)  # x = 30
    trend = TrendLine(id="t1", panel_key="price", t1_ms=10, v1=7.5, t2_ms=90, v2=2.5)
    kwargs = {
        "geoms": geoms,
        "hlines": [hline],
        "vlines": [vline],
        "trendlines": [trend],
        "ts_to_x": ts_x,
        "pile_top": 0.0,
        "pile_bottom": 100.0,
    }
    hit = hit_test_drawings(20.0, 50.0 + BODY_HIT_PX - 0.5, **kwargs)
    assert hit is not None and hit.drawing_id == "h1" and hit.kind == "body"
    assert hit_test_drawings(20.0, 50.0 + BODY_HIT_PX + 2.0, **kwargs) is None
    hit = hit_test_drawings(30.0 + BODY_HIT_PX - 0.5, 90.0, **kwargs)
    assert hit is not None and hit.drawing_id == "v1" and hit.kind == "body"
    hit = hit_test_drawings(50.0, 50.0 + BODY_HIT_PX - 0.5, **kwargs)
    assert hit is not None and hit.drawing_id == "t1" and hit.kind == "body"
    # Ручки: приоритет выше тел.
    hit = hit_test_drawings(10.0 + HANDLE_HIT_PX - 0.5, 25.0, **kwargs)
    assert hit is not None and hit.drawing_id == "t1"
    assert hit.kind == "handle" and hit.handle == 1
    hit = hit_test_drawings(90.0, 75.0 - HANDLE_HIT_PX + 0.5, **kwargs)
    assert hit is not None and hit.handle == 2
    empty = {**kwargs, "hlines": [], "vlines": [], "trendlines": []}
    assert hit_test_drawings(60.0, 50.0, **empty) is None


def test_ctrl_magnet_snap_to_ohlc() -> None:
    geom = PanelGeometry(0.0, 0.0, 100.0, 100.0, 0.0, 10.0)
    data = _make_data(1, close=[5.0])
    data.open = np.array([2.0])
    data.high = np.array([8.0])
    data.low = np.array([1.0])
    y = geom_value_to_y(geom, 8.0) + 3.0  # 3px ниже high=8.0 -> y=20.0
    snapped = snap_to_ohlc(data, 0, geom_y_to_value(geom, y), geom)
    assert snapped == pytest.approx(8.0)
    far_y = geom_value_to_y(geom, 6.5)
    raw = geom_y_to_value(geom, far_y)
    assert snap_to_ohlc(data, 0, raw, geom) == pytest.approx(raw)
    assert snap_to_ohlc(data, 5, raw, geom) == pytest.approx(raw)


def test_geom_value_y_roundtrip() -> None:
    geom = PanelGeometry(10.0, 20.0, 110.0, 120.0, -5.0, 15.0)
    for value in (-5.0, 0.0, 7.5, 15.0):
        y = geom_value_to_y(geom, value)
        assert geom_y_to_value(geom, y) == pytest.approx(value)


def test_scope_visibility_cross_timeframe_and_modes() -> None:
    kw_1h = {
        "timeframe": "1h",
        "oi_mode": "line",
        "oi_show_exchanges": False,
        "cvd_mode": "window",
    }
    kw_4h = {
        "timeframe": "4h",
        "oi_mode": "line",
        "oi_show_exchanges": False,
        "cvd_mode": "window",
    }
    price_line = HLine(
        id="p", panel_key="price", value=1.0, scope=scope_for_panel("price", **kw_1h)
    )
    oi_line = HLine(
        id="o", panel_key="oi", value=1.0, scope=scope_for_panel("oi", **kw_1h)
    )
    cvd_line = HLine(
        id="c",
        panel_key="spot_cvd",
        value=1.0,
        scope=scope_for_panel("spot_cvd", **kw_1h),
    )
    funding_line = HLine(
        id="f",
        panel_key="funding",
        value=1.0,
        scope=scope_for_panel("funding", **kw_1h),
    )
    vline = VLine(id="v", t_ms=0)
    # Цена и VLine переживают смену ТФ; индикаторные — нет.
    assert is_drawing_visible(price_line, **kw_4h)
    assert is_drawing_visible(vline, **kw_4h)
    assert not is_drawing_visible(oi_line, **kw_4h)
    assert not is_drawing_visible(cvd_line, **kw_4h)
    assert not is_drawing_visible(funding_line, **kw_4h)
    # Смена режима скрывает соответствующий рисунок на том же ТФ.
    assert not is_drawing_visible(oi_line, **dict(kw_1h, oi_mode="delta"))
    assert not is_drawing_visible(oi_line, **dict(kw_1h, oi_show_exchanges=True))
    assert not is_drawing_visible(cvd_line, **dict(kw_1h, cvd_mode="utc"))
    assert is_drawing_visible(oi_line, **kw_1h)
    assert is_drawing_visible(cvd_line, **kw_1h)


def test_drag_helpers_origin_semantics() -> None:
    times = (np.arange(10, dtype=np.int64) + 100) * HOUR_MS
    snapped = dragged_vline_ts(int(times[3]), -1.4 * HOUR_MS, times, HOUR_MS)
    assert snapped == int(times[2])
    origin = (int(times[2]), 10.0, int(times[5]), 14.0)
    t1, v1, t2, v2 = dragged_trend_body(origin, HOUR_MS, 2.5)
    assert t2 - t1 == origin[2] - origin[0]
    assert v1 == pytest.approx(12.5) and v2 == pytest.approx(16.5)
    assert t1 == origin[0] + HOUR_MS


def test_hud_rect_clamps_and_rows_labels() -> None:
    geom = PanelGeometry(10.0, 10.0, 900.0, 300.0, 100.0, 200.0)
    x, y, w, _h = compute_hud_rect(geom)
    assert y == pytest.approx(geom.top + HUD_TOP_MARGIN)
    assert x + w == pytest.approx(geom.right - 6.0)
    assert geom.left + 6.0 <= x
    # Полоса линейки справа -> карточка уходит влево, оставаясь в панели.
    x2, y2, w2, _h2 = compute_hud_rect(geom, band_x=(600.0, 850.0))
    assert x2 == pytest.approx(geom.left + 6.0)
    assert x2 + w2 <= geom.right - 6.0 + 1e-6
    assert y2 >= geom.top + HUD_TOP_MARGIN
    narrow = PanelGeometry(0.0, 0.0, 150.0, 200.0, 0.0, 1.0)
    _, _, w3, _ = compute_hud_rect(narrow)
    assert w3 <= 150.0 - 12.0

    stats = MeasureStats(
        bars_count=3,
        duration_ms=3 * HOUR_MS,
        price_delta_abs=1.5,
        price_delta_pct=0.5,
        oi_delta_abs=-2.0,
        oi_delta_pct=-1.0,
        spot_cvd_delta_usd=100.0,
        fut_cvd_delta_usd=None,
    )
    rows = measure_hud_rows(stats)
    assert [row[0] for row in rows] == ["Цена Δ", "OI Δ", "Spot CVD", "Fut CVD"]
    assert rows[0][1].startswith("+")
    assert rows[1][2] == "neg"
    assert rows[3][1] == "—"
    summary = measure_hud_summary(stats)
    assert "3 бар" in summary and "3ч 0м" in summary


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


def _bundle(n: int = 300):
    from tests.test_cvd_oi_flow_render import _make_bundle

    return _make_bundle(n)


def _make_chart(bundle, width: int = 1000, height: int = 800):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()
    return chart


def _new_chart(width: int = 1000, height: int = 800):
    return _make_chart(_bundle(300), width, height)


def _mouse(chart, kind, pos, *, button=None, buttons=None, modifiers=None):
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    if button is None:
        button = (
            Qt.MouseButton.NoButton
            if kind == "move"
            else Qt.MouseButton.LeftButton
        )
    if buttons is None:
        buttons = (
            Qt.MouseButton.LeftButton if kind == "move" else Qt.MouseButton.NoButton
        )
        if kind in ("press", "dblclick"):
            buttons = Qt.MouseButton.LeftButton
    if modifiers is None:
        modifiers = Qt.KeyboardModifier.NoModifier
    types = {
        "press": QMouseEvent.Type.MouseButtonPress,
        "move": QMouseEvent.Type.MouseMove,
        "release": QMouseEvent.Type.MouseButtonRelease,
        "dblclick": QMouseEvent.Type.MouseButtonDblClick,
    }
    event = QMouseEvent(
        types[kind], QPointF(pos), QPointF(pos), button, buttons, modifiers
    )
    if kind == "press":
        chart.mousePressEvent(event)
    elif kind == "move":
        chart.mouseMoveEvent(event)
    elif kind == "release":
        chart.mouseReleaseEvent(event)
    else:
        chart.mouseDoubleClickEvent(event)
    return event


def _click(chart, pos, *, modifiers=None) -> None:
    _mouse(chart, "press", pos, modifiers=modifiers)
    _mouse(chart, "release", pos, modifiers=modifiers)


def _key(chart, key, modifiers=None, *, press: bool = True) -> None:
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent

    if modifiers is None:
        from PySide6.QtCore import Qt

        modifiers = Qt.KeyboardModifier.NoModifier
    event = QKeyEvent(
        QEvent.Type.KeyPress if press else QEvent.Type.KeyRelease,
        key,
        modifiers,
    )
    if press:
        chart.keyPressEvent(event)
    else:
        chart.keyReleaseEvent(event)


def _panel_rect(chart, key: str):
    for panel_key, rect in chart._panel_rects():
        if panel_key == key:
            return rect
    raise AssertionError(f"panel {key} not visible")


def _point(chart, key: str, fx: float = 0.5, fy: float = 0.5):
    from PySide6.QtCore import QPointF

    rect = _panel_rect(chart, key)
    return QPointF(rect.left() + rect.width() * fx, rect.top() + rect.height() * fy)


def test_creation_hline_vline_trend_and_auto_return(qapp) -> None:
    chart = _new_chart()
    modes: list[str] = []
    chart.tool_mode_changed.connect(modes.append)

    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    assert chart.tool_mode == "cursor"
    assert chart.drawing_count == 1
    assert modes[-1] == "cursor"

    chart.set_tool_mode("vline")
    _click(chart, _point(chart, "oi", 0.4, 0.5))
    assert chart.tool_mode == "cursor"
    assert chart.drawing_count == 2
    vline = chart._drawings.vlines[0]
    data = chart._data
    assert (int(vline.t_ms) - int(data.times_ms[0])) % int(data.step_ms) == 0

    chart.set_tool_mode("trend")
    p1 = _point(chart, "price", 0.3, 0.4)
    p2 = _point(chart, "price", 0.7, 0.6)
    _mouse(chart, "press", p1)
    _mouse(chart, "move", p2)
    assert chart._pending is not None
    chart.grab()  # rubber-band превью не должен падать
    _click(chart, p2)
    assert chart.tool_mode == "cursor"
    assert chart._pending is None
    assert chart.drawing_count == 3
    line = chart._drawings.trendlines[0]
    assert line.t1_ms < line.t2_ms
    chart.grab()


def test_shift_drag_measure_and_click_click_measure(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _new_chart()
    anchor = chart.viewport.anchor_from_end
    p1 = _point(chart, "price", 0.3, 0.5)
    p2 = _point(chart, "price", 0.6, 0.4)
    shift = Qt.KeyboardModifier.ShiftModifier
    _mouse(chart, "press", p1, modifiers=shift)
    assert chart.has_measure and chart._measure_live
    _mouse(chart, "move", p2, buttons=Qt.MouseButton.LeftButton, modifiers=shift)
    chart.grab()
    _mouse(chart, "release", p2, modifiers=shift)
    assert chart.has_measure
    assert not chart._measure_live
    assert chart.tool_mode == "cursor"
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    measure = chart._measure
    assert measure.t1_ms != measure.t2_ms
    assert measure.v1 is not None and measure.v2 is not None

    # Клик-клик в режиме "measure".
    chart.set_tool_mode("measure")
    _click(chart, _point(chart, "price", 0.25, 0.5))
    assert chart._measure_live
    _mouse(chart, "move", _point(chart, "price", 0.5, 0.5))
    _click(chart, _point(chart, "price", 0.55, 0.45))
    assert not chart._measure_live
    assert chart.has_measure
    chart.grab()


def test_frozen_measure_clears_on_plain_click(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _new_chart()
    shift = Qt.KeyboardModifier.ShiftModifier
    p1 = _point(chart, "price", 0.3, 0.5)
    p2 = _point(chart, "price", 0.5, 0.5)
    _mouse(chart, "press", p1, modifiers=shift)
    _mouse(chart, "move", p2, modifiers=shift)
    _mouse(chart, "release", p2, modifiers=shift)
    assert chart.has_measure
    emitted: list[int] = []
    chart.drawings_changed.connect(lambda: emitted.append(1))
    _click(chart, _point(chart, "price", 0.8, 0.5))
    assert not chart.has_measure
    assert emitted
    chart.grab()


def test_drag_hline_and_trend_handle_from_origin(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _new_chart()
    chart.set_tool_mode("hline")
    click_pos = _point(chart, "price", 0.5, 0.5)
    _click(chart, click_pos)
    hline = chart._drawings.hlines[0]
    origin_value = hline.value
    geom = chart._panel_geoms()["price"]
    line_y = geom_value_to_y(geom, origin_value)
    start = QPointF(click_pos.x(), line_y)
    # Hover в cursor-режиме.
    _mouse(chart, "move", start)
    assert chart._hover_hit is not None
    assert chart._hover_hit.drawing_id == hline.id
    anchor = chart.viewport.anchor_from_end
    builds = chart._base_build_count
    _mouse(chart, "press", start)
    assert chart._drawings.selected_id == hline.id
    for step in (10.0, 20.0, 30.0):
        _mouse(chart, "move", QPointF(start.x(), start.y() + step))
    _mouse(chart, "release", QPointF(start.x(), start.y() + 30.0))
    expected = origin_value + (
        geom_y_to_value(geom, start.y() + 30.0) - geom_y_to_value(geom, start.y())
    )
    # Координата считается от origin: промежуточные move не дают дрейфа.
    assert hline.value == pytest.approx(expected)
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    chart.grab()
    assert chart._base_build_count == builds

    # Тренд: перетаскивание ручки 2 меняет только второй конец.
    from app.tools.cvd_oi_flow.drawings import ts_to_x

    chart.set_tool_mode("trend")
    _click(chart, _point(chart, "price", 0.25, 0.35))
    _click(chart, _point(chart, "price", 0.75, 0.6))
    line = chart._drawings.trendlines[0]
    t1_origin, v1_origin = line.t1_ms, line.v1
    t2_origin, v2_origin = line.t2_ms, line.v2
    panels = chart._panel_rects()
    start_x, slot, left = chart._time_map(panels)
    geom = chart._panel_geoms()["price"]
    times = chart._data.times_ms
    step = int(chart._data.step_ms)
    hx = ts_to_x(t2_origin, times, step, start_x, slot, left)
    hy = geom_value_to_y(geom, v2_origin)
    handle_pos = QPointF(hx, hy)
    anchor = chart.viewport.anchor_from_end
    builds = chart._base_build_count
    _mouse(chart, "move", handle_pos)
    assert chart._hover_hit is not None
    assert chart._hover_hit.kind == "handle"
    _mouse(chart, "press", handle_pos)
    assert chart._drawing_drag is not None
    assert chart._drawing_drag.handle == 2
    target = QPointF(hx - 25.0, hy - 20.0)
    _mouse(chart, "move", target)
    _mouse(chart, "release", target)
    assert line.t1_ms == t1_origin
    assert line.v1 == pytest.approx(v1_origin)
    expected_point = chart._pointer_to_data(target, "price")
    assert expected_point is not None
    assert line.t2_ms == expected_point[0]
    assert line.v2 == pytest.approx(expected_point[1])
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    chart.grab()
    assert chart._base_build_count == builds


def test_drag_vline_body_snaps_to_bar_grid(qapp) -> None:
    from PySide6.QtCore import QPointF

    from app.tools.cvd_oi_flow.drawings import ts_to_x

    chart = _new_chart()
    chart.set_tool_mode("vline")
    _click(chart, _point(chart, "oi", 0.5, 0.5))
    vline = chart._drawings.vlines[0]
    origin_t = vline.t_ms
    panels = chart._panel_rects()
    start_x, slot, left = chart._time_map(panels)
    times = chart._data.times_ms
    step = int(chart._data.step_ms)
    vx = ts_to_x(origin_t, times, step, start_x, slot, left)
    geom = chart._panel_geoms()["oi"]
    vpos = QPointF(vx, geom.center_y)
    _mouse(chart, "move", vpos)
    assert chart._hover_hit is not None
    assert chart._hover_hit.drawing_id == vline.id
    anchor = chart.viewport.anchor_from_end
    builds = chart._base_build_count
    _mouse(chart, "press", vpos)
    for dx in (-10.0, -25.0, -40.0):
        _mouse(chart, "move", QPointF(vpos.x() + dx, vpos.y()))
    _mouse(chart, "release", QPointF(vpos.x() - 40.0, vpos.y()))
    assert (int(vline.t_ms) - int(times[0])) % step == 0
    assert vline.t_ms < origin_t
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    chart.grab()
    assert chart._base_build_count == builds


def test_zero_base_rebuilds_for_all_drawing_workflows(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _new_chart()
    builds = chart._base_build_count
    shift = Qt.KeyboardModifier.ShiftModifier
    # Создание HLine / TrendLine / VLine.
    chart.set_tool_mode("hline")
    click_pos = _point(chart, "price", 0.4, 0.4)
    _click(chart, click_pos)
    chart.grab()
    chart.set_tool_mode("trend")
    _click(chart, _point(chart, "price", 0.3, 0.3))
    _mouse(chart, "move", _point(chart, "price", 0.5, 0.5))
    chart.grab()
    _click(chart, _point(chart, "price", 0.6, 0.55))
    chart.grab()
    chart.set_tool_mode("vline")
    _click(chart, _point(chart, "oi", 0.5, 0.5))
    chart.grab()
    # Hover + выбор + драг HLine.
    hline = chart._drawings.hlines[0]
    geom = chart._panel_geoms()["price"]
    line_pos = _point(chart, "price", 0.6, 0.5)
    from PySide6.QtCore import QPointF

    line_pos = QPointF(line_pos.x(), geom_value_to_y(geom, hline.value))
    _mouse(chart, "move", line_pos)
    chart.grab()
    _mouse(chart, "press", line_pos)
    _mouse(chart, "move", QPointF(line_pos.x(), line_pos.y() + 15.0))
    _mouse(chart, "release", QPointF(line_pos.x(), line_pos.y() + 15.0))
    chart.grab()
    # Драг линейки (Shift+drag).
    _mouse(chart, "press", _point(chart, "price", 0.2, 0.5), modifiers=shift)
    _mouse(chart, "move", _point(chart, "price", 0.5, 0.4), modifiers=shift)
    chart.grab()
    _mouse(chart, "move", _point(chart, "price", 0.7, 0.45), modifiers=shift)
    chart.grab()
    _mouse(chart, "release", _point(chart, "price", 0.7, 0.45), modifiers=shift)
    chart.grab()
    assert chart._base_build_count == builds


def test_keyboard_tool_keys_escape_and_delete(qapp) -> None:
    from PySide6.QtCore import QPointF, Qt

    chart = _new_chart()
    _key(chart, Qt.Key.Key_H)
    assert chart.tool_mode == "hline"
    _key(chart, Qt.Key.Key_Escape)
    assert chart.tool_mode == "cursor"
    _key(chart, Qt.Key.Key_T)
    assert chart.tool_mode == "trend"
    _key(chart, Qt.Key.Key_V)
    assert chart.tool_mode == "vline"
    _key(chart, Qt.Key.Key_M)
    assert chart.tool_mode == "measure"
    _key(chart, Qt.Key.Key_Escape)
    assert chart.tool_mode == "cursor"

    # Esc отменяет незавершённый тренд, затем возвращает курсор.
    chart.set_tool_mode("trend")
    _click(chart, _point(chart, "price", 0.4, 0.4))
    assert chart._pending is not None
    _key(chart, Qt.Key.Key_Escape)
    assert chart._pending is None
    assert chart.tool_mode == "trend"
    _key(chart, Qt.Key.Key_Escape)
    assert chart.tool_mode == "cursor"

    # Выбор кликом + Delete.
    chart.set_tool_mode("hline")
    click_pos = _point(chart, "price", 0.5, 0.5)
    _click(chart, click_pos)
    hline = chart._drawings.hlines[0]
    geom = chart._panel_geoms()["price"]
    line_pos = QPointF(click_pos.x(), geom_value_to_y(geom, hline.value))
    _mouse(chart, "press", line_pos)
    _mouse(chart, "release", line_pos)
    assert chart._drawings.selected_id == hline.id
    _key(chart, Qt.Key.Key_Delete)
    assert chart.drawing_count == 0
    chart.grab()


def test_double_click_on_drawing_does_not_reset_view(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _new_chart()
    chart.set_tool_mode("hline")
    click_pos = _point(chart, "price", 0.5, 0.5)
    _click(chart, click_pos)
    hline = chart._drawings.hlines[0]
    geom = chart._panel_geoms()["price"]
    line_pos = QPointF(click_pos.x(), geom_value_to_y(geom, hline.value))
    n = chart._data.n
    chart.viewport.zoom(0.85, 0.5, n)
    chart.viewport.anchor_from_end += 3.0
    chart.viewport.clamp(n)
    chart.grab()
    visible = chart.viewport.visible_count
    anchor = chart.viewport.anchor_from_end
    builds = chart._base_build_count
    _mouse(chart, "dblclick", line_pos)
    assert chart.viewport.visible_count == pytest.approx(visible)
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)
    assert chart._base_build_count == builds
    # Двойной клик при активном инструменте тоже не сбрасывает вид.
    chart.set_tool_mode("hline")
    _mouse(chart, "dblclick", _point(chart, "price", 0.2, 0.2))
    assert chart.viewport.visible_count == pytest.approx(visible)
    assert chart.viewport.anchor_from_end == pytest.approx(anchor)


def test_alt_tooltip_suppressed_in_tool_mode(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _new_chart()
    pos = _point(chart, "price", 0.5, 0.5)
    chart.set_tool_mode("hline")
    _mouse(chart, "move", pos, modifiers=Qt.KeyboardModifier.AltModifier)
    assert chart._alt_down is False
    assert chart._tooltip.isHidden()
    chart.set_tool_mode("cursor")
    _mouse(chart, "move", pos, modifiers=Qt.KeyboardModifier.AltModifier)
    assert chart._alt_down is True
    assert not chart._tooltip.isHidden()
    _mouse(chart, "move", pos)
    assert chart._alt_down is False
    assert chart._tooltip.isHidden()


def test_clear_drawings_and_has_measure(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _new_chart()
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.4, 0.5))
    chart.set_tool_mode("trend")
    _click(chart, _point(chart, "price", 0.3, 0.4))
    _click(chart, _point(chart, "price", 0.6, 0.6))
    assert chart.drawing_count == 2
    shift = Qt.KeyboardModifier.ShiftModifier
    _mouse(chart, "press", _point(chart, "price", 0.3, 0.5), modifiers=shift)
    _mouse(chart, "move", _point(chart, "price", 0.5, 0.5), modifiers=shift)
    _mouse(chart, "release", _point(chart, "price", 0.5, 0.5), modifiers=shift)
    assert chart.has_measure
    emitted: list[int] = []
    chart.drawings_changed.connect(lambda: emitted.append(1))
    chart.clear_drawings()
    assert chart.drawing_count == 0
    assert not chart.has_measure
    assert emitted
    chart.grab()


def test_toolbar_sync_and_clear_button(qapp) -> None:
    from PySide6.QtCore import Qt

    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=None)
    page.resize(1100, 760)
    page.layout().activate()
    page.chart.resize(1100, 650)
    page.apply_bundle(_bundle(300))
    chart = page.chart
    chart.grab()
    assert bool(page._tool_buttons["cursor"].property("active")) is True
    assert not page._clear_drawings_btn.isEnabled()
    # Клик по чипу «Уровень» -> режим hline.
    page._tool_buttons["hline"].click()
    assert chart.tool_mode == "hline"
    assert bool(page._tool_buttons["hline"].property("active")) is True
    assert bool(page._tool_buttons["cursor"].property("active")) is False
    # Клик по уже активному чипу возвращает «Курсор».
    page._tool_buttons["hline"].click()
    assert chart.tool_mode == "cursor"
    assert bool(page._tool_buttons["cursor"].property("active")) is True
    # Esc синхронизирует кнопки.
    chart.set_tool_mode("vline")
    assert bool(page._tool_buttons["vline"].property("active")) is True
    _key(chart, Qt.Key.Key_Escape)
    assert chart.tool_mode == "cursor"
    assert bool(page._tool_buttons["cursor"].property("active")) is True
    assert bool(page._tool_buttons["vline"].property("active")) is False
    # Создание рисунка -> счётчик и активная кнопка «Очистить».
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    assert page._clear_drawings_btn.isEnabled()
    assert "1" in page._clear_drawings_btn.text()
    page._clear_drawings_btn.click()
    assert chart.drawing_count == 0
    assert not page._clear_drawings_btn.isEnabled()
    # Линейка тоже включает кнопку и очищается ею.
    shift = Qt.KeyboardModifier.ShiftModifier
    _mouse(chart, "press", _point(chart, "price", 0.3, 0.5), modifiers=shift)
    _mouse(chart, "move", _point(chart, "price", 0.5, 0.5), modifiers=shift)
    _mouse(chart, "release", _point(chart, "price", 0.5, 0.5), modifiers=shift)
    assert page._clear_drawings_btn.isEnabled()
    page._clear_drawings_btn.click()
    assert not chart.has_measure
    assert not page._clear_drawings_btn.isEnabled()
    page.deleteLater()


def test_offscreen_grab_sizes_with_drawings_and_measure(qapp) -> None:
    from PySide6.QtCore import Qt

    for width, height in ((1400, 800), (1000, 700)):
        chart = _new_chart(width, height)
        chart.set_tool_mode("hline")
        _click(chart, _point(chart, "price", 0.5, 0.5))
        chart.set_tool_mode("trend")
        _click(chart, _point(chart, "price", 0.25, 0.35))
        _click(chart, _point(chart, "price", 0.75, 0.6))
        chart.set_tool_mode("vline")
        _click(chart, _point(chart, "oi", 0.5, 0.5))
        shift = Qt.KeyboardModifier.ShiftModifier
        _mouse(chart, "press", _point(chart, "price", 0.2, 0.5), modifiers=shift)
        _mouse(chart, "move", _point(chart, "price", 0.7, 0.45), modifiers=shift)
        _mouse(chart, "release", _point(chart, "price", 0.7, 0.45), modifiers=shift)
        pix = chart.grab()
        assert not pix.isNull()
        geom_price = chart._panel_geoms()["price"]
        x, y, w, h = compute_hud_rect(geom_price)
        assert y >= geom_price.top + HUD_TOP_MARGIN - 1e-6
        assert x >= geom_price.left - 1e-6
        assert x + w <= geom_price.right + 1e-6
        assert y + h <= geom_price.bottom + 1e-6
        chart.deleteLater()
