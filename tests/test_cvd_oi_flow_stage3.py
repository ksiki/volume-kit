"""Тесты Stage 3 CVD & OI Flow: навигация, заголовки, crosshair, шкалы, веса."""

from __future__ import annotations

import os

import pytest

from app.services.cvd_oi_flow.models import DashboardParams
from app.tools.cvd_oi_flow.headers import (
    build_panel_header,
    layout_header_tokens,
    oi_pct_bases,
)
from app.tools.cvd_oi_flow.hit_test import (
    KIND_JUMP,
    KIND_OUTSIDE,
    KIND_PLOT,
    KIND_SPLITTER,
    KIND_X_AXIS,
    KIND_Y_AXIS,
    compute_jump_rect,
    cursor_name_for,
    hit_test,
)
from app.tools.cvd_oi_flow.labels import (
    MIN_PANEL_HEIGHT,
    PANEL_ORDER,
    PANEL_TITLES,
    fmt_pct,
)
from app.tools.cvd_oi_flow.renderers import (
    MARGIN_RIGHT,
    compute_panel_rects,
    format_panel_value,
)
from app.tools.cvd_oi_flow.scaling import (
    PanelScale,
    resize_range,
    value_to_y,
    y_to_value,
)
from app.tools.cvd_oi_flow.viewport import TimeViewport
from tests.test_cvd_oi_flow_render import (
    _legacy_bundle,
    _make_bundle,
    _Rect,
)

# ==================== VIEWPORT ====================


def test_viewport_right_padding_and_future_limits() -> None:
    vp = TimeViewport()
    vp.reset(500)
    assert vp.visible_count == 110.0
    assert vp.anchor_from_end == pytest.approx(-vp.default_right_padding(500))
    assert vp.anchor_from_end == pytest.approx(-8.0)
    _, end = vp.view_start_end(500)
    assert end == pytest.approx(499.0 + 8.0)

    # Панорамирование в будущее ограничено 45% visible_count.
    vp.pan_bars(-10_000.0, 500)
    assert vp.anchor_from_end == pytest.approx(-vp.max_future())
    assert vp.anchor_from_end == pytest.approx(-0.45 * 110.0)
    # Левый край (самые старые бары) ограничен.
    vp.pan_bars(10_000.0, 500)
    assert vp.anchor_from_end == pytest.approx(500.0 - vp.visible_count)

    # pan_bars / jump_to_latest / set_visible_right_anchored
    vp.jump_to_latest(500)
    assert vp.anchor_from_end == pytest.approx(-8.0)
    vp.pan_bars(10.0, 500)
    assert vp.anchor_from_end == pytest.approx(2.0)
    vp.pan_bars(-1000.0, 500)
    assert vp.anchor_from_end == pytest.approx(-vp.max_future())
    vp.jump_to_latest(500)

    vp.reset(500)
    anchor = vp.anchor_from_end
    _, end_before = vp.view_start_end(500)
    vp.set_visible_right_anchored(60.0, 500)
    assert vp.visible_count == 60.0
    assert vp.anchor_from_end == pytest.approx(anchor)
    _, end_after = vp.view_start_end(500)
    assert end_after == pytest.approx(end_before)


def test_viewport_zoom_cursor_invariance_with_future_padding() -> None:
    vp = TimeViewport()
    vp.reset(500)
    assert vp.anchor_from_end < 0.0
    start, _ = vp.view_start_end(500)
    fraction = 0.25
    anchor_index = start + fraction * vp.visible_count
    vp.zoom(0.6, fraction, 500)
    start2, _ = vp.view_start_end(500)
    assert start2 + fraction * vp.visible_count == pytest.approx(anchor_index)

    start3, _ = vp.view_start_end(500)
    anchor_index3 = start3 + 0.5 * vp.visible_count
    vp.zoom(1.5, 0.5, 500)
    start4, _ = vp.view_start_end(500)
    assert start4 + 0.5 * vp.visible_count == pytest.approx(anchor_index3)


