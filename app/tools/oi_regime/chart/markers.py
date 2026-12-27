"""Маркеры и бейджи графика: приоритет, анти-наложение, standalone-поглощения.

Приоритет (меньше — важнее): поглощения → наборы (+Лонг/+Шорт) → закрытия.
При сильном отдалении (узкий слот бара) текстовые подписи скрываются, чтобы
не превращать график в «кашу»: подробности остаются в crosshair и тултипе.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPen,
    QPolygonF,
)

from app.services.oi_regime.models import SPOT_STATUS_DIV, SPOT_STATUS_SYNC
from app.tools.oi_regime.chart import lod
from app.tools.oi_regime.chart.render_price import ABSORPTION_COLOR, STANDALONE_COLOR
from app.tools.oi_regime.labels import regime_badge_text, regime_compact_text
from app.ui.theme import FONT_FAMILY_MONO, PALETTE

# Ниже этой ширины слота текстовые подписи не рисуются вовсе.
MARKER_MIN_LABEL_SLOT = 9.0
# Ниже этой ширины слота используются только компактные коды (L+/S−).
MARKER_COMPACT_SLOT = 24.0
_MARKER_MAX_LEVELS = 3
_MARKER_MAX_LEVELS_COMPACT = 2
_BUILD_KEYS = ("LONG_BUILD", "SHORT_BUILD")


def marker_priority(key: str | None, is_absorption: bool) -> int:
    """Приоритет маркера: 0 — поглощение/ловушка, 1 — набор, 2 — закрытие."""
    if is_absorption:
        return 0
    if key in _BUILD_KEYS:
        return 1
    return 2


def _marker_label(bar, *, compact: bool) -> str:
    if compact:
        return regime_compact_text(bar.regime_key, bar.is_absorption)
    return regime_badge_text(bar.regime_key, bar.regime_label, bar.is_absorption)


def _draw_standalone(
    chart,
    painter: QPainter,
    rect: QRectF,
    low: float,
    high: float,
    standalone: list[int],
) -> None:
    if not standalone:
        return
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(STANDALONE_COLOR))
    for index in standalone:
        bar = chart._bars[index]
        x = chart._x_for_index(index, rect)
        y = chart._price_to_y(bar.high, rect, low, high) - 7.0
        y = max(rect.top() + 3.0, y)
        diamond = QPolygonF(
            [
                QPointF(x, y - 4.0),
                QPointF(x + 4.0, y),
                QPointF(x, y + 4.0),
                QPointF(x - 4.0, y),
            ]
        )
        painter.drawPolygon(diamond)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def draw_markers(
    chart,
    painter: QPainter,
    rect: QRectF,
    first: int,
    last: int,
    low: float,
    high: float,
    span: float,
) -> None:
    slot = chart._slot_width(rect)
    view_start, _ = chart._view_start_end()
    if slot < MARKER_MIN_LABEL_SLOT:
        # Слишком плотно: только компактные точки поглощений (без полного
        # сканирования всех баров), схлопнутые до одного на пиксельный столбец.
        series = getattr(chart, "_lod_series", None)
        dense: list[int]
        if series:
            mask = chart._lod_marked_mask()
            absorption = series["absorption"]
            dense = [
                index
                for index in range(first, last + 1)
                if mask[index] and absorption[index]
            ]
        else:
            dense = [
                index
                for index in range(first, last + 1)
                if chart._is_bar_marked(chart._bars[index])
                and marker_priority(
                    chart._bars[index].regime_key,
                    chart._bars[index].is_absorption,
                )
                == 0
            ]
        if len(dense) > max(32, int(rect.width())):
            dense = lod.compress_by_pixel(dense, rect.width(), view_start, slot)
        standalone: list[int] = []
        if chart._show_standalone_absorption:
            standalone = [
                index
                for index in range(first, last + 1)
                if chart._bars[index].is_standalone_absorption
                and (
                    not chart._hide_weak_spot
                    or chart._bars[index].spot_status
                    in (SPOT_STATUS_SYNC, SPOT_STATUS_DIV)
                )
            ]
            if len(standalone) > max(32, int(rect.width())):
                standalone = lod.compress_by_pixel(
                    standalone, rect.width(), view_start, slot
                )
        groups: dict[str, list[QRectF]] = {}
        bottom = rect.bottom()
        scale = rect.height() / (high - low) if high > low else 0.0
        top_limit = rect.top() + 3.0
        for index in dense:
            bar = chart._bars[index]
            x = rect.left() + (index - view_start + 0.5) * slot
            y = bottom - (bar.high - low) * scale - 5.0
            if y < top_limit:
                y = top_limit
            color_key = bar.color or PALETTE["accent"]
            groups.setdefault(color_key, []).append(
                QRectF(x - 2.0, y - 2.0, 4.0, 4.0)
            )
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(Qt.PenStyle.NoPen)
        for color_key, rects in groups.items():
            painter.setBrush(QColor(color_key))
            painter.drawRects(rects)
        painter.restore()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        _draw_standalone(chart, painter, rect, low, high, standalone)
        return

    entries = [
        (index, chart._bars[index])
        for index in range(first, last + 1)
        if chart._is_bar_marked(chart._bars[index])
    ]
    standalone = (
        [
            index
            for index in range(first, last + 1)
            if chart._bars[index].is_standalone_absorption
            and (
                not chart._hide_weak_spot
                or chart._bars[index].spot_status in (SPOT_STATUS_SYNC, SPOT_STATUS_DIV)
            )
        ]
        if chart._show_standalone_absorption
        else []
    )
    if not entries and not standalone:
        return
    if len(standalone) > max(32, int(rect.width())):
        standalone = lod.compress_by_pixel(
            standalone, rect.width(), view_start, slot
        )

    compact = slot < MARKER_COMPACT_SLOT
    font = QFont(FONT_FAMILY_MONO, 7 if compact else 8, QFont.Weight.Bold)
    painter.setFont(font)
    metrics = QFontMetrics(font)
    height = 13.0 if compact else 15.0
    max_levels = _MARKER_MAX_LEVELS_COMPACT if compact else _MARKER_MAX_LEVELS

    # Раскладываем в порядке приоритета: важные бейджи получают лучшие места.
    ordered = sorted(
        entries,
        key=lambda item: (
            marker_priority(item[1].regime_key, item[1].is_absorption),
            item[0],
        ),
    )
    placed: list[tuple[object, str, float, float, int]] = []
    right_edges: list[float] = []
    for index, bar in ordered:
        text = _marker_label(bar, compact=compact)
        if not text:
            continue
        pad = 6 if compact else 10
        width = metrics.horizontalAdvance(text) + pad
        x = chart._x_for_index(index, rect)
        level = 0
        while level < max_levels and (x - width / 2) < (
            right_edges[level] if level < len(right_edges) else -1e9
        ) + 2.0:
            level += 1
        if level >= max_levels:
            continue
        while len(right_edges) <= level:
            right_edges.append(-1e9)
        right_edges[level] = x + width / 2.0
        placed.append((bar, text, width, x, level))

    for bar, text, width, x, level in placed:
        y_high = chart._price_to_y(bar.high, rect, low, high)
        badge_y = y_high - height - 3 - level * (height + 1)
        if badge_y < rect.top() + 1:
            y_low = chart._price_to_y(bar.low, rect, low, high)
            badge_y = y_low + 2 + level * (height + 1)
        badge_y = min(max(rect.top() + 1, badge_y), rect.bottom() - height - 1)

        badge = QRectF(x - width / 2, badge_y, width, height)
        painter.setPen(Qt.PenStyle.NoPen)
        fill = QColor(bar.color or PALETTE["accent"])
        painter.setBrush(fill)
        painter.drawRoundedRect(badge, 3, 3)
        if bar.is_absorption:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(ABSORPTION_COLOR), 1.2, Qt.PenStyle.DotLine))
            painter.drawRoundedRect(badge.adjusted(-1, -1, 1, 1), 3, 3)
        if bar.is_live:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#FFFFFF"), 1, Qt.PenStyle.DashLine))
            painter.drawRoundedRect(badge, 3, 3)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)

    _draw_standalone(chart, painter, rect, low, high, standalone)
    painter.setBrush(Qt.BrushStyle.NoBrush)
