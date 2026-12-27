"""Интерактивность графика: zoom, pan, линейка, crosshair и hover по зонам.

Функции возвращают ``True``, если событие обработано (иначе виджет вызывает
базовую реализацию ``super().<event>``).
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent

from app.tools.oi_regime.chart import geometry
from app.tools.oi_regime.chart import tooltip as chart_tooltip

MIN_VIEW_BARS = geometry.MIN_VIEW_BARS


def clear_flash(chart) -> None:
    chart._flash_index = None
    chart.update()


def wheel_event(chart, event: QWheelEvent) -> bool:
    if not chart._bars:
        return False
    price_rect, _ = chart._rects()
    if not price_rect.contains(event.position()):
        return False
    delta = event.angleDelta().y()
    if delta == 0:
        return False
    factor = 0.82 if delta > 0 else 1.22
    old_count = chart._visible_count
    fraction = (event.position().x() - price_rect.left()) / max(1.0, price_rect.width())
    new_count, new_anchor = geometry.zoom_view(
        old_count,
        chart._anchor_from_end,
        len(chart._bars),
        factor,
        fraction,
        min_view=MIN_VIEW_BARS,
    )
    if abs(new_count - old_count) < 0.01:
        return False
    chart._visible_count = new_count
    chart._anchor_from_end = new_anchor
    chart._clamp_view()
    update_hover_from_pos(chart, event.position())
    chart.update()
    event.accept()
    return True


def mouse_press_event(chart, event: QMouseEvent) -> bool:
    if not chart._bars:
        return False
    price_rect, _ = chart._rects()
    if not price_rect.contains(event.position()):
        return False
    # Основной запуск линейки — зажатие СКМ; Shift + ЛКМ оставлен
    # как резервный вариант и не мешает панорамированию.
    shift_left = event.button() == Qt.MouseButton.LeftButton and bool(
        event.modifiers() & Qt.KeyboardModifier.ShiftModifier
    )
    if event.button() == Qt.MouseButton.MiddleButton or shift_left:
        chart._panning = False
        chart._measuring = True
        chart._measure_start = event.position()
        chart._measure_end = event.position()
        chart._tooltip.hide()
        chart.setCursor(Qt.CursorShape.CrossCursor)
        chart.update()
        event.accept()
        return True
    if event.button() == Qt.MouseButton.LeftButton:
        chart._measure_start = None
        chart._measure_end = None
        chart._selected_index = None
        chart._selected_ts = None
        chart._panning = True
        chart._pan_start_x = event.position().x()
        chart._pan_anchor = chart._anchor_from_end
        chart.setCursor(Qt.CursorShape.ClosedHandCursor)
        chart._tooltip.hide()
        event.accept()
        return True
    return False


def mouse_move_event(chart, event: QMouseEvent) -> bool:
    if chart._measuring:
        if event.buttons() & (
            Qt.MouseButton.MiddleButton | Qt.MouseButton.LeftButton
        ):
            price_rect, _ = chart._rects()
            pos = event.position()
            chart._measure_end = QPointF(
                min(max(pos.x(), price_rect.left()), price_rect.right()),
                min(max(pos.y(), price_rect.top()), price_rect.bottom()),
            )
            chart.update()
            event.accept()
            return True
        # Кнопка уже отпущена (например, релиз пришёл вне виджета).
        chart._measuring = False
        chart.setCursor(Qt.CursorShape.ArrowCursor)
    if chart._panning:
        price_rect, _ = chart._rects()
        slot = chart._slot_width(price_rect)
        delta_bars = (event.position().x() - chart._pan_start_x) / max(1.0, slot)
        chart._anchor_from_end = chart._pan_anchor + delta_bars
        chart._clamp_view()
        chart._tooltip.hide()
        chart.update()
        event.accept()
        return True
    update_hover_from_pos(chart, event.position())
    event.accept()
    return True


def mouse_release_event(chart, event: QMouseEvent) -> bool:
    if chart._measuring and event.button() in (
        Qt.MouseButton.MiddleButton,
        Qt.MouseButton.LeftButton,
    ):
        chart._measuring = False
        chart.setCursor(Qt.CursorShape.ArrowCursor)
        chart.update()
        event.accept()
        return True
    if chart._panning and event.button() == Qt.MouseButton.LeftButton:
        chart._panning = False
        chart.setCursor(Qt.CursorShape.ArrowCursor)
        event.accept()
        return True
    return False


def mouse_double_click_event(chart, event: QMouseEvent) -> bool:
    if event.button() == Qt.MouseButton.LeftButton:
        chart.reset_view()
        event.accept()
        return True
    return False


def leave_event(chart, event) -> bool:
    chart._hover_index = None
    chart._hover_pos = None
    chart._hover_zone = None
    chart._panning = False
    chart._measuring = False
    chart.setCursor(Qt.CursorShape.ArrowCursor)
    chart._tooltip.hide()
    chart.update()
    return True


def update_hover_from_pos(chart, pos: QPointF) -> None:
    price_rect, z_rect = chart._rects()
    ribbon_rect = chart._ribbon_rect
    in_chart = (
        price_rect.contains(pos)
        or (z_rect is not None and z_rect.contains(pos))
        or (ribbon_rect is not None and ribbon_rect.contains(pos))
    )
    if not in_chart:
        chart._hover_index = None
        chart._hover_pos = None
        chart._hover_zone = None
        chart._tooltip.hide()
        chart.update()
        return
    index = chart._index_at_x(pos.x(), price_rect)
    zone = chart._zone_for_index(index)
    changed = index != chart._hover_index or zone != chart._hover_zone
    chart._hover_index = index
    chart._hover_pos = pos
    chart._hover_zone = zone
    if changed:
        chart_tooltip.update_tooltip(chart)
    else:
        # Индекс и hover-зона не изменились: HTML-тултип не пересобираем,
        # только двигаем окно и перерисовываем лёгкий crosshair-оверлей.
        chart_tooltip.position_tooltip(chart)
    chart.update()
