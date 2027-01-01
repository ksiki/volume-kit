"""Многопанельный интерактивный график Altseason Detector на чистом QPainter.

Панели:
1. Composite Score (0..100) + ASI 90D + ASI 30D (зоны >=75 / <=25).
2. Clean BTC Volume Share 7D: Spot vs Futures + 60D rolling baseline.
3. Rotation Cascade: ETH/BTC, Top-10/BTC, Mid-Cap/BTC (индексы = 100) + BTC USD.
"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from app.services.altseason.models import REGIME_LABELS, AltseasonBundle, Regime
from app.tools.altseason.format import (
    fmt_date_ms,
    fmt_date_short_ms,
    fmt_pct,
    fmt_score,
    fmt_usd_compact,
)
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

MARGIN_LEFT = 58.0
MARGIN_RIGHT = 16.0
MARGIN_TOP = 10.0
MARGIN_BOTTOM = 24.0
PANEL_GAP = 14.0
PANEL_WEIGHTS = (0.38, 0.28, 0.34)


def _rolling_mean(
    values: np.ndarray, window: int = 60, min_periods: int = 20
) -> np.ndarray:
    """Скользящее среднее с NaN-устойчивостью (без pandas)."""
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return out
    for i in range(n):
        lo = max(0, i - window + 1)
        chunk = values[lo : i + 1]
        mask = np.isfinite(chunk)
        count = int(mask.sum())
        if count >= min_periods:
            out[i] = float(chunk[mask].mean())
    return out


def _blend(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    fa = np.isfinite(a)
    fb = np.isfinite(b)
    out = np.full(len(a), np.nan, dtype=np.float64)
    both = fa & fb
    out[both] = (a[both] + b[both]) / 2.0
    out[fa & ~fb] = a[fa & ~fb]
    out[~fa & fb] = b[~fa & fb]
    return out


class AltseasonChart(QWidget):
    """Трёхпанельный график альтсезона с crosshair и hover-тултипом."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bundle: AltseasonBundle | None = None
        self._hover_index: int | None = None
        self._hover_pos: QPointF | None = None
        self.setMouseTracking(True)
        self.setMinimumSize(640, 360)

        self._tooltip = QFrame(self)
        self._tooltip.setObjectName("OiChartTooltip")
        self._tooltip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        tooltip_lay = QVBoxLayout(self._tooltip)
        tooltip_lay.setContentsMargins(10, 8, 10, 8)
        self._tooltip_label = QLabel("")
        # Скоупленный стиль: нескоупленный color утёк бы в QTipLabel,
        # создаваемый Qt6 как потомок виджета под курсором.
        self._tooltip_label.setObjectName("AltChartTooltipLabel")
        self._tooltip_label.setTextFormat(Qt.TextFormat.RichText)
        self._tooltip_label.setWordWrap(True)
        self._tooltip_label.setMaximumWidth(360)
        self._tooltip_label.setStyleSheet(
            f"QLabel#AltChartTooltipLabel {{ color: #F8FAFC;"
            f" font-family: '{FONT_FAMILY_MONO}', Consolas, monospace;"
            " font-size: 11.5px; background: transparent; }"
        )
        tooltip_lay.addWidget(self._tooltip_label)
        self._tooltip.hide()

    # -------------------- ДАННЫЕ --------------------

    def set_bundle(self, bundle: AltseasonBundle | None) -> None:
        self._bundle = bundle
        self._hover_index = None
        self._hide_tooltip()
        self.update()

    def clear(self) -> None:
        self.set_bundle(None)

    @property
    def has_data(self) -> bool:
        if self._bundle is None:
            return False
        return len(self._bundle.series.dates_ms) >= 2

    # -------------------- ГЕОМЕТРИЯ --------------------

    def _panel_rects(self) -> list[QRectF]:
        width = float(self.width())
        height = float(self.height())
        plot_left = MARGIN_LEFT
        plot_width = max(10.0, width - MARGIN_LEFT - MARGIN_RIGHT)
        available = max(30.0, height - MARGIN_TOP - MARGIN_BOTTOM - PANEL_GAP * 2)
        rects: list[QRectF] = []
        y = MARGIN_TOP
        for weight in PANEL_WEIGHTS:
            panel_h = available * weight
            rects.append(QRectF(plot_left, y, plot_width, panel_h))
            y += panel_h + PANEL_GAP
        return rects

    def _count(self) -> int:
        if self._bundle is None:
            return 0
        return len(self._bundle.series.dates_ms)

    @staticmethod
    def _x_at(index: int, rect: QRectF, count: int) -> float:
        if count <= 1:
            return rect.left()
        return rect.left() + rect.width() * (index / (count - 1))

    @staticmethod
    def _index_at(x: float, rect: QRectF, count: int) -> int | None:
        if count <= 0 or rect.width() <= 0:
            return None
        ratio = (x - rect.left()) / rect.width()
        if ratio < -0.02 or ratio > 1.02:
            return None
        index = round(ratio * (count - 1))
        return max(0, min(count - 1, index))

    # -------------------- РИСОВАНИЕ --------------------

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor(PALETTE["surface"]))
        if not self.has_data:
            self._paint_placeholder(painter)
            return
        self._paint_panels(painter)
        self._paint_crosshair(painter)

    def _paint_placeholder(self, painter: QPainter) -> None:
        painter.setPen(QColor(PALETTE["text_muted"]))
        painter.setFont(QFont(FONT_FAMILY_UI, 10))
        painter.drawText(
            self.rect(),
            Qt.AlignmentFlag.AlignCenter,
            "Нет данных — нажмите «Обновить»",
        )

    def _paint_panels(self, painter: QPainter) -> None:
        bundle = self._bundle
        if bundle is None:
            return
        rects = self._panel_rects()
        self._paint_panel_score(painter, rects[0], bundle)
        self._paint_panel_volume(painter, rects[1], bundle)
        self._paint_panel_cascade(painter, rects[2], bundle)
        self._paint_dates(painter, rects[2], bundle.series.dates_ms)

    def _draw_frame(self, painter: QPainter, rect: QRectF) -> None:
        painter.setPen(QPen(QColor(PALETTE["border"]), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 6.0, 6.0)

    def _draw_title(
        self,
        painter: QPainter,
        rect: QRectF,
        title: str,
        legend: list[tuple[str, str]],
    ) -> None:
        font = QFont(FONT_FAMILY_UI, 9)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(PALETTE["text_secondary"]))
        painter.drawText(
            QRectF(rect.left() + 8, rect.top() + 2, rect.width() * 0.45, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            title,
        )
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        metrics = painter.fontMetrics()
        x = rect.right() - 8
        for label, color in reversed(legend):
            width = metrics.horizontalAdvance(label)
            x -= width
            painter.setPen(QColor(color))
            painter.drawText(
                QRectF(x, rect.top() + 2, width + 2, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
            x -= 14

    def _draw_grid(
        self,
        painter: QPainter,
        rect: QRectF,
        y_min: float,
        y_max: float,
        ticks: list[float],
        fmt: str = "{:.0f}",
    ) -> None:
        inner = self._inner_rect(rect)
        if y_max <= y_min:
            y_max = y_min + 1.0
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        muted = QColor(PALETTE["text_muted"])
        for tick in ticks:
            if tick < y_min - 1e-9 or tick > y_max + 1e-9:
                continue
            ratio = (tick - y_min) / (y_max - y_min)
            y = inner.bottom() - ratio * inner.height()
            painter.setPen(QPen(QColor(PALETTE["border"]), 1.0, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.setPen(muted)
            painter.drawText(
                QRectF(0, y - 7, rect.left() - 6, 14),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                fmt.format(tick),
            )

    @staticmethod
    def _inner_rect(rect: QRectF) -> QRectF:
        return rect.adjusted(1.0, 18.0, -1.0, -2.0)

    def _y_for(
        self, value: float, rect: QRectF, y_min: float, y_max: float
    ) -> float:
        inner = self._inner_rect(rect)
        if y_max <= y_min:
            y_max = y_min + 1.0
        ratio = (value - y_min) / (y_max - y_min)
        ratio = min(1.0, max(0.0, ratio))
        return inner.bottom() - ratio * inner.height()

    def _draw_line(
        self,
        painter: QPainter,
        rect: QRectF,
        values: np.ndarray,
        color: str,
        y_min: float,
        y_max: float,
        *,
        width: float = 1.6,
        dashed: bool = False,
    ) -> None:
        count = len(values)
        if count < 2:
            return
        pen = QPen(QColor(color), width)
        if dashed:
            pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        prev: QPointF | None = None
        for i in range(count):
            value = float(values[i])
            if not np.isfinite(value):
                prev = None
                continue
            x = self._x_at(i, rect, count)
            y = self._y_for(value, rect, y_min, y_max)
            point = QPointF(x, y)
            if prev is not None:
                painter.drawLine(prev, point)
            prev = point

    # -------------------- ПАНЕЛЬ 1: SCORE --------------------

    def _paint_panel_score(
        self, painter: QPainter, rect: QRectF, bundle: AltseasonBundle
    ) -> None:
        series = bundle.series
        self._draw_frame(painter, rect)
        self._draw_title(
            painter,
            rect,
            "Altseason Score · ASI 90D / 30D",
            [
                ("Score", PALETTE["accent"]),
                ("ASI90", PALETTE["ok"]),
                ("ASI30", PALETTE["spot"]),
            ],
        )
        inner = self._inner_rect(rect)
        # Зоны >=75 (альтсезон) и <=25 (BTC-сезон)
        y75 = self._y_for(75.0, rect, 0.0, 100.0)
        y25 = self._y_for(25.0, rect, 0.0, 100.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ECFDF5"))
        painter.drawRect(QRectF(inner.left(), inner.top(), inner.width(), y75 - inner.top()))
        painter.setBrush(QColor("#FEF2F2"))
        painter.drawRect(QRectF(inner.left(), y25, inner.width(), inner.bottom() - y25))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        self._draw_grid(painter, rect, 0.0, 100.0, [0.0, 25.0, 50.0, 75.0, 100.0])
        self._draw_line(
            painter, rect, series.asi_90d, PALETTE["ok"], 0.0, 100.0, width=1.4
        )
        self._draw_line(
            painter, rect, series.asi_30d, PALETTE["spot"], 0.0, 100.0, width=1.4
        )
        self._draw_line(
            painter,
            rect,
            series.composite,
            PALETTE["accent"],
            0.0,
            100.0,
            width=2.1,
        )

    # -------------------- ПАНЕЛЬ 2: VOLUME SHARE --------------------

    def _paint_panel_volume(
        self, painter: QPainter, rect: QRectF, bundle: AltseasonBundle
    ) -> None:
        series = bundle.series
        self._draw_frame(painter, rect)
        self._draw_title(
            painter,
            rect,
            "Clean BTC Volume Share 7D",
            [
                ("Spot", PALETTE["spot"]),
                ("Futures", PALETTE["fut"]),
                ("Base 60D", PALETTE["text_muted"]),
            ],
        )
        spot = np.asarray(series.btc_vol_share_spot_7d, dtype=np.float64)
        fut = np.asarray(series.btc_vol_share_fut_7d, dtype=np.float64)
        basis = str(bundle.params.volume_basis or "both").lower()
        if basis == "spot":
            active = spot
        elif basis == "fut":
            active = fut
        else:
            active = _blend(spot, fut)
        baseline = _rolling_mean(active, 60, 20)
        self._draw_grid(
            painter, rect, 0.0, 100.0, [0.0, 25.0, 50.0, 75.0, 100.0]
        )
        self._draw_line(painter, rect, baseline, PALETTE["text_muted"], 0.0, 100.0,
                        width=1.2, dashed=True)
        self._draw_line(painter, rect, spot, PALETTE["spot"], 0.0, 100.0, width=1.6)
        self._draw_line(painter, rect, fut, PALETTE["fut"], 0.0, 100.0, width=1.6)

    # -------------------- ПАНЕЛЬ 3: CASCADE --------------------

    def _paint_panel_cascade(
        self, painter: QPainter, rect: QRectF, bundle: AltseasonBundle
    ) -> None:
        series = bundle.series
        self._draw_frame(painter, rect)
        self._draw_title(
            painter,
            rect,
            "Rotation Cascade (индекс = 100)",
            [
                ("ETH/BTC", PALETTE["accent"]),
                ("Top-10", PALETTE["ok"]),
                ("Mid-Cap", PALETTE["spot"]),
                ("BTC", PALETTE["text_muted"]),
            ],
        )
        eth = np.asarray(series.eth_btc_index, dtype=np.float64)
        majors = np.asarray(series.majors_btc_index, dtype=np.float64)
        midcaps = np.asarray(series.midcaps_btc_index, dtype=np.float64)
        btc = np.asarray(series.btc_close, dtype=np.float64)
        btc_norm = np.full(len(btc), np.nan, dtype=np.float64)
        finite = np.isfinite(btc) & (btc > 0)
        if finite.any():
            base = float(btc[finite][0])
            if base > 0:
                btc_norm[finite] = btc[finite] / base * 100.0

        values: list[float] = []
        for arr in (eth, majors, midcaps, btc_norm):
            mask = np.isfinite(arr)
            if mask.any():
                values.extend([float(arr[mask].min()), float(arr[mask].max())])
        if values:
            y_min = min(values)
            y_max = max(values)
        else:
            y_min, y_max = 90.0, 110.0
        span = max(1e-6, y_max - y_min)
        y_min -= span * 0.05
        y_max += span * 0.05
        ticks = [round(y_min + (y_max - y_min) * k / 4.0, 0) for k in range(5)]
        self._draw_grid(painter, rect, y_min, y_max, ticks)
        y100 = self._y_for(100.0, rect, y_min, y_max)
        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1.0, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(rect.left(), y100), QPointF(rect.right(), y100))
        self._draw_line(
            painter, rect, btc_norm, PALETTE["text_muted"], y_min, y_max,
            width=1.1, dashed=True,
        )
        self._draw_line(painter, rect, midcaps, PALETTE["spot"], y_min, y_max, width=1.4)
        self._draw_line(painter, rect, majors, PALETTE["ok"], y_min, y_max, width=1.6)
        self._draw_line(painter, rect, eth, PALETTE["accent"], y_min, y_max, width=1.8)

    # -------------------- ОСЬ ДАТ --------------------

    def _paint_dates(
        self, painter: QPainter, rect: QRectF, dates_ms: np.ndarray
    ) -> None:
        count = len(dates_ms)
        if count == 0:
            return
        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        painter.setPen(QColor(PALETTE["text_muted"]))
        tick_count = 6
        seen: set[int] = set()
        for k in range(tick_count):
            index = round(k * (count - 1) / max(1, tick_count - 1))
            if index in seen:
                continue
            seen.add(index)
            x = self._x_at(index, rect, count)
            label = fmt_date_short_ms(dates_ms[index])
            painter.drawText(
                QRectF(x - 24, rect.bottom() + 3, 48, 14),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                label,
            )

    # -------------------- CROSSHAIR --------------------

    def _paint_crosshair(self, painter: QPainter) -> None:
        index = self._hover_index
        bundle = self._bundle
        if index is None or bundle is None:
            return
        count = self._count()
        if count <= 0 or index < 0 or index >= count:
            return
        rects = self._panel_rects()
        x = self._x_at(index, rects[0], count)
        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1.0))
        painter.drawLine(QPointF(x, rects[0].top()), QPointF(x, rects[-1].bottom()))
        series = bundle.series
        markers = [
            (rects[0], series.composite, 0.0, 100.0, PALETTE["accent"]),
            (rects[0], series.asi_90d, 0.0, 100.0, PALETTE["ok"]),
            (rects[1], series.btc_vol_share_spot_7d, 0.0, 100.0, PALETTE["spot"]),
            (rects[1], series.btc_vol_share_fut_7d, 0.0, 100.0, PALETTE["fut"]),
        ]
        for panel_rect, values, y_min, y_max, color in markers:
            if index < len(values):
                value = float(values[index])
                if not np.isfinite(value):
                    continue
                y = self._y_for(value, panel_rect, y_min, y_max)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color))
                painter.drawEllipse(QPointF(x, y), 3.0, 3.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    # -------------------- ТУЛТИП / МЫШЬ --------------------

    def _tooltip_html(self, index: int) -> str:
        bundle = self._bundle
        if bundle is None:
            return ""
        series = bundle.series
        if index < 0 or index >= len(series.dates_ms):
            return ""
        try:
            regime = Regime(series.regime_series[index])
            regime_label = REGIME_LABELS.get(regime, regime.value)
        except (ValueError, IndexError):
            regime_label = "—"

        def _val(values: np.ndarray) -> str:
            if index < len(values):
                return fmt_score(values[index])
            return "—"

        def _pct(values: np.ndarray) -> str:
            if index < len(values):
                return fmt_pct(values[index])
            return "—"

        btc = series.btc_close[index] if index < len(series.btc_close) else None
        return "<br>".join(
            [
                f"<b>{fmt_date_ms(series.dates_ms[index])}</b> · {regime_label}",
                (
                    f"Score: <b>{_val(series.composite)}</b> · "
                    f"ASI 90D: {_val(series.asi_90d)} · "
                    f"ASI 30D: {_val(series.asi_30d)}"
                ),
                (
                    f"BTC Vol Share 7D — Spot: {_val(series.btc_vol_share_spot_7d)}"
                    f" · Fut: {_val(series.btc_vol_share_fut_7d)}"
                ),
                (
                    f"ETH/BTC: {_val(series.eth_btc_index)} · "
                    f"Top-10: {_val(series.majors_btc_index)} · "
                    f"Mid-Cap: {_val(series.midcaps_btc_index)}"
                ),
                (
                    f"Median Alt/BTC 30D: {_pct(series.median_alt_btc_30d)} · "
                    f"BTC: {fmt_usd_compact(btc)}"
                ),
            ]
        )

    def _update_tooltip(self) -> None:
        index = self._hover_index
        if index is None or self._bundle is None:
            self._hide_tooltip()
            return
        html = self._tooltip_html(index)
        if not html:
            self._hide_tooltip()
            return
        self._tooltip_label.setText(html)
        self._tooltip.adjustSize()
        self._position_tooltip()
        self._tooltip.show()
        self._tooltip.raise_()

    def _position_tooltip(self) -> None:
        pos = self._hover_pos
        if pos is None or not self._tooltip.isVisible():
            return
        x = max(4, min(int(pos.x() + 14), self.width() - self._tooltip.width() - 4))
        y = max(4, min(int(pos.y() + 14), self.height() - self._tooltip.height() - 4))
        self._tooltip.move(x, y)

    def _hide_tooltip(self) -> None:
        self._hover_index = None
        if not self._tooltip.isHidden():
            self._tooltip.hide()

    def mouseMoveEvent(self, event) -> None:
        count = self._count()
        pos = event.position()
        rects = self._panel_rects()
        if count < 2 or pos.y() < rects[0].top() - 4 or pos.y() > rects[-1].bottom() + 4:
            self._hide_tooltip()
            self.update()
            super().mouseMoveEvent(event)
            return
        index = self._index_at(pos.x(), rects[0], count)
        if index is None:
            self._hide_tooltip()
            self.update()
            super().mouseMoveEvent(event)
            return
        self._hover_index = index
        self._hover_pos = pos
        self._update_tooltip()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hide_tooltip()
        self.update()
        super().leaveEvent(event)
