"""Подграфик Z-score (до трёх дорожек) без наложения подписей осей."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen

from app.ui.theme import FONT_FAMILY_MONO, PALETTE

Z_Y_MAX_FLOOR = 4.5
Z_Y_MAX_CEIL = 6.0
Z_Y_MAX_FACTOR = 2.2
Z_BAR_LOW_POSITIVE = "#A5B4FC"
Z_BAR_LOW_NEGATIVE = "#93C5FD"
Z_BAR_HIGH_POSITIVE = "#059669"
Z_BAR_HIGH_NEGATIVE = "#DC2626"
Z_BAR_SPOT = "#D97706"
Z_THRESHOLD_COLOR = "#94A3B8"

_Z_LABEL_MIN_GAP = 11.0


def z_soft_cap(threshold: float) -> float:
    """Визуальный предел шкалы Y для подграфика Z-score."""
    return min(Z_Y_MAX_CEIL, max(Z_Y_MAX_FLOOR, float(threshold) * Z_Y_MAX_FACTOR))


def draw_zscore(chart, painter: QPainter, rect: QRectF, first: int, last: int) -> None:
    painter.fillRect(rect, QColor(PALETTE["surface_alt"]))
    painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1))
    painter.drawRect(rect)

    show_spot = chart._show_spot_z and chart._spot_track_available
    track_count = 3 if show_spot else 2
    gap = 6.0
    track_h = (rect.height() - gap * (track_count - 1)) / track_count
    tracks: list[tuple[QRectF, float, str, str]] = [
        (
            QRectF(rect.left(), rect.top(), rect.width(), track_h),
            chart._threshold_oi,
            "Z ΔOI",
            "doi",
        ),
        (
            QRectF(rect.left(), rect.top() + track_h + gap, rect.width(), track_h),
            chart._threshold_delta,
            "Z FutΔ",
            "fut",
        ),
    ]
    if show_spot:
        spot_threshold = (
            chart._params.spot_sync_min_z if chart._params is not None else 1.0
        )
        tracks.append(
            (
                QRectF(
                    rect.left(),
                    rect.top() + 2 * (track_h + gap),
                    rect.width(),
                    track_h,
                ),
                spot_threshold,
                "Z SpotΔ",
                "spot",
            )
        )
    slot = chart._slot_width(rect)
    bar_w = max(2.0, min(9.0, slot * 0.62))

    for track, threshold, label, key in tracks:
        y_max = z_soft_cap(threshold)
        zero_y = track.center().y()
        half = max(6.0, track.height() / 2.0 - 4.0)

        painter.setFont(QFont(FONT_FAMILY_MONO, 8))
        painter.setPen(QColor(PALETTE["text_secondary"]))
        painter.drawText(
            QRectF(track.left() + 4, track.top() + 1, 110, 14),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            label,
        )

        painter.setPen(QPen(QColor(PALETTE["border_strong"]), 1))
        painter.drawLine(QPointF(track.left(), zero_y), QPointF(track.right(), zero_y))

        upper_y = zero_y - (threshold / y_max) * half
        lower_y = zero_y + (threshold / y_max) * half
        painter.setPen(QPen(QColor(Z_THRESHOLD_COLOR), 1, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(track.left(), upper_y), QPointF(track.right(), upper_y))
        painter.drawLine(QPointF(track.left(), lower_y), QPointF(track.right(), lower_y))

        painter.setFont(QFont(FONT_FAMILY_MONO, 7))
        painter.setPen(QColor(PALETTE["text_muted"]))
        labels = [
            (upper_y, f"+{threshold:.1f}"),
            (zero_y, "0"),
            (lower_y, f"-{threshold:.1f}"),
        ]
        last_label_y: float | None = None
        for label_y, text in sorted(labels, key=lambda item: item[0]):
            # Держим подпись внутри дорожки, чтобы она не залезала на соседнюю.
            clamped_y = max(track.top() + 7.0, min(label_y, track.bottom() - 7.0))
            if last_label_y is not None and clamped_y - last_label_y < _Z_LABEL_MIN_GAP:
                continue
            painter.drawText(
                QRectF(track.right() + 4, clamped_y - 7, 64, 14),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                text,
            )
            last_label_y = clamped_y

        for index in range(first, last + 1):
            bar = chart._bars[index]
            if key == "doi":
                value = bar.z_doi
            elif key == "fut":
                value = bar.z_fut_delta
            else:
                value = bar.z_spot_delta
            if value is None or not math.isfinite(value):
                continue
            x = chart._x_for_index(index, rect)
            breaking = abs(value) >= threshold
            clamped = max(-y_max, min(y_max, value))
            y = zero_y - (clamped / y_max) * half
            if key == "spot":
                color = QColor(Z_BAR_SPOT)
                color.setAlpha(235 if breaking else 160)
            elif breaking:
                color = QColor(Z_BAR_HIGH_POSITIVE if value >= 0 else Z_BAR_HIGH_NEGATIVE)
                color.setAlpha(238)
            else:
                color = QColor(Z_BAR_LOW_POSITIVE if value >= 0 else Z_BAR_LOW_NEGATIVE)
                color.setAlpha(175)
            painter.fillRect(
                QRectF(x - bar_w / 2, min(y, zero_y), bar_w, max(1.5, abs(y - zero_y))),
                color,
            )
            if abs(value) > y_max:
                painter.setBrush(color)
                painter.setPen(QPen(QColor("#FFFFFF"), 1.2))
                painter.drawEllipse(QPointF(x, y), 3.0, 3.0)
                painter.setBrush(Qt.BrushStyle.NoBrush)