def test_viewport_tiny_bar_counts() -> None:
    for n in (1, 3, 5):
        vp = TimeViewport()
        vp.reset(n)
        assert vp.visible_count == float(min(20, n))
        assert vp.anchor_from_end == 0.0
        start, end = vp.view_start_end(n)
        assert start <= 0.0
        assert end >= float(n - 1)
        vp.jump_to_latest(n)
        assert vp.anchor_from_end == 0.0


# ==================== SCALING ====================


def test_resize_range_anchor_invariance() -> None:
    rect = _Rect(10.0, 200.0)
    low, high = 100.0, 200.0
    for ratio in (0.5, 0.25):
        anchor_val = low + (1.0 - ratio) * (high - low)
        y_before = value_to_y(anchor_val, rect, low, high)
        for dy in (-70.0, 35.0, 120.0):
            new_low, new_high = resize_range(low, high, dy, rect.height(), ratio)
            assert value_to_y(anchor_val, rect, new_low, new_high) == pytest.approx(
                y_before
            )
            if dy > 0:
                assert (new_high - new_low) > (high - low)
            else:
                assert (new_high - new_low) < (high - low)


def test_resize_range_span_limits_and_y_to_value() -> None:
    rect = _Rect(0.0, 200.0)
    low, high = 10.0, 20.0
    span = high - low
    tiny_lo, tiny_hi = resize_range(low, high, -100_000.0, 200.0)
    assert (tiny_hi - tiny_lo) == pytest.approx(span * 1e-4)
    huge_lo, huge_hi = resize_range(low, high, 100_000.0, 200.0)
    assert (huge_hi - huge_lo) == pytest.approx(span * 20.0)

    for value in (10.0, 12.5, 17.25, 20.0):
        y = value_to_y(value, rect, low, high)
        assert y_to_value(y, rect, low, high) == pytest.approx(value)


def test_panel_scale_manual_helpers() -> None:
    scale = PanelScale()
    assert scale.auto is True
    scale.set_manual((1.0, 3.0))
    assert scale.auto is False
    assert scale.resolve((0.0, 10.0)) == (1.0, 3.0)
    scale.set_manual((5.0, 1.0))  # invalid — no-op
    assert scale.resolve((0.0, 10.0)) == (1.0, 3.0)
    scale.reset_auto()
    assert scale.auto is True
    assert scale.resolve((0.0, 10.0)) == (0.0, 10.0)


def test_format_panel_value_variants() -> None:
    assert format_panel_value("price", 105.0, low=100.0, high=110.0) == "105"
    assert format_panel_value("oi", 12_345.0, low=0.0, high=20_000.0) == "12.3K"
    assert (
        format_panel_value(
            "oi", 12_345.0, low=0.0, high=20_000.0, oi_mode="delta"
        )
        == "+12.3K"
    )
    assert (
        format_panel_value(
            "oi", 2.5, low=0.0, high=5.0, oi_mode="line", oi_show_exchanges=True
        )
        == "+2.50%"
    )
    assert (
        format_panel_value("spot_cvd", 1_234_567.0, low=0.0, high=2e6)
        == "+$1.2M"
    )
    assert format_panel_value("funding", 0.01, low=-0.01, high=0.02) == "+0.0100%"


# ==================== HIT_TEST ====================


def _layout() -> list[tuple[str, object]]:
    return compute_panel_rects(1000.0, 800.0, list(PANEL_ORDER))


