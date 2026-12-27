"""Юнит-тесты геометрии графика (без Qt)."""

from __future__ import annotations

import math
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.tools.oi_regime.chart import geometry
from app.tools.oi_regime.chart.geometry import RectF


def bar(high: float, low: float):
    return SimpleNamespace(high=high, low=low)


def test_geometry_module_does_not_need_qt() -> None:
    # Модуль геометрии обязан работать без PySide6: проверяем в чистом процессе
    code = (
        "import sys; import app.tools.oi_regime.chart.geometry as g; "
        "assert 'PySide6' not in sys.modules, 'geometry pulled Qt'; "
        "assert g.nice_step(10.0) > 0"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_clamp_view_bounds() -> None:
    # Видимое окно не может превышать число баров
    assert geometry.clamp_view(200.0, 0.0, 100) == (100.0, 0.0)
    # Якорь ограничен диапазоном [0, n - visible]
    assert geometry.clamp_view(30.0, -5.0, 100) == (30.0, 0.0)
    assert geometry.clamp_view(30.0, 999.0, 100) == (30.0, 70.0)
    assert geometry.clamp_view(30.0, 12.5, 100) == (30.0, 12.5)
    # Пустые данные — безопасные значения
    visible, anchor = geometry.clamp_view(0.0, 5.0, 0)
    assert visible >= 1.0 and anchor == 0.0


def test_view_start_end_and_visible_indices() -> None:
    assert geometry.view_start_end(10, 5.0, 0.0) == (5.0, 9.0)
    assert geometry.view_start_end(10, 5.0, 2.0) == (3.0, 7.0)
    assert geometry.visible_indices(10, 5.0, 0.0) == (5, 9)
    assert geometry.visible_indices(10, 5.0, 2.0) == (3, 7)
    # Дробный сдвиг: окно шире видимой части баров (start=6.0, end=8.5)
    first, last = geometry.visible_indices(10, 3.5, 0.5)
    assert first == 6 and last == 9
    assert geometry.visible_indices(0, 10.0, 0.0) == (0, -1)


def test_index_at_x_and_x_for_index_roundtrip() -> None:
    rect = RectF(0.0, 0.0, 500.0, 300.0)
    # 5 видимых баров на ширине 500 -> слот 100 px, бары 5..9
    visible, anchor = 5.0, 0.0
    assert geometry.slot_width(rect, visible) == pytest.approx(100.0)
    x5 = geometry.x_for_index(5, rect, 10, visible, anchor)
    x9 = geometry.x_for_index(9, rect, 10, visible, anchor)
    assert x5 == pytest.approx(50.0)
    assert x9 == pytest.approx(450.0)
    assert geometry.index_at_x(x5, rect, 10, visible, anchor) == 5
    assert geometry.index_at_x(x9 + 49.0, rect, 10, visible, anchor) == 9
    # Вне области баров
    assert geometry.index_at_x(-10.0, rect, 10, visible, anchor) is None
    assert geometry.index_at_x(560.0, rect, 10, visible, anchor) is None
    assert geometry.index_at_x(10.0, rect, 0, visible, anchor) is None
    # Сдвиг якоря на 2 бара: видимые 3..7
    x3 = geometry.x_for_index(3, rect, 10, visible, 2.0)
    assert x3 == pytest.approx(50.0)
    assert geometry.index_at_x(x3, rect, 10, visible, 2.0) == 3


def test_zoom_view_keeps_anchor_under_cursor() -> None:
    visible, anchor = 100.0, 10.0  # n=200: end=189, start=90
    n = 200
    start_before, _ = geometry.view_start_end(n, visible, anchor)
    fraction = 0.25
    cursor_index_before = start_before + fraction * visible
    new_visible, new_anchor = geometry.zoom_view(
        visible, anchor, n, factor=0.8, fraction=fraction
    )
    new_visible, new_anchor = geometry.clamp_view(new_visible, new_anchor, n)
    start_after, _ = geometry.view_start_end(n, new_visible, new_anchor)
    cursor_index_after = start_after + fraction * new_visible
    assert new_visible == pytest.approx(80.0)
    assert cursor_index_after == pytest.approx(cursor_index_before, abs=1e-6)
    # Кламп снизу по MIN_VIEW_BARS и сверху по числу баров
    tiny, _ = geometry.zoom_view(30.0, 0.0, n, factor=0.1, fraction=0.0)
    assert tiny == pytest.approx(float(geometry.MIN_VIEW_BARS))
    huge, _ = geometry.zoom_view(150.0, 0.0, n, factor=5.0, fraction=0.0)
    assert huge == pytest.approx(200.0)


def test_price_range_auto_scale_visible_window_only() -> None:
    bars = [bar(110.0, 100.0), bar(120.0, 105.0), bar(90.0, 80.0)]
    # Берём только видимые бары [0..1], выброс на баре 2 игнорируется
    low, high, span = geometry.price_range(bars, 0, 1, pad_frac=0.1)
    assert span == pytest.approx(20.0)
    assert low == pytest.approx(98.0)
    assert high == pytest.approx(122.0)
    # Полное окно включает бар 2
    low2, high2, span2 = geometry.price_range(bars, 0, 2, pad_frac=0.0)
    assert (low2, high2, span2) == (80.0, 120.0, 40.0)
    # Плоский диапазон защищён от деления на ноль
    flat = [bar(100.0, 100.0)]
    low_f, high_f, span_f = geometry.price_range(flat, 0, 0, pad_frac=0.0)
    assert high_f > low_f and span_f > 0
    # Некорректные индексы
    assert geometry.price_range([], 0, 0) == (0.0, 1.0, 1.0)


def test_price_to_y_and_y_to_price_roundtrip() -> None:
    rect = RectF(0.0, 0.0, 500.0, 200.0)
    low, high = 100.0, 200.0
    assert geometry.price_to_y(high, rect, low, high) == pytest.approx(0.0)
    assert geometry.price_to_y(low, rect, low, high) == pytest.approx(200.0)
    y = geometry.price_to_y(150.0, rect, low, high)
    assert y == pytest.approx(100.0)
    assert geometry.y_to_price(y, rect, low, high) == pytest.approx(150.0)
    # Обратимость на случайной точке
    y2 = geometry.price_to_y(173.25, rect, low, high)
    assert geometry.y_to_price(y2, rect, low, high) == pytest.approx(173.25)


def test_nice_step_values() -> None:
    assert geometry.nice_step(0.0) == 1.0
    assert geometry.nice_step(10.0, target_ticks=5) == pytest.approx(2.0)
    assert geometry.nice_step(100.0, target_ticks=5) == pytest.approx(20.0)
    step = geometry.nice_step(37.5, target_ticks=6)
    assert math.isfinite(step) and step > 0


def test_layout_rects_price_and_z_separation() -> None:
    price, z_rect, ribbon = geometry.layout_rects(
        1200.0, 800.0, show_zscore=True, show_multi_bar=True
    )
    assert z_rect is not None and ribbon is not None
    # Лента сверху, цена под ней, Z-подграфик под ценой без пересечений
    assert ribbon.top() == pytest.approx(12.0)
    assert price.top() >= ribbon.bottom()
    assert z_rect.top() > price.bottom()
    assert price.left() == pytest.approx(10.0)
    assert price.right() == pytest.approx(1200.0 - 70.0)
    # Без Z-подграфика цене отдаётся вся высота
    price_only, z_none, ribbon_none = geometry.layout_rects(
        1200.0, 800.0, show_zscore=False, show_multi_bar=False
    )
    assert z_none is None and ribbon_none is None
    assert price_only.height > price.height
