"""Offscreen проверка вёрстки OI Regime: тулбар, тег LIVE, лента и легенда."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
)

from app.services.oi_regime.models import AnomalyEvent, RegimeParams
from app.tools.oi_regime.legend_dialog import OIRegimeLegendDialog
from app.tools.oi_regime.page import OIRegimePage
from app.ui.theme import FONT_FAMILY_MONO


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _check_toolbar(page: OIRegimePage, width: int) -> None:
    page.resize(width, 700)
    qapp = QApplication.instance()
    qapp.processEvents()
    toolbar = page.findChild(QFrame, "OiToolbar")
    assert toolbar is not None
    widgets = []
    for cls in (QLabel, QCheckBox, QPushButton, QDoubleSpinBox, QSpinBox):
        widgets.extend(toolbar.findChildren(cls))
    for widget in widgets:
        if not widget.isVisible():
            continue
        origin = widget.mapTo(toolbar, QPoint(0, 0))
        assert origin.x() >= -1, f"{widget.text()!r} вылезает влево на {origin.x()}"
        right = origin.x() + widget.width()
        assert right <= toolbar.width() + 1, (
            f"на ширине {width}px обрезан {widget.text()!r}: "
            f"right={right} > toolbar={toolbar.width()}"
        )
        if isinstance(widget, (QLabel, QCheckBox, QDoubleSpinBox, QSpinBox)):
            hint = widget.minimumSizeHint().width()
            assert widget.width() + 1 >= hint, (
                f"на ширине {width}px сжат {widget.text()!r}: "
                f"width={widget.width()} < minimumSizeHint={hint}"
            )
        else:
            text_w = widget.fontMetrics().horizontalAdvance(widget.text())
            assert widget.width() + 1 >= text_w, (
                f"на ширине {width}px не влезает текст кнопки {widget.text()!r}: "
                f"width={widget.width()} < text={text_w}"
            )


def _center_y(widget, toolbar: QFrame) -> float:
    origin = widget.mapTo(toolbar, QPoint(0, 0))
    return origin.y() + widget.height() / 2.0


def _check_two_rows(page: OIRegimePage, width: int) -> None:
    """Тулбар занимает ровно 2 строки: бейджи ATR/Архив на 1-й, спиннеры на 2-й."""
    page.resize(width, 700)
    qapp = QApplication.instance()
    qapp.processEvents()
    toolbar = page.findChild(QFrame, "OiToolbar")
    assert toolbar is not None
    row1_widgets = (
        page._tf_buttons["1h"],
        page._auto_btn,
        page._atr_lbl,
        page._archive_lbl,
        page._status_lbl,
        page._live_cb,
        page._refresh_btn,
        page._reset_btn,
    )
    row2_widgets = (
        page._abs_cb,
        page._weak_cb,
        page._closes_cb,
        page._z_cb,
        page._layers_btn,
        page._stats_btn,
        page._legend_btn,
        page._feed_cb,
        page._toi_spin,
        page._tdelta_spin,
        page._window_spin,
        page._depth_spin,
    )
    row1_y = [_center_y(widget, toolbar) for widget in row1_widgets]
    row2_y = [_center_y(widget, toolbar) for widget in row2_widgets]
    assert max(row1_y) - min(row1_y) <= 3.0, f"1-я строка разъехалась: {row1_y}"
    assert max(row2_y) - min(row2_y) <= 3.0, f"2-я строка разъехалась: {row2_y}"
    assert min(row2_y) > max(row1_y), "параметры должны быть на 2-й строке"
    # Параметры стоят справа от фильтров и кнопок (после addStretch).
    legend_x = page._legend_btn.mapTo(toolbar, QPoint(0, 0)).x()
    assert page._toi_spin.mapTo(toolbar, QPoint(0, 0)).x() > legend_x
    archive_right = (
        page._archive_lbl.mapTo(toolbar, QPoint(0, 0)).x() + page._archive_lbl.width()
    )
    status_x = page._status_lbl.mapTo(toolbar, QPoint(0, 0)).x()
    assert status_x - archive_right >= 4, "у бейджа «Архив» нет правого отступа"
    # Никаких контролов ниже второй строки (3-й строки тулбара нет).
    assert toolbar.height() <= 90, f"тулбар разросся на 3-ю строку: {toolbar.height()}px"


def test_toolbar_has_no_clipping_at_1366_and_1920(qapp) -> None:
    page = OIRegimePage(RegimeParams(), 60)
    page.show()
    qapp.processEvents()
    # Ширина рабочей области: 1366 - сайдбар 236; 1920 - сайдбар 236
    for width in (1130, 1684):
        _check_toolbar(page, width)
        _check_two_rows(page, width)
    # Компактные подписи фильтров и бейдж архива
    texts = {cb.text() for cb in page.findChildren(QCheckBox)}
    assert "Без Спота" in texts
    assert "Без закрытий (−)" in texts
    assert "Лента" in texts
    assert page._archive_lbl.text().startswith("Архив:")
    # Правая ось цены шире старого фиксированного отступа
    metrics = QFontMetrics(QFont(FONT_FAMILY_MONO, 8, QFont.Weight.Bold))
    live_w = metrics.horizontalAdvance("LIVE 999,999.99") + 10.0
    assert page.chart._right_axis_px() >= live_w
    page.close()
    page.deleteLater()


def test_feed_card_metrics_wrap_without_clipping(qapp) -> None:
    page = OIRegimePage(RegimeParams(), 60)
    page.resize(1130, 700)
    page.show()
    event = AnomalyEvent(
        bar_index=0,
        open_time_ms=1_700_000_000_000,
        timeframe="1h",
        regime_key="LONG_BUILD",
        regime_label="Покупатель набирает позицию",
        marker="▲ L+",
        color="#10B981",
        z_doi=4.1,
        z_fut_delta=-11.7,
        z_spot_delta=None,
        fut_delta=1234.5,
        spot_delta=55.0,
        delta_oi_total=100.0,
        spot_status="SYNC",
        is_absorption=True,
        absorption_reason="тест",
        is_live=False,
        delta_oi_pct=-0.15,
        dominant_exchange="bybit",
        dominant_share=0.72,
        is_single_exchange_led=True,
        is_standalone_absorption=False,
    )
    page.feed.set_events([event], total_count=1)
    qapp.processEvents()
    assert len(page.feed._cards) == 1
    card = page.feed._cards[0]
    strength_labels = [
        label
        for label in card.findChildren(QLabel)
        if label.objectName() == "OiFeedStrength"
    ]
    assert len(strength_labels) == 1
    label = strength_labels[0]
    assert "OI +4.1σ" in label.text()
    assert "Δ -11.7σ" in label.text()
    assert "ΔOI -0.15%" in label.text()
    assert label.wordWrap() is True
    origin = label.mapTo(card, QPoint(0, 0))
    assert origin.x() >= 0
    assert origin.x() + label.width() <= card.width() + 1
    # Высота достаточна для отрисовки текста (включая перенос)
    assert label.height() >= label.fontMetrics().lineSpacing()
    page.close()
    page.deleteLater()


def test_legend_dialog_reflects_current_features(qapp) -> None:
    dialog = OIRegimeLegendDialog()
    dialog.show()
    qapp.processEvents()
    assert dialog._tabs.count() == 4
    texts: list[str] = []
    for label in dialog.findChildren(QLabel):
        texts.append(label.text())
    for table in dialog.findChildren(QTableWidget):
        for row in range(table.rowCount()):
            for col in range(table.columnCount()):
                item = table.item(row, col)
                if item is not None:
                    texts.append(item.text())
    joined = "\n".join(texts)
    for expected in (
        "Поголщ" if False else "Поглощение",
        "Набор",
        "Фон аномалий",
        "слабый / средний / выкл",
        "Авто",
        "200…3000",
        "Watchlist",
        "SQLite",
        "Режимы",
        "Зона Ловушки",
        "М-бар +",
        "Подтипы",
        "Expectancy",
        "1R = ATR(14)",
        "N < 25",
        "Экспорт CSV",
    ):
        assert expected in joined, f"в легенде нет текста: {expected}"
    dialog.close()
    dialog.deleteLater()
