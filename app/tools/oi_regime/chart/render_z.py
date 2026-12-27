"""Подграфик Z-score (до трёх дорожек) без наложения подписей осей."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen

from app.tools.oi_regime.chart import lod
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
    visible_count = last - first + 1
    use_lod = lod.should_use_lod(visible_count, rect.width())
    view_start, _ = chart._view_start_end()
    series = getattr(chart, "_lod_series", None)
    lod_buckets: dict[str, list] = {}
    if use_lod:
        bin_width = lod.lod_bin_width(visible_count, rect.width())
        np_series = getattr(chart, "_lod_np", None)
        if np_series:
            attr_list = ["z_doi", "z_fut"]
            keys = ["doi", "fut"]
            if show_spot:
                attr_list.append("z_spot")
                keys.append("spot")
            computed = lod.bucket_z_series_np(
                [np_series[name] for name in attr_list],
                first,
                last,
                rect.left(),
                rect.width(),
                view_start,
                slot,
                bin_width,
            )
            for key_name, buckets in zip(keys, computed):
                lod_buckets[key_name] = buckets
        elif series:
            attr_list = ["z_doi", "z_fut"]
            keys = ["doi", "fut"]
            if show_spot:
                attr_list.append("z_spot")
                keys.append("spot")
            computed = lod.bucket_z_series(
                [series[name] for name in attr_list],
                first,
                last,
                rect.left(),
                rect.width(),
                view_start,
                slot,
                bin_width,
            )
            for key_name, buckets in zip(keys, computed):
                lod_buckets[key_name] = buckets
        else:
            for key_name, attr in (
                ("doi", "z_doi"),
                ("fut", "z_fut_delta"),
                ("spot", "z_spot_delta"),
            ):
                if key_name == "spot" and not show_spot:
                    continue
                lod_buckets[key_name] = lod.bucket_z_extremes(
                    chart._bars,
                    first,
                    last,
                    attr,
                    rect.left(),
                    rect.width(),
                    view_start,
                    slot,
                    bin_width,
                )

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

        # ---- Столбцы дорожки: LOD-бакетирование и батчинг по цветам ----
        bars = chart._bars

        if key == "spot":
            positive_breaking = QColor(Z_BAR_SPOT)
            positive_breaking.setAlpha(235)
            positive_normal = QColor(Z_BAR_SPOT)
            positive_normal.setAlpha(160)
            negative_breaking = positive_breaking
            negative_normal = positive_normal
        else:
            pos_break = QColor(Z_BAR_HIGH_POSITIVE)
            pos_break.setAlpha(238)
            neg_break = QColor(Z_BAR_HIGH_NEGATIVE)
            neg_break.setAlpha(238)
            pos_norm = QColor(Z_BAR_LOW_POSITIVE)
            pos_norm.setAlpha(175)
            neg_norm = QColor(Z_BAR_LOW_NEGATIVE)
            neg_norm.setAlpha(175)
            positive_breaking, negative_breaking = pos_break, neg_break
            positive_normal, negative_normal = pos_norm, neg_norm

        rect_groups: dict[str, list[QRectF]] = {
            "pos_break": [],
            "neg_break": [],
            "pos_norm": [],
            "neg_norm": [],
        }
        over_caps: list[tuple[float, float, QColor]] = []
        x_scale = rect.width() / max(1.0, float(chart._visible_count))
        x_limit_lod = max(1.0, min(9.0, float(bin_width) * 0.9)) if use_lod else bar_w

        def _append_value(x: float, value: float, width: float) -> None:
            breaking = abs(value) >= threshold
            clamped = value
            if clamped > y_max:
                clamped = y_max
            elif clamped < -y_max:
                clamped = -y_max
            y = zero_y - (clamped / y_max) * half
            if key == "spot":
                color = positive_breaking if breaking else positive_normal
                bucket_key = "pos_break" if breaking else "pos_norm"
            elif breaking:
                color = positive_breaking if value >= 0 else negative_breaking
                bucket_key = "pos_break" if value >= 0 else "neg_break"
            else:
                color = positive_normal if value >= 0 else negative_normal
                bucket_key = "pos_norm" if value >= 0 else "neg_norm"
            bottom_y = y if y < zero_y else zero_y
            height_y = (zero_y - y) if y < zero_y else (y - zero_y)
            if height_y < 1.5:
                height_y = 1.5
            rect_groups[bucket_key].append(
                QRectF(x - width / 2.0, bottom_y, width, height_y)
            )
            if abs(value) > y_max:
                over_caps.append((x, y, color))

        if use_lod:
            for bucket in lod_buckets.get(key, []):
                _append_value(bucket.x, bucket.value, x_limit_lod)
        else:
            for index in range(first, last + 1):
                bar = bars[index]
                if key == "doi":
                    value = bar.z_doi
                elif key == "fut":
                    value = bar.z_fut_delta
                else:
                    value = bar.z_spot_delta
                if value is None or not math.isfinite(value):
                    continue
                _append_value(
                    chart._x_for_index(index, rect), float(value), bar_w
                )

        brush_for = {
            "pos_break": positive_breaking,
            "neg_break": negative_breaking,
            "pos_norm": positive_normal,
            "neg_norm": negative_normal,
        }
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(Qt.PenStyle.NoPen)
        for bucket_key, rects in rect_groups.items():
            if not rects:
                continue
            painter.setBrush(brush_for[bucket_key])
            painter.drawRects(rects)
        painter.restore()
        cap_pen = QPen(QColor("#FFFFFF"), 1.2)
        painter.setPen(cap_pen)
        for x, y, color in over_caps:
            painter.setBrush(color)
            painter.drawEllipse(QPointF(x, y), 3.0, 3.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
