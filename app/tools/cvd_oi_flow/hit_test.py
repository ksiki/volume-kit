"""Чистая геометрия попаданий мыши по зонам графика CVD & OI Flow (без Qt)."""

from __future__ import annotations

from dataclasses import dataclass

SPLITTER_HIT_PAD = 4.0
JUMP_BUTTON_WIDTH = 28.0
JUMP_BUTTON_HEIGHT = 20.0
JUMP_BUTTON_MARGIN = 8.0

KIND_PLOT = "plot"
KIND_Y_AXIS = "y_axis"
KIND_X_AXIS = "x_axis"
KIND_SPLITTER = "splitter"
KIND_JUMP = "jump"
KIND_OUTSIDE = "outside"

_CURSOR_BY_KIND: dict[str, str] = {
    KIND_PLOT: "cross",
    KIND_Y_AXIS: "size_ver",
    KIND_X_AXIS: "size_hor",
    KIND_SPLITTER: "size_ver",
    KIND_JUMP: "pointing_hand",
    KIND_OUTSIDE: "arrow",
}


@dataclass(frozen=True)
class HitResult:
    kind: str
    panel_key: str | None = None
    splitter_index: int | None = None


def compute_jump_rect(price_rect) -> tuple[float, float, float, float]:
    """Прямоугольник кнопки «Jump to latest» (x, y, w, h) в правом нижнем углу.

    Снизу оставлено 10px (вместо 8), чтобы кнопка не перекрывала 5px ленту
    режима потока рынка (Stage 5B).
    """
    left = float(price_rect.right()) - JUMP_BUTTON_MARGIN - JUMP_BUTTON_WIDTH
    top = float(price_rect.bottom()) - 10.0 - JUMP_BUTTON_HEIGHT
    return left, top, JUMP_BUTTON_WIDTH, JUMP_BUTTON_HEIGHT


def cursor_name_for(kind: str) -> str:
    return _CURSOR_BY_KIND.get(kind, "arrow")


def _contains(rect, x: float, y: float) -> bool:
    return (
        float(rect.left()) <= x <= float(rect.right())
        and float(rect.top()) <= y <= float(rect.bottom())
    )


def hit_test(
    x: float,
    y: float,
    panels,
    widget_width: float,
    widget_height: float,
    jump_rect=None,
) -> HitResult:
    """Определяет зону под курсором.

    Приоритет: jump-кнопка → сплиттер (зазор ±4px в пределах plot-x) →
    Y-ось панели → X-ось → тело панели → outside.
    """
    if not panels:
        return HitResult(KIND_OUTSIDE)
    x = float(x)
    y = float(y)
    if jump_rect is not None and (
        float(jump_rect.left()) <= x <= float(jump_rect.right())
        and float(jump_rect.top()) <= y <= float(jump_rect.bottom())
    ):
        return HitResult(KIND_JUMP)

    first_rect = panels[0][1]
    left = float(first_rect.left())
    right = float(first_rect.right())

    for index in range(len(panels) - 1):
        _key_a, rect_a = panels[index]
        _key_b, rect_b = panels[index + 1]
        gap_top = float(rect_a.bottom())
        gap_bottom = float(rect_b.top())
        if gap_bottom < gap_top:
            gap_top, gap_bottom = gap_bottom, gap_top
        if (
            gap_top - SPLITTER_HIT_PAD <= y <= gap_bottom + SPLITTER_HIT_PAD
            and left <= x <= right
        ):
            return HitResult(KIND_SPLITTER, splitter_index=index)

    for key, rect in panels:
        if (
            float(rect.right()) < x <= max(float(widget_width) - 1.0, float(rect.right()))
            and float(rect.top()) <= y <= float(rect.bottom())
        ):
            return HitResult(KIND_Y_AXIS, panel_key=key)

    last_rect = panels[-1][1]
    if (
        float(last_rect.bottom()) < y <= float(widget_height) - 1.0
        and left <= x <= right
    ):
        return HitResult(KIND_X_AXIS)

    for key, rect in panels:
        if _contains(rect, x, y):
            return HitResult(KIND_PLOT, panel_key=key)

    return HitResult(KIND_OUTSIDE)
