"""Отрисовка ценовой части графика: сетка, свечи, фоны, уровни, лента М-бар.

Все функции принимают ``chart`` — экземпляр ``OIRegimeChart`` — и используют
его состояние/геометрические хелперы, оставаясь независимыми модулями.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen

from app.tools.oi_regime.labels import (
    REGIME_SHORT,
    TRAP_LEVEL_TAG_ABSORPTION,
    TRAP_LEVEL_TAG_BUILD,
    multi_zone_short,
    multi_zone_subtype_short,
    regime_compact_text,
)
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

# ==================== ПАЛИТРА И КОНСТАНТЫ ====================

ABSORPTION_COLOR = "#D97706"
STANDALONE_COLOR = "#B45309"
SUPPORT_COLOR = "#059669"
RESISTANCE_COLOR = "#DC2626"
MULTI_RIBBON_HEIGHT = 22.0

# Прозрачность фоновых полос аномалий: слабые едва заметны, экстремумы чётче.
ANOMALY_ALPHA_MIN = 14
ANOMALY_ALPHA_MAX = 72
# Множитель интенсивности для режима «Фон аномалий» (weak/medium/off).
ANOMALY_BG_SCALE: dict[str, float] = {"weak": 0.45, "medium": 1.0, "off": 0.0}

# Веса приоритета маркеров/уровней: меньше — важнее.
TRAP_PRIORITY_ABSORPTION = 0
TRAP_PRIORITY_BUILD = 1

_ABSORPTION_TRAP_KEYS = ("LONG_TRAP", "SHORT_TRAP")


def trap_level_kind(regime_key: str | None) -> str:
    """Тип уровня ловушки: ``absorption`` (поглощение) или ``build`` (набор)."""
    key = str(regime_key or "").upper()
    if key in _ABSORPTION_TRAP_KEYS or key.startswith("ABSORPTION"):
        return "absorption"
    return "build"


def trap_level_priority(regime_key: str | None) -> int:
    """Приоритет уровня: поглощения важнее уровней наборов."""
    return (
        TRAP_PRIORITY_ABSORPTION
        if trap_level_kind(regime_key) == "absorption"
        else TRAP_PRIORITY_BUILD
    )


def anomaly_band_alpha(strength: float, threshold: float, mode: str) -> int:
    """Прозрачность полосы аномалии пропорционально её силе (с учётом режима фона)."""
    scale = ANOMALY_BG_SCALE.get(str(mode or "medium"), 1.0)
    if scale <= 0.0:
        return 0
    threshold = max(0.5, float(threshold))
    ceiling = max(6.0, threshold * 2.0)
    ratio = max(0.0, min(1.0, (float(strength) - threshold) / max(0.1, ceiling - threshold)))
    # Слегка нелинейно: слабые аномалии почти не читаются, сильные — отчётливо.
    curved = ratio**1.25
    alpha = ANOMALY_ALPHA_MIN + (ANOMALY_ALPHA_MAX - ANOMALY_ALPHA_MIN) * curved
    return max(0, min(255, int(round(alpha * scale))))


def _fmt_price(value: float, step: float) -> str:
    decimals = 0
    if step > 0:
        decimals = max(0, min(8, int(-math.floor(math.log10(step))) if step < 1 else 0))
    return f"{value:,.{decimals}f}"


# ==================== СЕТКА И ОСИ ====================


def draw_price_grid(
    chart, painter: QPainter, rect: QRectF, low: float, high: float
) -> None:
    step = chart._nice_step(high - low, 6)
    start = math.floor(low / step) * step
    painter.setFont(QFont(FONT_FAMILY_MONO, 8))
    value = start
    while value <= high + step * 0.5:
        if low <= value <= high:
            y = chart._price_to_y(value, rect, low, high)
            painter.setPen(QPen(QColor(PALETTE["border"]), 1, Qt.PenStyle.SolidLine))
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.setPen(QColor(PALETTE["text_muted"]))
            text = _fmt_price(value, step)
            label_y = max(2.0, min(y - 8.0, chart.height() - 18.0))
            painter.drawText(
                QRectF(rect.right() + 6, label_y, 62, 16),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                text,
            )
        value += step

    painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1))
    painter.drawRect(rect)


def draw_time_axis(
    chart,
    painter: QPainter,
    price_rect: QRectF,
    z_rect: QRectF | None,
    first: int,
    last: int,
) -> None:
    axis_y = z_rect.bottom() if z_rect is not None else price_rect.bottom()
    painter.setFont(QFont(FONT_FAMILY_MONO, 8))
    painter.setPen(QColor(PALETTE["text_muted"]))
    ticks = max(3, min(8, int(price_rect.width() / 120)))
    indexes = sorted(
        {
            int(round(first + (last - first) * i / max(1, ticks - 1)))
            for i in range(ticks)
        }
    )
    for index in indexes:
        if index < first or index > last:
            continue
        x = chart._x_for_index(index, price_rect)
        painter.setPen(QPen(QColor(PALETTE["border"]), 1, Qt.PenStyle.DotLine))
        painter.drawLine(QPointF(x, price_rect.top()), QPointF(x, axis_y))
        text = chart._format_time(chart._bars[index].open_time_ms)
        painter.setPen(QColor(PALETTE["text_muted"]))
        label_left = max(0.0, min(x - 46.0, chart.width() - 92.0))
        painter.drawText(
            QRectF(label_left, axis_y + 4, 92, 16),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            text,
        )


def draw_oi_unavailable_zone(
    chart, painter: QPainter, price_rect: QRectF, first: int
) -> None:
    """Едва заметная зона левее первого бара с доступной историей OI."""
    bundle = chart._bundle
    if bundle is None or not bundle.oi_unavailable_before_index:
        return
    boundary = int(bundle.oi_unavailable_before_index)
    if boundary <= 0 or boundary >= len(chart._bars) or boundary <= first:
        return
    x_boundary = chart._x_for_index(boundary, price_rect)
    width = x_boundary - price_rect.left()
    if width <= 2:
        return
    fill = QColor(PALETTE["text_muted"])
    fill.setAlpha(16)
    painter.fillRect(
        QRectF(price_rect.left(), price_rect.top(), width, price_rect.height()), fill
    )
    painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1, Qt.PenStyle.DashLine))
    painter.drawLine(
        QPointF(x_boundary, price_rect.top()),
        QPointF(x_boundary, price_rect.bottom()),
    )
    painter.setFont(QFont(FONT_FAMILY_UI, 8))
    painter.setPen(QColor(PALETTE["text_muted"]))
    painter.drawText(
        QRectF(price_rect.left() + 6, price_rect.top() + 4, max(60.0, width - 8), 14),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        "Нет истории OI (>30д)",
    )


# ==================== ФОН АНОМАЛИЙ ====================


def draw_anomaly_bands(
    chart,
    painter: QPainter,
    price_rect: QRectF,
    z_rect: QRectF | None,
    first: int,
    last: int,
    low: float,
    high: float,
) -> None:
    """Мягкие вертикальные полосы аномалий с прозрачностью по силе сигнала."""
    mode = str(getattr(chart, "_anomaly_bg", "medium") or "medium")
    if ANOMALY_BG_SCALE.get(mode, 1.0) <= 0.0:
        return
    slot = chart._slot_width(price_rect)
    threshold = max(0.5, float(chart._threshold_oi))
    for index in range(first, last + 1):
        bar = chart._bars[index]
        if not chart._is_bar_marked(bar):
            continue
        strength = max(abs(bar.z_doi or 0.0), abs(bar.z_fut_delta or 0.0))
        alpha = anomaly_band_alpha(strength, threshold, mode)
        if alpha <= 0:
            continue
        x = chart._x_for_index(index, price_rect)
        width = max(2.0, slot * 0.82)
        color = QColor(bar.color or PALETTE["accent"])
        color.setAlpha(alpha)
        band = QRectF(x - width / 2, price_rect.top(), width, price_rect.height())
        painter.fillRect(band, color)

        if bar.is_absorption:
            # Аккуратная засечка у свечи + тонкий пунктир вместо жирной рамки.
            pen_color = QColor(ABSORPTION_COLOR)
            pen_color.setAlpha(200)
            painter.setPen(QPen(pen_color, 1, Qt.PenStyle.DotLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(band)
            y_ref = (
                chart._price_to_y(bar.high, price_rect, low, high)
                if bar.absorption_side == "LONG_TRAP"
                else chart._price_to_y(bar.low, price_rect, low, high)
            )
            painter.fillRect(
                QRectF(x - width / 2, y_ref - 1.5, width, 3.0),
                QColor(ABSORPTION_COLOR),
            )
        if bar.is_live:
            pen = QPen(QColor(PALETTE["text"]), 1.2, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(band)
        if z_rect is not None:
            z_color = QColor(bar.color or PALETTE["accent"])
            z_color.setAlpha(max(8, int(round(alpha * 0.35))))
            painter.fillRect(
                QRectF(x - width / 2, z_rect.top(), width, z_rect.height()), z_color
            )


# ==================== УРОВНИ ЛОВУШЕК ====================


def draw_trap_levels(
    chart,
    painter: QPainter,
    rect: QRectF,
    first: int,
    last: int,
    low: float,
    high: float,
) -> None:
    """Лучи уровней «застрявших» участников с разделением Погл./Набор."""
    if not chart._show_trap_levels or chart._bundle is None:
        return
    levels = [
        level
        for level in chart._bundle.trap_levels
        if level.end_index >= first and level.start_index <= last
    ]
    if not levels:
        return
    # Поглощения рисуем последними (поверх) и выше по приоритету тегов.
    levels.sort(
        key=lambda lvl: (
            -trap_level_priority(lvl.regime_key),
            lvl.start_index,
        )
    )
    slot = chart._slot_width(rect)
    painter.setFont(QFont(FONT_FAMILY_MONO, 7, QFont.Weight.Bold))
    label_metrics = QFontMetrics(painter.font())
    occupied: list[float] = []

    for level in levels:
        start = max(level.start_index, first)
        x1 = chart._x_for_index(start, rect) - slot / 2.0
        x2 = (
            chart._x_for_index(min(level.end_index, last), rect) + slot / 2.0
            if level.end_index <= last
            else rect.right()
        )
        if x2 <= x1:
            continue
        kind = trap_level_kind(level.regime_key)
        is_absorption = kind == "absorption"
        color = QColor(SUPPORT_COLOR if level.side == "SUPPORT" else RESISTANCE_COLOR)
        top_y = chart._price_to_y(level.price_high, rect, low, high)
        bottom_y = chart._price_to_y(level.price_low, rect, low, high)
        band_color = QColor(color)
        band_color.setAlpha(40 if is_absorption else 16)
        painter.fillRect(
            QRectF(x1, min(top_y, bottom_y), x2 - x1, max(2.0, abs(bottom_y - top_y))),
            band_color,
        )
        mid_y = chart._price_to_y(level.price_mid, rect, low, high)
        if is_absorption:
            pen = QPen(color, 1.9, Qt.PenStyle.SolidLine)
        else:
            pen = QPen(color, 1.1, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawLine(QPointF(x1, mid_y), QPointF(x2, mid_y))

        tag = (
            f"{TRAP_LEVEL_TAG_ABSORPTION} {_fmt_price(level.price_mid, (high - low) / 5)}"
            if is_absorption
            else f"{TRAP_LEVEL_TAG_BUILD} {_fmt_price(level.price_mid, (high - low) / 5)}"
        )
        text_w = float(label_metrics.horizontalAdvance(tag))
        label_y = max(rect.top() + 7.0, min(mid_y, rect.bottom() - 7.0))
        if any(abs(label_y - prev) < 12.0 for prev in occupied):
            continue
        occupied.append(label_y)
        tag_color = QColor(color)
        tag_color.setAlpha(255 if is_absorption else 205)
        painter.setPen(tag_color)
        painter.drawText(
            QRectF(rect.right() + 6, label_y - 7, max(62.0, text_w + 4), 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            tag,
        )


# ==================== СВЕЧИ И LIVE-ТЕГ ЦЕНЫ ====================


def draw_candles(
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
    body_w = max(1.0, min(12.0, slot * 0.62))
    for index in range(first, last + 1):
        bar = chart._bars[index]
        x = chart._x_for_index(index, rect)
        y_open = chart._price_to_y(bar.open, rect, low, high)
        y_close = chart._price_to_y(bar.close, rect, low, high)
        y_high = chart._price_to_y(bar.high, rect, low, high)
        y_low = chart._price_to_y(bar.low, rect, low, high)
        up = bar.close >= bar.open
        color = QColor(PALETTE["ok"] if up else PALETTE["err"])

        painter.setPen(QPen(color, 1))
        painter.drawLine(QPointF(x, y_high), QPointF(x, y_low))

        top = min(y_open, y_close)
        height = max(1.0, abs(y_close - y_open))
        body = QRectF(x - body_w / 2, top, body_w, height)
        fill = QColor(color)
        fill.setAlpha(230)
        painter.fillRect(body, fill)
        painter.setPen(QPen(color, 1))
        painter.drawRect(body)

    if last >= first and chart._bars[last].is_live:
        bar = chart._bars[last]
        painter.setFont(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
        progress = max(0, min(100, int(round(bar.live_progress * 100.0))))
        live_text = f"LIVE {progress}%"
        text_w = float(QFontMetrics(painter.font()).horizontalAdvance(live_text))
        pad_x = 4.0
        badge_w = text_w + pad_x * 2.0
        badge_h = 14.0
        badge_x = max(rect.left() + 4.0, rect.right() - badge_w - 6.0)
        badge = QRectF(badge_x, rect.top() + 3.0, badge_w, badge_h)
        backdrop = QColor(PALETTE["surface"])
        backdrop.setAlpha(210)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(backdrop)
        painter.drawRoundedRect(badge, 3, 3)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor(PALETTE["text"]))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, live_text)

    draw_live_price_tag(chart, painter, rect, low, high)


def draw_live_price_tag(
    chart, painter: QPainter, rect: QRectF, low: float, high: float
) -> None:
    """Чёткий правый тег текущей цены (последний бар видимого окна)."""
    if not chart._bars:
        return
    bars = chart._bars
    live = next((bar for bar in reversed(bars) if bar.is_live), bars[-1])
    price = float(live.close)
    if not math.isfinite(price) or not (low <= price <= high):
        return
    y = chart._price_to_y(price, rect, low, high)
    color = QColor(PALETTE["ok"] if live.close >= live.open else PALETTE["err"])
    painter.setPen(QPen(color, 1, Qt.PenStyle.DotLine))
    painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
    text = f"LIVE {_fmt_price(price, (high - low) / 5)}"
    painter.setFont(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
    text_w = float(QFontMetrics(painter.font()).horizontalAdvance(text)) + 8.0
    tag_h = 15.0
    tag_w = max(62.0, min(text_w, max(62.0, chart.width() - rect.right() - 4.0)))
    tag = QRectF(rect.right() + 2, y - tag_h / 2, tag_w, tag_h)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawRoundedRect(tag, 3, 3)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QColor("#F8FAFC"))
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)


# ==================== МУЛЬТИ-БАР ЗОНЫ НА ЦЕНЕ ====================


def draw_multi_zones_price(
    chart,
    painter: QPainter,
    rect: QRectF,
    first: int,
    last: int,
    low: float,
    high: float,
) -> None:
    """Спокойные границы зон и мягкая подсветка коридора при наведении."""
    zones = chart._visible_zones(first, last)
    if not zones:
        return
    hovered = chart._hover_zone

    for zone in zones:
        span = chart._zone_span(zone, rect, first, last)
        if span is None:
            continue
        x1, x2 = span
        is_hovered = (
            hovered is not None
            and hovered.regime_key == zone.regime_key
            and hovered.start_index == zone.start_index
            and hovered.end_index == zone.end_index
        )
        if is_hovered:
            y_top = chart._price_to_y(zone.price_high, rect, low, high)
            y_bottom = chart._price_to_y(zone.price_low, rect, low, high)
            corridor = QRectF(
                x1,
                min(y_top, y_bottom),
                max(1.0, x2 - x1),
                max(1.0, abs(y_bottom - y_top)),
            ).intersected(rect)
            if corridor.width() > 1 and corridor.height() > 1:
                fill = QColor(zone.color)
                fill.setAlpha(20)
                painter.fillRect(corridor, fill)
                pen = QPen(QColor(zone.color), 1.2, Qt.PenStyle.DashLine)
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(corridor)
        else:
            color = QColor(zone.color)
            color.setAlpha(52)
            pen = QPen(color, 1, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.drawLine(QPointF(x1, rect.top()), QPointF(x1, rect.bottom()))
            painter.drawLine(QPointF(x2, rect.top()), QPointF(x2, rect.bottom()))
    painter.setBrush(Qt.BrushStyle.NoBrush)


# ==================== ЛЕНТА «М-БАР» ====================


def _zone_label_fits(font: QFont, text: str, width: float) -> bool:
    if not text:
        return False
    return QFontMetrics(font).horizontalAdvance(text) <= width


def draw_multi_bar_ribbon(
    chart, painter: QPainter, rect: QRectF, first: int, last: int
) -> None:
    """Выделенная верхняя дорожка с цельными плашками многобарных зон."""
    painter.fillRect(rect, QColor(PALETTE["surface_alt"]))
    painter.setPen(QPen(QColor(PALETTE["border"]), 1))
    painter.drawLine(rect.bottomLeft(), rect.bottomRight())

    painter.setFont(QFont(FONT_FAMILY_MONO, 7))
    painter.setPen(QColor(PALETTE["text_muted"]))
    painter.drawText(
        QRectF(
            rect.right() + 6,
            rect.top(),
            max(30.0, chart.width() - rect.right() - 8.0),
            rect.height(),
        ),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        "М-бар",
    )

    painter.save()
    painter.setClipRect(rect)
    font_big = QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold)
    font_small = QFont(FONT_FAMILY_MONO, 7, QFont.Weight.Bold)
    for zone in chart._visible_zones(first, last):
        span = chart._zone_span(zone, rect, first, last)
        if span is None:
            continue
        x1, x2 = span
        width = x2 - x1
        hovered = chart._hover_zone
        is_hovered = (
            hovered is not None
            and hovered.regime_key == zone.regime_key
            and hovered.start_index == zone.start_index
            and hovered.end_index == zone.end_index
        )
        plaque = QRectF(
            x1 + 1.0, rect.top() + 3.0, max(2.0, width - 2.0), rect.height() - 6.0
        )
        color = QColor(zone.color)

        fill = QColor(color)
        fill.setAlpha(120 if is_hovered else 52)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(plaque, 4, 4)

        border = QColor(color)
        border.setAlpha(235 if is_hovered else 150)
        pen = QPen(border, 1.4 if is_hovered else 1.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(
            QPointF(plaque.left() + 3, plaque.top()),
            QPointF(plaque.right() - 3, plaque.top()),
        )
        painter.drawLine(
            QPointF(plaque.left(), plaque.top() + 2),
            QPointF(plaque.left(), plaque.bottom() - 2),
        )
        painter.drawLine(
            QPointF(plaque.right(), plaque.top() + 2),
            QPointF(plaque.right(), plaque.bottom() - 2),
        )

        vis_left = max(plaque.left(), rect.left())
        vis_right = min(plaque.right(), rect.right())
        vis_width = max(0.0, vis_right - vis_left)
        if vis_width <= 0:
            continue
        base_label = f"{multi_zone_short(zone.regime_key)} · {zone.bar_count}б"
        subtype_short = multi_zone_subtype_short(zone.subtype)
        full_label = f"{base_label} · {subtype_short}" if subtype_short else base_label
        medium = REGIME_SHORT.get(zone.regime_key, "")
        medium_label = f"{medium} ×{zone.bar_count}" if medium else ""
        compact_label = regime_compact_text(zone.regime_key)
        label = ""
        label_font = font_big
        if _zone_label_fits(label_font, full_label, vis_width - 8.0):
            label = full_label
        elif _zone_label_fits(label_font, base_label, vis_width - 8.0):
            label = base_label
        else:
            label_font = font_small
            for candidate in (medium_label, compact_label):
                if _zone_label_fits(label_font, candidate, vis_width - 6.0):
                    label = candidate
                    break
        if label:
            text_color = QColor(zone.color)
            text_color.setAlpha(255)
            painter.setFont(label_font)
            painter.setPen(text_color)
            painter.drawText(
                QRectF(vis_left, plaque.top(), vis_width, plaque.height()),
                Qt.AlignmentFlag.AlignCenter,
                label,
            )
    painter.restore()
    painter.setBrush(Qt.BrushStyle.NoBrush)


# ==================== ВЫДЕЛЕНИЕ / ВСПЫШКА / ЛИНЕЙКА / CROSSHAIR ====================


def draw_selection(
    chart,
    painter: QPainter,
    price_rect: QRectF,
    z_rect: QRectF | None,
    first: int,
    last: int,
) -> None:
    """Тонкая вертикальная линия на выбранной из ленты свече."""
    index = chart._selected_index
    if index is None or not (0 <= index < len(chart._bars)):
        return
    if not (first <= index <= last):
        return
    x = chart._x_for_index(index, price_rect)
    bottom = z_rect.bottom() if z_rect is not None else price_rect.bottom()
    pen = QPen(QColor(PALETTE["accent"]), 1.0, Qt.PenStyle.SolidLine)
    pen.setCosmetic(True)
    painter.setPen(pen)
    painter.drawLine(QPointF(x, price_rect.top()), QPointF(x, bottom))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(PALETTE["accent"]))
    painter.drawEllipse(QPointF(x, price_rect.top() + 3.0), 2.5, 2.5)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def draw_flash(
    chart, painter: QPainter, price_rect: QRectF, z_rect: QRectF | None
) -> None:
    index = chart._flash_index
    if index is None or index < 0 or index >= len(chart._bars):
        return
    x = chart._x_for_index(index, price_rect)
    slot = chart._slot_width(price_rect)
    top = price_rect.top()
    bottom = z_rect.bottom() if z_rect is not None else price_rect.bottom()
    color = QColor(PALETTE["accent"])
    color.setAlpha(45)
    painter.fillRect(QRectF(x - slot / 2, top, slot, bottom - top), color)
    painter.setPen(QPen(QColor(PALETTE["accent"]), 1.5))
    painter.drawRect(QRectF(x - slot / 2, top, slot, bottom - top))


def draw_measure(
    chart,
    painter: QPainter,
    price_rect: QRectF,
    z_rect: QRectF | None,
    low: float,
    high: float,
) -> None:
    """Измерительная линейка (СКМ + перетаскивание, резерв — Shift + ЛКМ)."""
    from app.tools.oi_regime.chart.tooltip import _fmt_duration, _fmt_num

    start = chart._measure_start
    end = chart._measure_end
    if start is None or end is None:
        return
    x1, x2 = sorted((start.x(), end.x()))
    y1, y2 = sorted((start.y(), end.y()))
    rect = QRectF(x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1)).intersected(price_rect)
    if rect.width() <= 1 or rect.height() <= 1:
        return
    fill = QColor(PALETTE["accent"])
    fill.setAlpha(26)
    painter.fillRect(rect, fill)
    painter.setPen(QPen(QColor(PALETTE["accent"]), 1, Qt.PenStyle.DashLine))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRect(rect)

    slot = chart._slot_width(price_rect)
    bars = max(1, int(round(abs(end.x() - start.x()) / max(1.0, slot))))
    step_ms = chart._bundle.step_ms if chart._bundle is not None else 3_600_000
    price_start = low + (
        (price_rect.bottom() - start.y()) / max(1.0, price_rect.height())
    ) * (high - low)
    price_end = low + (
        (price_rect.bottom() - end.y()) / max(1.0, price_rect.height())
    ) * (high - low)
    delta = price_end - price_start
    pct = delta / price_start * 100.0 if price_start else 0.0
    atr = chart._bundle.current_atr14 if chart._bundle is not None else None
    atr_suffix = ""
    if atr is not None and math.isfinite(atr) and atr > 0:
        atr_suffix = f" · {abs(delta) / atr:.2f} ATR"
    text = (
        f"{pct:+.2f}% · {_fmt_num(delta, 2)} · "
        f"{bars} бар · {_fmt_duration(bars * step_ms)}{atr_suffix}"
    )
    painter.setFont(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
    metrics = QFontMetrics(painter.font())
    width = metrics.horizontalAdvance(text) + 14
    badge_x = min(
        max(price_rect.left() + 2, rect.center().x() - width / 2),
        price_rect.right() - width,
    )
    badge_y = max(price_rect.top() + 2, rect.top() - 20)
    badge = QRectF(badge_x, badge_y, width, 17)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(PALETTE["text"]))
    painter.drawRoundedRect(badge, 4, 4)
    painter.setPen(QColor("#F8FAFC"))
    painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def draw_crosshair(
    chart,
    painter: QPainter,
    price_rect: QRectF,
    z_rect: QRectF | None,
    low: float,
    high: float,
) -> None:
    index = chart._hover_index
    if index is None or not (0 <= index < len(chart._bars)):
        return
    pos = chart._hover_pos
    if pos is None:
        return
    bar = chart._bars[index]
    x = chart._x_for_index(index, price_rect)
    bottom = z_rect.bottom() if z_rect is not None else price_rect.bottom()
    painter.setPen(QPen(QColor(PALETTE["text_muted"]), 1, Qt.PenStyle.DashLine))
    painter.drawLine(QPointF(x, price_rect.top()), QPointF(x, bottom))

    y = pos.y()
    if price_rect.top() <= y <= price_rect.bottom():
        painter.drawLine(QPointF(price_rect.left(), y), QPointF(price_rect.right(), y))
        ratio = (price_rect.bottom() - y) / max(1.0, price_rect.height())
        price = low + ratio * (high - low)
        tag = QRectF(price_rect.right() + 2, y - 8, 68, 16)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PALETTE["text"]))
        painter.drawRoundedRect(tag, 3, 3)
        painter.setPen(QColor("#F8FAFC"))
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        painter.drawText(
            tag,
            Qt.AlignmentFlag.AlignCenter,
            _fmt_price(price, (high - low) / 5),
        )

    time_text = chart._format_datetime(bar.open_time_ms)
    width = 132
    tag = QRectF(x - width / 2, bottom + 2, width, 16)
    tag.moveLeft(max(price_rect.left(), min(tag.left(), chart.width() - width - 2)))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(PALETTE["text"]))
    painter.drawRoundedRect(tag, 3, 3)
    painter.setPen(QColor("#F8FAFC"))
    painter.setFont(QFont(FONT_FAMILY_MONO, 8))
    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, time_text)
    painter.setBrush(Qt.BrushStyle.NoBrush)
