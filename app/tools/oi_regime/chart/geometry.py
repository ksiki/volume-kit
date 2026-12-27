"""Геометрия графика OI & Delta Regime: viewport, координаты, автошкала.

Модуль не зависит от PySide6: все функции работают с «утиным» прямоугольником
(``QRectF`` из Qt или локальный :class:`RectF` в тестах), у которого стороны
доступны как методы (``left()/right()/top()/bottom()/width()/height()``) или
как числовые поля. Это позволяет покрывать геометрию и hit-testing
юнит-тестами без запуска Qt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

DEFAULT_VIEW_BARS = 110
MIN_VIEW_BARS = 20
PRICE_PAD_FRAC = 0.07
MULTI_RIBBON_HEIGHT = 22.0
PRICE_AXIS_WIDTH = 70.0


@dataclass(frozen=True)
class RectF:
    """Простейший прямоугольник: поля как у dataclass, стороны — методами."""

    x: float
    y: float
    width: float
    height: float

    def left(self) -> float:
        return float(self.x)

    def top(self) -> float:
        return float(self.y)

    def right(self) -> float:
        return float(self.x + self.width)

    def bottom(self) -> float:
        return float(self.y + self.height)


def _val(rect: Any, name: str) -> float:
    """Читает сторону прямоугольника: поддерживает методы QRectF и числовые поля."""
    value = getattr(rect, name)
    return float(value() if callable(value) else value)


def _left(rect: Any) -> float:
    return _val(rect, "left")


def _right(rect: Any) -> float:
    return _val(rect, "right")


def _top(rect: Any) -> float:
    return _val(rect, "top")


def _bottom(rect: Any) -> float:
    return _val(rect, "bottom")


def _width(rect: Any) -> float:
    return _val(rect, "width")


def _height(rect: Any) -> float:
    return _val(rect, "height")


def _center_y(rect: Any) -> float:
    return (_top(rect) + _bottom(rect)) / 2.0


# ==================== VIEWPORT ====================


def clamp_view(
    visible_count: float,
    anchor_from_end: float,
    bar_count: int,
) -> tuple[float, float]:
    """Ограничивает число видимых баров и якорь (сколько баров скрыто справа)."""
    n = int(bar_count)
    if n <= 0:
        return max(1.0, float(visible_count)), 0.0
    visible = max(1.0, min(float(visible_count), float(n)))
    max_anchor = max(0.0, float(n) - visible)
    anchor = max(0.0, min(float(anchor_from_end), max_anchor))
    return visible, anchor


def view_start_end(
    bar_count: int,
    visible_count: float,
    anchor_from_end: float,
) -> tuple[float, float]:
    """Дробный диапазон [start, end] индексов баров в видимом окне."""
    n = int(bar_count)
    if n <= 0:
        return 0.0, 0.0
    end = (n - 1) - float(anchor_from_end)
    start = end - float(visible_count) + 1.0
    return start, end


def visible_indices(
    bar_count: int,
    visible_count: float,
    anchor_from_end: float,
) -> tuple[int, int]:
    """Целочисленный диапазон видимых индексов (first, last); last < first — пусто."""
    n = int(bar_count)
    if n <= 0:
        return 0, -1
    start, end = view_start_end(n, visible_count, anchor_from_end)
    first = max(0, int(math.floor(start)))
    last = min(n - 1, int(math.ceil(end)))
    if last < first:
        return 0, -1
    return first, last


def slot_width(rect: Any, visible_count: float) -> float:
    """Ширина слота одного бара в пикселях."""
    return _width(rect) / max(1.0, float(visible_count))


def index_at_x(
    x: float,
    rect: Any,
    bar_count: int,
    visible_count: float,
    anchor_from_end: float,
) -> int | None:
    """Индекс бара под координатой x (или None вне баров)."""
    n = int(bar_count)
    if n <= 0 or _width(rect) <= 0:
        return None
    if float(x) < _left(rect) or float(x) > _right(rect):
        return None
    start, _ = view_start_end(n, visible_count, anchor_from_end)
    slot = slot_width(rect, visible_count)
    if slot <= 0:
        return None
    index = int(start + (float(x) - _left(rect)) / slot)
    if index < 0 or index >= n:
        return None
    return index


def x_for_index(
    index: int,
    rect: Any,
    bar_count: int,
    visible_count: float,
    anchor_from_end: float,
) -> float:
    """Пиксельный центр бара с данным индексом."""
    start, _ = view_start_end(bar_count, visible_count, anchor_from_end)
    slot = slot_width(rect, visible_count)
    return _left(rect) + (float(index) - start + 0.5) * slot


def zoom_view(
    visible_count: float,
    anchor_from_end: float,
    bar_count: int,
    factor: float,
    fraction: float,
    *,
    min_view: float = MIN_VIEW_BARS,
) -> tuple[float, float]:
    """Масштабирование колесом с сохранением бара под курсором.

    ``fraction`` — доля ширины области от левого края до курсора [0..1].
    Возвращает новые ``(visible_count, anchor_from_end)`` без финального clamp
    (его выполняет :func:`clamp_view`).
    """
    n = int(bar_count)
    if n <= 0:
        return float(visible_count), float(anchor_from_end)
    old_count = max(1.0, float(visible_count))
    new_count = max(float(min_view), min(float(n), old_count * float(factor)))
    start, _ = view_start_end(n, old_count, anchor_from_end)
    frac = max(0.0, min(1.0, float(fraction)))
    anchor_index = start + frac * old_count
    new_start = anchor_index - frac * new_count
    new_end = new_start + new_count - 1.0
    new_anchor = float(n) - 1.0 - new_end
    return new_count, new_anchor


# ==================== ЦЕНА ====================


def price_range(
    bars: Sequence[Any],
    first: int,
    last: int,
    pad_frac: float = PRICE_PAD_FRAC,
) -> tuple[float, float, float]:
    """Автошкала цены строго по видимому диапазону свечей.

    Возвращает ``(low, high, span)`` с аккуратным отступом сверху/снизу.
    """
    if not bars or last < first or first < 0 or last >= len(bars):
        return 0.0, 1.0, 1.0
    window = bars[first : last + 1]
    high = max(float(bar.high) for bar in window)
    low = min(float(bar.low) for bar in window)
    if not math.isfinite(high) or not math.isfinite(low):
        return 0.0, 1.0, 1.0
    if high <= low:
        high = low + max(1e-8, abs(low) * 0.01)
    span = high - low
    pad = span * max(0.0, float(pad_frac))
    return low - pad, high + pad, span


def price_to_y(price: float, rect: Any, low: float, high: float) -> float:
    """Цена → вертикальная координата (выше — меньший y)."""
    if high <= low:
        return _center_y(rect)
    ratio = (float(price) - low) / (high - low)
    return _bottom(rect) - ratio * _height(rect)


def y_to_price(y: float, rect: Any, low: float, high: float) -> float:
    """Вертикальная координата → цена (обратная к :func:`price_to_y`)."""
    height = _height(rect)
    if height <= 0:
        return low
    ratio = (_bottom(rect) - float(y)) / height
    return low + ratio * (high - low)


def nice_step(span: float, target_ticks: int = 5) -> float:
    """Красивый шаг сетки (1/2/5 × 10^n) под целевое число делений."""
    if not math.isfinite(span) or span <= 0:
        return 1.0
    raw = span / max(1, int(target_ticks))
    exponent = math.floor(math.log10(raw))
    fraction = raw / (10**exponent)
    if fraction <= 1:
        nice = 1.0
    elif fraction <= 2:
        nice = 2.0
    elif fraction <= 5:
        nice = 5.0
    else:
        nice = 10.0
    return nice * (10**exponent)


# ==================== РАСКЛАДКА ====================


def layout_rects(
    width: float,
    height: float,
    *,
    show_zscore: bool,
    show_multi_bar: bool,
    ribbon_height: float = MULTI_RIBBON_HEIGHT,
    right_axis_width: float = PRICE_AXIS_WIDTH,
) -> tuple[RectF, RectF | None, RectF | None]:
    """Разбиение области виджета на цену, ленту М-бар и подграфик Z.

    ``right_axis_width`` — ширина правой оси цены (подписи сетки, теги
    ``LIVE <цена>`` и ``Погл./Набор <цена>``). Виджет вычисляет её по
    ``QFontMetrics``, чтобы теги не обрезались; по умолчанию — 70 px.
    """
    left = 10.0
    axis_width = max(40.0, float(right_axis_width))
    right = max(left + 40.0, width - axis_width)
    top = 12.0
    bottom = max(top + 40.0, height - 26.0)
    total = bottom - top
    has_z = bool(show_zscore) and total >= 220
    gap = 8.0
    price_h = total * 0.72 if has_z else total
    ribbon_h = ribbon_height if show_multi_bar and price_h > 80 else 0.0
    price_top = top + ribbon_h
    price_body_h = max(20.0, price_h - ribbon_h)
    price_rect = RectF(left, price_top, right - left, price_body_h)
    ribbon_rect: RectF | None = (
        RectF(left, top, right - left, ribbon_h) if ribbon_h > 0 else None
    )
    z_rect: RectF | None = None
    if has_z:
        z_top = price_top + price_body_h + gap
        z_rect = RectF(left, z_top, right - left, max(20.0, bottom - z_top))
    return price_rect, z_rect, ribbon_rect
