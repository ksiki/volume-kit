"""Кэш предсозданных QColor/QPen/QBrush/QFont/QFontMetrics для CVD & OI Flow.

Объекты в кэше считаются неизменяемыми: никогда не мутировать их на месте
(например, ``setAlpha``), для полупрозрачных цветов использовать :func:`with_alpha`.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPen

from app.tools.cvd_oi_flow.labels import (
    EXCHANGE_COLORS,
    FUNDING_NEGATIVE,
    FUNDING_POSITIVE,
    FUT_CVD_COLOR,
    OI_AGGREGATE_COLOR,
    SPOT_CVD_COLOR,
)
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

ZERO_COLOR = "#94A3B8"
UTC_MARK_COLOR = "#CBD5E1"


def with_alpha(color: str | QColor, alpha: int) -> QColor:
    """Возвращает НОВЫЙ QColor с заданной альфой (не мутирует исходный)."""
    base = QColor(color)
    base.setAlpha(int(alpha))
    return base


def theme_token() -> tuple:
    return (
        tuple(sorted(PALETTE.items()))
        + (FONT_FAMILY_UI, FONT_FAMILY_MONO, ZERO_COLOR, UTC_MARK_COLOR)
    )


class PaintStyles:
    """Предсозданные кисти/перья/шрифты, переиспользуемые между paintEvent."""

    TEXT_WIDTH_CACHE_MAX = 512

    def __init__(self) -> None:
        self._colors: dict[str, QColor] = {}
        self._fills: dict[tuple[str, int], QColor] = {}
        self._pens: dict[tuple[str, float, Qt.PenStyle], QPen] = {}
        self._text_widths: dict[tuple[str, str], int] = {}

        self.surface_color = self.qcolor(PALETTE["surface"])
        self.text_color = self.qcolor(PALETTE["text"])
        self.text_secondary_color = self.qcolor(PALETTE["text_secondary"])
        self.text_muted_color = self.qcolor(PALETTE["text_muted"])
        self.tag_text_color = self.qcolor("#F8FAFC")

        self.no_pen = QPen(Qt.PenStyle.NoPen)
        self.no_brush = QBrush(Qt.BrushStyle.NoBrush)
        self.tag_brush = QBrush(self.qcolor(PALETTE["text"]))

        self.zone_fill = self.fill(PALETTE["text_muted"], 16)
        self.hist_up_fill = self.fill(PALETTE["ok"], 205)
        self.hist_down_fill = self.fill(PALETTE["err"], 205)
        # Полупрозрачные бары ΔOI / Bar Delta (фон под линией панели).
        self.hist_soft_up_fill = self.fill(PALETTE["ok"], 85)
        self.hist_soft_down_fill = self.fill(PALETTE["err"], 85)
        self.candle_up_fill = self.fill(PALETTE["ok"], 230)
        self.candle_down_fill = self.fill(PALETTE["err"], 230)

        self.grid_pen = self.pen(PALETTE["border"], 1.0)
        self.frame_pen = self.pen(PALETTE["border_strong"], 1.0)
        self.axis_grid_pen = self.pen(
            PALETTE["border"], 1.0, Qt.PenStyle.DotLine
        )
        self.zone_border_pen = self.pen(
            PALETTE["border_strong"], 1.0, Qt.PenStyle.DashLine
        )
        self.zero_pen = self.pen(ZERO_COLOR, 1.0, Qt.PenStyle.DashLine)
        self.utc_pen = self.pen(UTC_MARK_COLOR, 1.0, Qt.PenStyle.DashLine)
        self.crosshair_pen = self.pen(ZERO_COLOR, 1.0, Qt.PenStyle.DashLine)
        self.band_baseline_pen = self.pen(ZERO_COLOR, 1.0, Qt.PenStyle.DotLine)
        self.partial_pen = QPen(with_alpha(ZERO_COLOR, 150), 1.0, Qt.PenStyle.DashLine)

        self.candle_up_pen = self.pen(PALETTE["ok"], 1.0)
        self.candle_down_pen = self.pen(PALETTE["err"], 1.0)
        self.price_line_pen = self.pen(PALETTE["accent"], 1.6)

        self.fund_pos_pen = self.pen(FUNDING_POSITIVE, 1.6)
        self.fund_neg_pen = self.pen(FUNDING_NEGATIVE, 1.6)
        # Приглушённые тонкие вертикальные коннекторы на переходах ставки
        self.fund_transition_pen = QPen(with_alpha(ZERO_COLOR, 110), 0.9)
        self.fund_pos_brush = QBrush(self.qcolor(FUNDING_POSITIVE))
        self.fund_neg_brush = QBrush(self.qcolor(FUNDING_NEGATIVE))

        # Фоны компактных пилюль инлайн-заголовков / бейджей / ручного масштаба
        self.header_pill_fill = self.fill(PALETTE["surface"], 215)
        self.header_pill_pen = QPen(with_alpha(PALETTE["border"], 150), 1.0)
        self.manual_pill_fill = self.fill(PALETTE["surface"], 190)
        self.jump_fill = self.fill(PALETTE["accent"], 215)
        self.last_tag_fill = QBrush(self.qcolor(PALETTE["accent"]))

        self.mono8 = QFont(FONT_FAMILY_MONO, 8)
        self.mono8_bold = QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold)
        self.mono7 = QFont(FONT_FAMILY_MONO, 7)
        self.mono7_bold = QFont(FONT_FAMILY_MONO, 7, QFont.Weight.Bold)
        self.ui8 = QFont(FONT_FAMILY_UI, 8)
        self.ui10 = QFont(FONT_FAMILY_UI, 10)
        self.ui11 = QFont(FONT_FAMILY_UI, 11)
        self.metrics_mono8 = QFontMetrics(self.mono8)
        self.metrics_mono8_bold = QFontMetrics(self.mono8_bold)
        self.metrics_mono7 = QFontMetrics(self.mono7)
        self.metrics_mono7_bold = QFontMetrics(self.mono7_bold)

        # Прогрев кэша для цветов Stage 3.
        self.qcolor(PALETTE["warn"])
        self.qcolor(PALETTE["accent"])

        # Прогрев кэша для рисунков Stage 4 (см. drawings.DEFAULT_DRAW_COLOR / MEASURE_COLOR).
        self.qcolor("#F59E0B")
        self.qcolor("#38BDF8")
        self.fill("#F59E0B", 230)
        self.fill("#38BDF8", 20)
        self.fill("#38BDF8", 36)
        self.pen("#F59E0B", 1.4)
        self.pen("#F59E0B", 1.8)
        self.pen("#38BDF8", 1.0)

        # Прогрев кэша для штатных линий/цветов.
        self.pen(OI_AGGREGATE_COLOR, 1.7)
        self.pen(OI_AGGREGATE_COLOR, 2.0)
        self.pen(SPOT_CVD_COLOR, 1.65)
        self.pen(FUT_CVD_COLOR, 1.65)
        for color in EXCHANGE_COLORS.values():
            self.pen(color, 1.25)
            self.pen(color, 1.1)

    def qcolor(self, color: str) -> QColor:
        cached = self._colors.get(color)
        if cached is None:
            cached = QColor(color)
            self._colors[color] = cached
        return cached

    def fill(self, color: str, alpha: int) -> QColor:
        key = (color, int(alpha))
        cached = self._fills.get(key)
        if cached is None:
            cached = with_alpha(color, alpha)
            self._fills[key] = cached
        return cached

    def pen(
        self,
        color: str,
        width: float,
        style: Qt.PenStyle = Qt.PenStyle.SolidLine,
    ) -> QPen:
        key = (color, float(width), style)
        cached = self._pens.get(key)
        if cached is None:
            cached = QPen(self.qcolor(color), float(width), style)
            self._pens[key] = cached
        return cached

    def text_width(self, fm_key: str, fm: QFontMetrics, text: str) -> float:
        """Ограниченный кэш ``QFontMetrics.horizontalAdvance`` (max 512 записей)."""
        key = (fm_key, text)
        value = self._text_widths.get(key)
        if value is None:
            if len(self._text_widths) >= self.TEXT_WIDTH_CACHE_MAX:
                self._text_widths.clear()
            value = int(fm.horizontalAdvance(text))
            self._text_widths[key] = value
        return float(value)


def build_styles() -> PaintStyles:
    return PaintStyles()
