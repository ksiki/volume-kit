"""Единая модель видимой области графика: зум, панорамирование и hover."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_VIEW_BARS = 110
MIN_VIEW_BARS = 20
DEFAULT_RIGHT_OFFSET_BARS = 8.0
MAX_FUTURE_FRACTION = 0.45


@dataclass
class TimeViewport:
    """Синхронное состояние окна для всех панелей графика."""

    visible_count: float = float(DEFAULT_VIEW_BARS)
    anchor_from_end: float = 0.0
    hover_index: int | None = None
    # Дефолтный запас пустого места справа (в барах) для reset()/jump_to_latest().
    # Текущий запас выражается отрицательным anchor_from_end и ограничен
    # MAX_FUTURE_FRACTION от visible_count.
    right_offset_bars: float = DEFAULT_RIGHT_OFFSET_BARS

    def max_future(self) -> float:
        return max(0.0, float(self.visible_count) * MAX_FUTURE_FRACTION)

    def default_right_padding(self, bar_count: int) -> float:
        """Дефолтный future-паддинг: 0, если все бары уже помещаются в окне."""
        if bar_count <= 0:
            return 0.0
        hidden = float(bar_count) - float(self.visible_count)
        if hidden <= 0.0:
            return 0.0
        pad = min(float(self.right_offset_bars), self.max_future(), hidden)
        return max(0.0, pad)

    def clamp(self, bar_count: int) -> None:
        if bar_count <= 0:
            self.visible_count = float(MIN_VIEW_BARS)
            self.anchor_from_end = 0.0
            self.hover_index = None
            return
        max_visible = float(bar_count)
        min_visible = float(min(MIN_VIEW_BARS, bar_count))
        self.visible_count = max(min_visible, min(float(self.visible_count), max_visible))
        max_anchor = max(0.0, max_visible - float(self.visible_count))
        min_anchor = -self.max_future()
        self.anchor_from_end = max(min_anchor, min(self.anchor_from_end, max_anchor))
        if self.hover_index is not None and not (0 <= self.hover_index < bar_count):
            self.hover_index = None

    def reset(self, bar_count: int) -> None:
        if bar_count <= 0:
            self.visible_count = float(MIN_VIEW_BARS)
            self.anchor_from_end = 0.0
            self.hover_index = None
            return
        count = min(float(DEFAULT_VIEW_BARS), float(bar_count))
        self.visible_count = max(float(min(MIN_VIEW_BARS, bar_count)), count)
        self.anchor_from_end = 0.0
        self.clamp(bar_count)
        self.anchor_from_end = -self.default_right_padding(bar_count)
        self.clamp(bar_count)
        self.hover_index = None

    def jump_to_latest(self, bar_count: int) -> None:
        if bar_count <= 0:
            self.anchor_from_end = 0.0
            return
        self.clamp(bar_count)
        self.anchor_from_end = -self.default_right_padding(bar_count)
        self.clamp(bar_count)

    def pan_bars(self, delta_bars: float, bar_count: int) -> None:
        if bar_count <= 0:
            return
        self.anchor_from_end += float(delta_bars)
        self.clamp(bar_count)

    def set_visible_right_anchored(self, new_visible: float, bar_count: int) -> None:
        """Меняет visible_count, сохраняя правый край (anchor_from_end)."""
        if bar_count <= 0:
            return
        min_visible = float(min(MIN_VIEW_BARS, bar_count))
        self.visible_count = max(
            min_visible, min(float(new_visible), float(bar_count))
        )
        self.clamp(bar_count)

    def view_start_end(self, bar_count: int) -> tuple[float, float]:
        if bar_count <= 0:
            return 0.0, 0.0
        end = (bar_count - 1) - self.anchor_from_end
        start = end - float(self.visible_count) + 1.0
        return start, end

    def slot_width(self, rect_width: float, bar_count: int) -> float:
        if bar_count <= 0:
            return 0.0
        return float(rect_width) / max(1.0, float(self.visible_count))

    def x_for_index(
        self, index: int, rect_left: float, rect_width: float, bar_count: int
    ) -> float:
        start, _ = self.view_start_end(bar_count)
        slot = self.slot_width(rect_width, bar_count)
        return float(rect_left) + (float(index) - start + 0.5) * slot

    def index_at_x(
        self, x: float, rect_left: float, rect_width: float, bar_count: int
    ) -> int | None:
        if bar_count <= 0 or rect_width <= 0:
            return None
        start, _ = self.view_start_end(bar_count)
        slot = self.slot_width(rect_width, bar_count)
        if slot <= 0:
            return None
        index = int(start + (float(x) - float(rect_left)) / slot)
        if index < 0 or index >= bar_count:
            return None
        return index

    def zoom(
        self, factor: float, cursor_fraction: float, bar_count: int
    ) -> None:
        if bar_count <= 0:
            return
        old_count = float(self.visible_count)
        min_visible = float(min(MIN_VIEW_BARS, bar_count))
        new_count = max(
            min_visible,
            min(float(bar_count), old_count * float(factor)),
        )
        if abs(new_count - old_count) < 0.01:
            return
        start, _ = self.view_start_end(bar_count)
        fraction = max(0.0, min(1.0, float(cursor_fraction)))
        anchor_index = start + fraction * old_count
        new_start = anchor_index - fraction * new_count
        new_end = new_start + new_count - 1.0
        self.visible_count = new_count
        self.anchor_from_end = (bar_count - 1) - new_end
        self.clamp(bar_count)

    def pan(self, delta_px: float, rect_width: float, bar_count: int) -> None:
        if bar_count <= 0 or rect_width <= 0:
            return
        slot = self.slot_width(rect_width, bar_count)
        if slot <= 0:
            return
        self.anchor_from_end += float(delta_px) / slot
        self.clamp(bar_count)