def test_hit_test_zones_and_cursors() -> None:
    panels = _layout()
    price_rect = panels[0][1]
    last_rect = panels[-1][1]
    left = float(price_rect.left())
    right = float(price_rect.right())

    # Тело панели
    hit = hit_test(
        float(price_rect.center().x()),
        float(price_rect.center().y()),
        panels,
        1000.0,
        800.0,
    )
    assert hit.kind == KIND_PLOT and hit.panel_key == "price"

    # Y-ось панели (справа от rect)
    hit = hit_test(
        right + 10.0, float(price_rect.center().y()), panels, 1000.0, 800.0
    )
    assert hit.kind == KIND_Y_AXIS and hit.panel_key == "price"

    # X-ось (нижняя полоса под последней панелью)
    hit = hit_test(
        float(last_rect.center().x()),
        float(last_rect.bottom()) + 10.0,
        panels,
        1000.0,
        800.0,
    )
    assert hit.kind == KIND_X_AXIS

    # Сплиттер: зазор ±4px, приоритет над plot
    gap_top = float(panels[0][1].bottom())
    gap_bottom = float(panels[1][1].top())
    gap_mid = (gap_top + gap_bottom) / 2.0
    hit = hit_test((left + right) / 2.0, gap_mid, panels, 1000.0, 800.0)
    assert hit.kind == KIND_SPLITTER and hit.splitter_index == 0
    hit = hit_test((left + right) / 2.0, gap_top - 3.5, panels, 1000.0, 800.0)
    assert hit.kind == KIND_SPLITTER and hit.splitter_index == 0
    hit = hit_test((left + right) / 2.0, gap_top - 10.0, panels, 1000.0, 800.0)
    assert hit.kind == KIND_PLOT and hit.panel_key == "price"

    # Jump-кнопка имеет приоритет над plot
    jx, jy, jw, jh = compute_jump_rect(price_rect)
    assert jx + jw <= right
    assert jy >= float(price_rect.top())

    class _Jump:
        def left(self):
            return jx

        def right(self):
            return jx + jw

        def top(self):
            return jy

        def bottom(self):
            return jy + jh

    hit = hit_test(jx + jw / 2.0, jy + jh / 2.0, panels, 1000.0, 800.0, _Jump())
    assert hit.kind == KIND_JUMP

    # Вне всех зон
    hit = hit_test(2.0, 2.0, panels, 1000.0, 800.0)
    assert hit.kind == KIND_OUTSIDE
    assert hit_test(0.0, 0.0, [], 1000.0, 800.0).kind == KIND_OUTSIDE

    # Курсоры
    assert cursor_name_for(KIND_PLOT) == "cross"
    assert cursor_name_for(KIND_Y_AXIS) == "size_ver"
    assert cursor_name_for(KIND_SPLITTER) == "size_ver"
    assert cursor_name_for(KIND_X_AXIS) == "size_hor"
    assert cursor_name_for(KIND_JUMP) == "pointing_hand"
    assert cursor_name_for(KIND_OUTSIDE) == "arrow"


# ==================== PANEL RECTS / WEIGHTS ====================


def test_compute_panel_rects_weights_and_min_height() -> None:
    keys = list(PANEL_ORDER)
    rects = compute_panel_rects(1000.0, 800.0, keys)
    assert [key for key, _ in rects] == keys
    for _key, rect in rects:
        assert rect.height() >= MIN_PANEL_HEIGHT
        assert rect.left() == pytest.approx(float(rects[0][1].left()))
    total = sum(rect.height() for _, rect in rects) + 6.0 * (len(keys) - 1)
    assert total == pytest.approx(800.0 - 10.0 - 26.0)

    # Пропорции по весам
    custom = {
        "price": 0.40,
        "oi": 0.15,
        "spot_cvd": 0.15,
        "fut_cvd": 0.15,
        "funding": 0.15,
    }
    rects2 = compute_panel_rects(1000.0, 800.0, keys, weights=custom)
    h = {key: rect.height() for key, rect in rects2}
    assert h["price"] / h["oi"] == pytest.approx(0.40 / 0.15, rel=1e-3)

    # Экстремальный вес: остальные панели не проваливаются ниже 56px
    extreme = {
        "price": 0.95,
        "oi": 0.0125,
        "spot_cvd": 0.0125,
        "fut_cvd": 0.0125,
        "funding": 0.0125,
    }
    rects3 = compute_panel_rects(1000.0, 800.0, keys, weights=extreme)
    h3 = {key: rect.height() for key, rect in rects3}
    for key in ("oi", "spot_cvd", "fut_cvd", "funding"):
        assert h3[key] >= MIN_PANEL_HEIGHT - 1e-6
    assert h3["price"] > h3["oi"]

    # Маленькая высота окна: равномерный раздел без падения
    rects4 = compute_panel_rects(800.0, 300.0, keys)
    assert len(rects4) == len(keys)
    for _key, rect in rects4:
        assert rect.height() > 10.0


# ==================== INLINE HEADERS ====================


def test_price_and_cvd_and_funding_headers() -> None:
    from app.tools.cvd_oi_flow.chart_data import ChartData

    bundle = _make_bundle(60)
    data = ChartData.from_bundle(bundle)
    last = data.n - 1

    price = build_panel_header(data, bundle, "price", last)
    assert price.title == PANEL_TITLES["price"]
    texts = [token.text for token in price.tokens]
    assert texts[0].startswith("O ") and texts[1].startswith("H ")
    assert texts[2].startswith("L ") and texts[3].startswith("C ")
    assert any(text.endswith("%") for text in texts)
    assert any(text.startswith("Vol ") for text in texts)
    assert any(text.startswith("LIVE ") for text in texts)  # последний бар live

    first_price = build_panel_header(data, bundle, "price", 0)
    assert all(not t.text.startswith("LIVE") for t in first_price.tokens)

    fut = build_panel_header(data, bundle, "fut_cvd", last)
    assert fut.title == PANEL_TITLES["fut_cvd"]
    assert any(t.text.startswith("Δ") for t in fut.tokens)

    funding = build_panel_header(data, bundle, "funding", last)
    assert funding.title == PANEL_TITLES["funding"]
    ftexts = [t.text for t in funding.tokens]
    assert any("на бар" in t for t in ftexts)
    assert any(t.startswith("Live ") for t in ftexts)
    assert any(t.startswith("выплата ") for t in ftexts)

    next_ts = int(bundle.next_funding_time_ms)
    with_now = build_panel_header(
        data, bundle, "funding", last, now_ms=next_ts - 3_600_000
    )
    assert any("1ч 00м" in t.text for t in with_now.tokens)


def test_oi_headers_match_pct_curves_and_missing_history() -> None:
    from app.tools.cvd_oi_flow.chart_data import ChartData

    bundle = _make_bundle(120)
    data = ChartData.from_bundle(bundle)
    last = data.n - 1
    first = 0

    absolute = build_panel_header(
        data, bundle, "oi", last, first=first, last=last
    )
    assert absolute.title == "OI"
    assert absolute.tokens[0].text.startswith("Aggregate ")

    delta = build_panel_header(
        data,
        bundle,
        "oi",
        last,
        first=first,
        last=last,
        oi_mode="delta",
    )
    assert delta.title == "OI Δ"
    assert delta.tokens[0].text.startswith("Aggregate ")

    series = oi_pct_bases(data, bundle, first, last)
    assert series
    label, _ex, _color, _width, _base, full = series[0]
    pct_header = build_panel_header(
        data,
        bundle,
        "oi",
        last,
        first=first,
        last=last,
        oi_mode="line",
        oi_show_exchanges=True,
    )
    assert pct_header.title == "OI Δ%"
    expected = f"{label} {fmt_pct(float(full[last]), 2)}"
    assert pct_header.tokens[0].text == expected

    legacy = _legacy_bundle()
    legacy_data = ChartData.from_bundle(legacy)
    missing = build_panel_header(legacy_data, legacy, "oi", 0)
    assert "нет истории (>30д)" in missing.tokens[0].text
    spot_missing = build_panel_header(legacy_data, legacy, "spot_cvd", 0)
    assert any("Спот недоступен" in t.text for t in spot_missing.tokens)


def test_layout_header_tokens_truncation() -> None:
    tokens = [("aaaa", 100.0), ("bbbb", 100.0), ("cccc", 100.0)]
    count, remaining = layout_header_tokens(50.0, tokens, 250.0)
    assert count == 1
    assert remaining == pytest.approx(78.0)

    count, remaining = layout_header_tokens(50.0, tokens, 80.0)
    assert count == 0
    assert remaining == pytest.approx(18.0)

    count, remaining = layout_header_tokens(50.0, tokens, 1000.0)
    assert count == 3
    assert remaining >= 0.0

    # Узкое окно: длинный набор токенов обрезается, не выходя за available
    assert layout_header_tokens(40.0, tokens, 300.0)[0] < len(tokens)


def test_margin_right_fits_axis_badges(qapp) -> None:
    from app.tools.cvd_oi_flow.labels import fmt_rate, fmt_usd
    from app.tools.cvd_oi_flow.paint_cache import build_styles
    from app.tools.cvd_oi_flow.scaling import fmt_price

    fm = build_styles().metrics_mono7_bold
    for text in (
        fmt_price(123456.78, 1.0),
        fmt_usd(500_000_000.0, signed=True),
        fmt_pct(99.99, 2),
        fmt_rate(0.01),
    ):
        assert fm.horizontalAdvance(text) + 12 <= MARGIN_RIGHT - 4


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


def _make_chart(bundle, width: int = 1000, height: int = 800):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()
    return chart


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


def _key(chart, key, modifiers=None, *, press: bool = True) -> None:
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    if modifiers is None:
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


def test_hover_x_and_y_zero_base_rebuilds(qapp, monkeypatch) -> None:
    from PySide6.QtCore import QPointF, Qt

    import app.tools.cvd_oi_flow.chart_widget as chart_widget_module

    calls: list[int] = []
    original_html = chart_widget_module.build_tooltip_html

    def _counting_html(*args, **kwargs):
        calls.append(1)
        return original_html(*args, **kwargs)

    monkeypatch.setattr(chart_widget_module, "build_tooltip_html", _counting_html)

    chart = _make_chart(_make_bundle(300), 1000, 800)
    rect = chart._panel_rects()[0][1]
    base_builds = chart._base_build_count
    overlays = chart._overlay_paint_count
    pos1 = QPointF(rect.left() + rect.width() * 0.4, rect.center().y() - 25.0)
    chart._update_hover_from_pos(pos1)
    chart.grab()
    assert chart._base_build_count == base_builds
    assert chart._overlay_paint_count == overlays + 1
    assert chart._hover_panel == "price"
    assert calls == []  # popup HTML не строится без Alt
    assert chart._tooltip.isHidden()

    # Y-сдвиг в том же баре: только overlay, base не пересобирается.
    pos2 = QPointF(pos1.x() + 0.5, pos1.y() + 30.0)
    chart._update_hover_from_pos(pos2)
    chart.grab()
    assert chart._base_build_count == base_builds
    assert chart._overlay_paint_count == overlays + 2
    assert calls == []

    # Alt зажат: popup открывается, HTML строится один раз.
    _key(chart, Qt.Key.Key_Alt, press=True)
    assert chart._alt_down is True
    assert not chart._tooltip.isHidden()
    assert len(calls) == 1
    _key(chart, Qt.Key.Key_Alt, press=False)
    assert chart._alt_down is False
    assert chart._tooltip.isHidden()

    # Alt синхронизируется и через модификаторы mousemove.
    _mouse(chart, "move", pos1, modifiers=Qt.KeyboardModifier.AltModifier)
    assert chart._alt_down is True
    assert not chart._tooltip.isHidden()
    _mouse(chart, "move", pos1, modifiers=Qt.KeyboardModifier.NoModifier)
    assert chart._alt_down is False
    assert chart._tooltip.isHidden()
    assert chart._base_build_count == base_builds


def test_y_axis_drag_manual_and_double_click_reset(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    rect = chart._panel_rects()[0][1]
    start_low, start_high = chart._resolved_ranges["price"]
    pos = QPointF(rect.right() + 12.0, rect.center().y())
    _mouse(chart, "press", pos)
    down = QPointF(pos.x(), pos.y() + 50.0)
    _mouse(chart, "move", down)
    scale = chart._panel_scales["price"]
    assert scale.auto is False
    assert (scale.max_val - scale.min_val) > (start_high - start_low) * 1.05
    _mouse(chart, "release", down)

    # Двойной клик по Y-оси возвращает авто-режим.
    chart.grab()
    _mouse(chart, "dblclick", pos)
    assert chart._panel_scales["price"].auto is True
    chart.grab()
    assert chart._resolved_ranges["price"] == pytest.approx(
        (start_low, start_high), rel=1e-6
    )


def test_x_axis_drag_tradingview_direction(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    last_rect = chart._panel_rects()[-1][1]
    pos = QPointF(
        last_rect.left() + last_rect.width() / 2.0, last_rect.bottom() + 10.0
    )
    start_visible = chart.viewport.visible_count
    start_anchor = chart.viewport.anchor_from_end

    _mouse(chart, "press", pos)
    _mouse(chart, "move", QPointF(pos.x() + 80.0, pos.y()))
    assert chart.viewport.visible_count < start_visible  # вправо → zoom-in
    assert chart.viewport.anchor_from_end == pytest.approx(start_anchor)
    _mouse(chart, "move", QPointF(pos.x() - 80.0, pos.y()))
    assert chart.viewport.visible_count > start_visible  # влево → zoom-out
    assert chart.viewport.anchor_from_end == pytest.approx(start_anchor)
    _mouse(chart, "release", QPointF(pos.x(), pos.y()))
    assert chart._drag == "none"

    # Двойной клик по X-оси сбрасывает X-zoom.
    chart.viewport.visible_count = 45.0
    chart.viewport.clamp(chart._data.n)
    _mouse(chart, "dblclick", pos)
    n = chart._data.n
    assert chart.viewport.visible_count == float(min(110, n))
    assert chart.viewport.anchor_from_end == pytest.approx(
        -chart.viewport.default_right_padding(n)
    )


def test_oi_manual_scale_auto_reset_on_mode_switch(qapp) -> None:
    chart = _make_chart(_make_bundle(120), 1000, 800)
    chart._panel_scales["oi"].set_manual((1.0, 2.0))
    chart._panel_scales["price"].set_manual((1.0, 2.0))

    chart.set_display_modes(
        price_mode="candles", oi_mode="delta", oi_show_exchanges=False
    )
    assert chart._panel_scales["oi"].auto is True
    assert chart._panel_scales["price"].auto is False  # ручной price сохранён

    chart._panel_scales["oi"].set_manual((1.0, 2.0))
    chart.set_display_modes(
        price_mode="line", oi_mode="delta", oi_show_exchanges=True
    )
    assert chart._panel_scales["oi"].auto is True  # смена exchanges тоже сброс
    assert chart._panel_scales["price"].auto is False

    # Без смены OI-режима ручная шкала OI сохраняется.
    chart._panel_scales["oi"].set_manual((1.0, 2.0))
    chart.set_display_modes(
        price_mode="line", oi_mode="delta", oi_show_exchanges=True
    )
    assert chart._panel_scales["oi"].auto is False


def _splitter_point(chart):
    from PySide6.QtCore import QPointF

    panels = chart._panel_rects()
    y = (float(panels[0][1].bottom()) + float(panels[1][1].top())) / 2.0
    x = float(panels[0][1].center().x())
    return QPointF(x, y)


def test_splitter_drag_weights_and_min_height(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    received: list[dict] = []
    chart.panel_weights_changed.connect(lambda w: received.append(dict(w)))
    panels_before = chart._panel_rects()
    h1_before = float(panels_before[0][1].height())
    pos = _splitter_point(chart)

    _mouse(chart, "press", pos)
    _mouse(chart, "move", QPointF(pos.x(), pos.y() + 35.0))
    _mouse(chart, "release", pos)

    assert len(received) == 1
    assert chart.panel_weights["price"] > 0.32
    assert sum(chart.panel_weights.values()) == pytest.approx(1.0)
    assert float(chart._panel_rects()[0][1].height()) > h1_before

    # Экстремальный драг вниз: нижняя панель не меньше 56px.
    pos2 = _splitter_point(chart)
    _mouse(chart, "press", pos2)
    _mouse(chart, "move", QPointF(pos2.x(), pos2.y() + 5000.0))
    panels_after = chart._panel_rects()
    assert float(panels_after[1][1].height()) >= MIN_PANEL_HEIGHT - 1e-3
    _mouse(chart, "release", pos2)


def test_splitter_weights_persist_and_reset(qapp, tmp_path) -> None:
    from PySide6.QtCore import QPointF

    from app.core.config import ConfigService
    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    config = ConfigService(tmp_path / "config.json")
    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=config)
    page.resize(1200, 800)
    page.layout().activate()
    page.chart.resize(1200, 700)
    page.apply_bundle(_make_bundle(300))
    chart = page.chart
    chart.grab()
    pos = _splitter_point(chart)
    _mouse(chart, "press", pos)
    _mouse(chart, "move", QPointF(pos.x(), pos.y() + 40.0))
    _mouse(chart, "release", pos)
    assert "price" in page._panel_weights
    assert page._panel_weights["price"] > 0.32
    page._save_toolbar_state()
    raw = config.load_raw()
    assert raw["CVD_PANEL_WEIGHTS"]["price"] == pytest.approx(
        chart.panel_weights["price"], abs=1e-3
    )
    assert sum(raw["CVD_PANEL_WEIGHTS"].values()) == pytest.approx(1.0, abs=1e-5)

    # «Сброс» тулбара возвращает дефолтные веса и авто-шкалы.
    chart._panel_scales["price"].set_manual((1.0, 2.0))
    page._reset_toolbar_defaults()
    assert chart.panel_weights["price"] == pytest.approx(0.288)
    assert chart._panel_scales["price"].auto is True
    page.deleteLater()


def test_jump_to_latest_pill_visibility_and_click(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    chart.jump_to_latest()
    chart.grab()
    assert chart._jump_rect is None  # у live-края кнопка скрыта

    chart.viewport.anchor_from_end = 20.0
    chart.viewport.clamp(chart._data.n)
    chart.grab()
    rect = chart._jump_rect
    assert rect is not None
    center = QPointF(rect.center().x(), rect.center().y())
    _mouse(chart, "press", center)
    n = chart._data.n
    assert chart.viewport.anchor_from_end == pytest.approx(
        -chart.viewport.default_right_padding(n)
    )
    chart.grab()
    assert chart._jump_rect is None


def test_double_click_plot_resets_view_and_scales(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    n = chart._data.n
    chart._panel_scales["price"].set_manual((1.0, 2.0))
    chart._panel_scales["oi"].set_manual((3.0, 4.0))
    chart.viewport.visible_count = 40.0
    chart.viewport.anchor_from_end = 100.0
    chart.viewport.clamp(n)
    rect = chart._panel_rects()[0][1]
    _mouse(chart, "dblclick", QPointF(rect.center().x(), rect.center().y()))
    assert all(scale.auto for scale in chart._panel_scales.values())
    assert chart.viewport.visible_count == float(min(110, n))
    assert chart.viewport.anchor_from_end == pytest.approx(
        -chart.viewport.default_right_padding(n)
    )


def test_keyboard_navigation(qapp) -> None:
    from PySide6.QtCore import Qt

    chart = _make_chart(_make_bundle(300), 1000, 800)
    n = chart._data.n
    chart.jump_to_latest()
    base_anchor = chart.viewport.anchor_from_end

    _key(chart, Qt.Key.Key_Left)
    assert chart.viewport.anchor_from_end == pytest.approx(
        base_anchor + 0.05 * chart.viewport.visible_count
    )
    anchor_after_left = chart.viewport.anchor_from_end
    _key(chart, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert chart.viewport.anchor_from_end == pytest.approx(
        anchor_after_left + 0.25 * chart.viewport.visible_count
    )
    _key(chart, Qt.Key.Key_Right)
    assert chart.viewport.anchor_from_end == pytest.approx(
        anchor_after_left
        + 0.25 * chart.viewport.visible_count
        - 0.05 * chart.viewport.visible_count
    )

    visible_before = chart.viewport.visible_count
    _key(chart, Qt.Key.Key_Plus)
    assert chart.viewport.visible_count == pytest.approx(visible_before * 0.82)
    visible_after_zoom = chart.viewport.visible_count
    _key(chart, Qt.Key.Key_Minus)
    assert chart.viewport.visible_count > visible_after_zoom

    _key(chart, Qt.Key.Key_Home)
    assert chart.viewport.anchor_from_end == pytest.approx(
        float(n) - chart.viewport.visible_count
    )
    _key(chart, Qt.Key.Key_End)
    assert chart.viewport.anchor_from_end == pytest.approx(
        -chart.viewport.default_right_padding(n)
    )

    chart._panel_scales["price"].set_manual((1.0, 2.0))
    chart.viewport.visible_count = 35.0
    chart.viewport.clamp(n)
    _key(chart, Qt.Key.Key_R)
    assert chart.viewport.visible_count == float(min(110, n))
    assert chart._panel_scales["price"].auto is True


def test_y_crosshair_works_in_right_padding(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(_make_bundle(300), 1000, 800)
    chart.jump_to_latest()
    chart.grab()
    rect = chart._panel_rects()[0][1]
    padding_px = chart.viewport.default_right_padding(
        chart._data.n
    ) * chart.viewport.slot_width(float(rect.width()), chart._data.n)
    assert padding_px > 10.0
    pos = QPointF(
        float(rect.right()) - padding_px * 0.4, float(rect.center().y())
    )
    chart._update_hover_from_pos(pos)
    assert chart._hover_panel == "price"
    assert chart._hover_pos is not None
    # В будущем пустом пространстве индекса бара нет, но Y-crosshair активен
    assert chart.viewport.hover_index is None
    chart.grab()  # отрисовка Y-линии/бейджа в паддинге не падает
    assert "price" in chart._resolved_ranges
    assert chart._base_build_count == 1  # fallback заголовка — overlay


def test_comboboxes_do_not_clip_text(qapp) -> None:
    from PySide6.QtGui import QFontMetrics

    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    params = DashboardParams(timeframe="1h", history_bars=120, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=None)
    page.resize(1200, 800)
    page.layout().activate()
    for combo in (page._price_combo, page._oi_combo):
        assert combo.maximumWidth() > combo.minimumWidth()
        fm = QFontMetrics(combo.font())
        for index in range(combo.count()):
            text = combo.itemText(index)
            assert combo.minimumWidth() >= fm.horizontalAdvance(text) + 16
    assert page._price_combo.itemText(0) == "Свечи"
    assert page._price_combo.itemText(1) == "Линия"
    assert page._oi_combo.itemText(0) == "Линия"
    assert page._oi_combo.itemText(1) == "ΔOI"
    page.deleteLater()


def test_offscreen_page_smoke_sizes_and_dpr(qapp) -> None:
    from PySide6.QtCore import QPointF

    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    for width, height in ((1400, 800), (1000, 700)):
        for dpr in (1.0, 1.5):
            page = CvdOiFlowPage(params, 60, config=None)
            page.resize(width, height)
            page.layout().activate()
            page.chart.resize(width, height - 110)
            page.apply_bundle(_make_bundle(300))
            chart = page.chart
            chart._test_dpr = dpr
            pix = page.grab()
            assert not pix.isNull()
            base_builds = chart._base_build_count
            rect = chart._panel_rects()[0][1]
            pos = QPointF(
                rect.left() + rect.width() * 0.5, rect.center().y() - 15.0
            )
            chart._update_hover_from_pos(pos)
            chart.grab()
            chart._update_hover_from_pos(
                QPointF(pos.x() + 0.5, pos.y() + 25.0)
            )
            chart.grab()
            assert chart._base_build_count == base_builds
            assert chart._base_build_count >= 1
            page.deleteLater()
