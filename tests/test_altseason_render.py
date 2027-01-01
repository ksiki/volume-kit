"""Тесты рендера Altseason: график в QImage (DPR 1.0/1.5), страница, таблица, config."""

from __future__ import annotations

import copy
import json
import os

import numpy as np
import pandas as pd
import pytest

from app.services.altseason.models import (
    AltseasonParams,
    AltseasonRaw,
    DerivSnapshot,
    UniverseCoin,
)

DAY_MS = 86_400_000
START = (1_700_000_000_000 // DAY_MS) * DAY_MS


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    created = False
    if app is None:
        app = QApplication([])
        created = True
    yield app
    if created:
        app.quit()


def _frame(closes: np.ndarray, qv: np.ndarray) -> pd.DataFrame:
    n = len(closes)
    idx = np.array([START + i * DAY_MS for i in range(n)], dtype=np.int64)
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "quote_volume": qv,
        },
        index=idx,
    )


def _make_bundle():
    from app.services.altseason.engine import build_altseason_bundle

    days = 130
    t = np.arange(days)
    btc_close = 30000.0 * np.exp(0.001 * t)
    rng = np.random.default_rng(7)
    spot = {"BTCUSDT": _frame(btc_close, np.full(days, 5e8))}
    fut = {"BTCUSDT": _frame(btc_close, np.full(days, 6e8))}
    universe = [
        UniverseCoin(
            symbol="BTCUSDT",
            base_asset="BTC",
            rank=0,
            tier="benchmark",
            market_cap_usd=1e12,
            quote_volume_24h_usd=5e8,
            has_spot=True,
            has_futures=True,
            rank_source="coingecko",
        )
    ]
    funding = {"BTCUSDT": 0.01}
    oi_usd = {"BTCUSDT": 1e9}
    specs = [
        ("ETH", "major", 0.0015),
        ("SOL", "major", 0.002),
        ("LINK", "major", 0.001),
        ("ARB", "mid", -0.0005),
        ("OP", "mid", 0.0008),
    ]
    for i, (base, tier, growth) in enumerate(specs, start=1):
        closes = 10.0 * np.exp(growth * t) * (1.0 + 0.01 * np.sin(t / 5.0 + i))
        qv = np.full(days, 1e8) * (1.0 + 0.1 * rng.random(days))
        frame = _frame(closes, qv)
        symbol = f"{base}USDT"
        spot[symbol] = frame
        fut[symbol] = frame
        universe.append(
            UniverseCoin(
                symbol=symbol,
                base_asset=base,
                rank=i,
                tier=tier,
                market_cap_usd=1e9,
                quote_volume_24h_usd=1e8,
                has_spot=True,
                has_futures=True,
                rank_source="coingecko",
            )
        )
        funding[symbol] = 0.0005 * i
        oi_usd[symbol] = 1e8 * i
    deriv = DerivSnapshot(
        funding_rate_pct=funding,
        mark_price={},
        open_interest={},
        open_interest_usd=oi_usd,
        fetched_at_ms=START + days * DAY_MS,
    )
    params = AltseasonParams(universe_size=5, window_days=90, volume_basis="both")
    raw = AltseasonRaw(
        params=params,
        universe=universe,
        spot_klines=spot,
        fut_klines=fut,
        deriv=deriv,
        macro=None,
        warnings=["Тестовое предупреждение"],
        fetched_at_ms=START + days * DAY_MS,
        cache_info={"source": "test"},
    )
    return build_altseason_bundle(raw, params)


def _make_config(tmp_path):
    from app.core.config import DEFAULT_CONFIG, ConfigService

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(copy.deepcopy(DEFAULT_CONFIG), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return ConfigService(path), path


def test_chart_renders_into_qimage(qapp) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    from app.tools.altseason.chart_widget import AltseasonChart

    bundle = _make_bundle()
    chart = AltseasonChart()
    chart.resize(960, 520)
    chart.set_bundle(bundle)
    assert chart.has_data

    for dpr in (1.0, 1.5):
        image = QImage(
            int(960 * dpr), int(520 * dpr), QImage.Format.Format_ARGB32_Premultiplied
        )
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.GlobalColor.white)
        chart.render(image)
        assert not image.isNull()
        assert image.width() >= 960


def test_chart_handles_empty_bundle(qapp) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    from app.tools.altseason.chart_widget import AltseasonChart

    chart = AltseasonChart()
    chart.resize(800, 400)
    chart.set_bundle(None)
    assert chart.has_data is False
    image = QImage(800, 400, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.white)
    chart.render(image)
    assert not image.isNull()


def test_page_apply_bundle_fills_kpi_and_table(qapp, tmp_path) -> None:
    from app.tools.altseason.page import AltseasonPage

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)

    assert page.current_params == bundle.params
    assert page._table.rowCount() == len(bundle.rows)
    assert "Score" not in page._kpi_score.text()  # значение — число
    assert "/100" in page._kpi_score.text() or "—" in page._kpi_score.text()
    assert page._kpi_breadth.text()
    assert page._kpi_volume.text()
    assert "Stablecoins: н/д" in page._kpi_macro.text()
    assert page._kpi_deriv.text()
    assert page._breakdown_lbl.isVisibleTo(page)


def test_page_search_and_quadrant_filters(qapp, tmp_path) -> None:
    from app.services.altseason.models import Quadrant
    from app.tools.altseason.page import AltseasonPage

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)
    total = len(bundle.rows)
    assert total > 0

    page._search_edit.setText("eth")
    qapp.processEvents()
    assert page._table.rowCount() == 1
    assert page._visible_rows[0].base_asset == "ETH"

    page._search_edit.setText("")
    page._set_quadrant_filter(Quadrant.LEADER)
    expected_leaders = [r for r in bundle.rows if r.quadrant == Quadrant.LEADER]
    assert page._table.rowCount() == len(expected_leaders)

    page._set_quadrant_filter(None)
    assert page._table.rowCount() == total


def test_page_double_click_emits_symbol(qapp, tmp_path) -> None:
    from PySide6.QtCore import Qt

    from app.tools.altseason.page import COL_SYMBOL, AltseasonPage

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    received: list[str] = []
    page.symbol_requested.connect(received.append)
    page.apply_bundle(bundle)
    page._on_cell_double_clicked(0, 0)
    first_item = page._table.item(0, COL_SYMBOL)
    expected = str(first_item.data(Qt.ItemDataRole.UserRole))
    assert received == [expected]


def test_page_combo_change_emits_params_and_saves_state(
    qapp, tmp_path
) -> None:
    from app.tools.altseason.page import AltseasonPage

    config, config_path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    received: list[AltseasonParams] = []
    page.params_changed.connect(received.append)

    # Меняем универсум через комбо (индекс 75 -> data 75? найдём по data)
    index = page._universe_combo.findData(100)
    assert index >= 0
    page._universe_combo.setCurrentIndex(index)
    assert received
    assert received[-1].universe_size == 100
    assert page.current_params.universe_size == 100

    # Сохранение состояния (дебаунс-таймер дергаем вручную)
    page._save_state()
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["ALTSEASON_UNIVERSE_SIZE"] == 100
    assert config.current.altseason_universe_size == 100
    assert on_disk["SYMBOL"] == "BTCUSDT"


def test_page_initial_sort_indicator_matches_order(qapp, tmp_path) -> None:
    from PySide6.QtCore import Qt

    from app.tools.altseason.page import COL_RET_30D_BTC, AltseasonPage

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)
    header = page._table.horizontalHeader()
    assert header.sortIndicatorSection() == COL_RET_30D_BTC
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder

    values: list[float] = []
    for row_index in range(page._table.rowCount()):
        item = page._table.item(row_index, COL_RET_30D_BTC)
        assert item is not None
        sort_value = getattr(item, "_sort_value", None)
        if sort_value is not None:
            values.append(float(sort_value))
    assert values == sorted(values, reverse=True)

    # Пользовательская сортировка сохраняется между обновлениями таблицы
    page._user_sorted = True
    page._table.sortItems(0, Qt.SortOrder.AscendingOrder)
    header.setSortIndicator(0, Qt.SortOrder.AscendingOrder)
    page._refresh_table()
    assert header.sortIndicatorSection() == 0
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    # Последняя колонка растягивается: справа нет пустого поля
    assert header.stretchLastSection() is True


def test_defensive_rotation_rendered_in_kpi_and_tooltip(qapp, tmp_path) -> None:
    from app.services.altseason.models import REGIME_LABELS, Regime
    from app.tools.altseason.page import AltseasonPage

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    bundle.regime = Regime.DEFENSIVE_ROTATION
    bundle.regime_label = REGIME_LABELS[Regime.DEFENSIVE_ROTATION]
    bundle.series.regime_series[-1] = Regime.DEFENSIVE_ROTATION.value
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)
    assert "Защитная ротация (BTC падает)" in page._kpi_regime.text()

    chart = page.chart
    html = chart._tooltip_html(len(bundle.series.dates_ms) - 1)
    assert "Защитная ротация (BTC падает)" in html


def test_legend_button_opens_single_reused_dialog(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QLabel

    from app.tools.altseason.legend import AltseasonLegendDialog
    from app.tools.altseason.page import AltseasonPage

    config, _path = _make_config(tmp_path)
    page = AltseasonPage(AltseasonParams(), config=config)

    button = page._legend_btn
    assert button.text() == "? Легенда"
    assert button.objectName() == "SecondaryBtn"
    assert button.toolTip().strip()

    button.click()
    dialog = page._legend_dialog
    assert isinstance(dialog, AltseasonLegendDialog)
    assert dialog.isModal() is False
    assert dialog.isVisible()

    tabs = dialog._tabs
    assert tabs.count() == 4
    titles = [tabs.tabText(i) for i in range(tabs.count())]
    assert titles == [
        "Как читать (30 сек)",
        "Карточки и настройки",
        "Графики",
        "Таблица монет",
    ]
    for index in range(tabs.count()):
        tab_widget = tabs.widget(index)
        texts = [
            lbl.text().strip()
            for lbl in tab_widget.findChildren(QLabel)
            if lbl.text().strip()
        ]
        assert texts, f"вкладка без текста: {titles[index]}"
        assert len(" ".join(texts)) > 200
    # На вкладках присутствуют ключевые метрики и новые режимы
    quick_text = " ".join(
        lbl.text() for lbl in tabs.widget(0).findChildren(QLabel)
    )
    assert "Защитная ротация (BTC падает)" in quick_text
    cards_text = " ".join(
        lbl.text() for lbl in tabs.widget(1).findChildren(QLabel)
    )
    assert "Spread APR" in cards_text
    assert "Stablecoins 30D" in cards_text
    table_text = " ".join(
        lbl.text() for lbl in tabs.widget(3).findChildren(QLabel)
    )
    assert "Набирает силу" in table_text
    assert "CVD &amp; OI Flow" in table_text

    # Повторный клик переиспользует тот же экземпляр диалога
    button.click()
    assert page._legend_dialog is dialog

    # Очистка страницы закрывает открытую легенду
    page.stop_timers()
    assert not dialog.isVisible()


def test_tooltips_present_for_toolbar_kpi_headers(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QWidget

    from app.tools.altseason.legend import (
        KPI_TOOLTIPS,
        TABLE_HEADER_TOOLTIPS,
        TOOLBAR_TOOLTIPS,
    )
    from app.tools.altseason.page import AltseasonPage

    assert set(TOOLBAR_TOOLTIPS) == {"universe", "window", "basis"}
    assert all(text.strip() for text in TOOLBAR_TOOLTIPS.values())
    assert set(KPI_TOOLTIPS) == {"score", "breadth", "volume", "macro", "deriv"}
    assert all(text.strip() for text in KPI_TOOLTIPS.values())
    assert all(text.strip() for text in TABLE_HEADER_TOOLTIPS.values())

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)

    assert page._universe_combo.toolTip() == TOOLBAR_TOOLTIPS["universe"]
    assert page._window_combo.toolTip() == TOOLBAR_TOOLTIPS["window"]
    assert page._basis_combo.toolTip() == TOOLBAR_TOOLTIPS["basis"]

    assert set(page._kpi_cards) == set(KPI_TOOLTIPS)
    for key, tooltip in KPI_TOOLTIPS.items():
        card = page._kpi_cards[key]
        assert card.toolTip() == tooltip
        # Дочерние подписи карточки не показывают пустой/чужой тултип
        for child in card.findChildren(QWidget):
            if child.toolTip():
                assert child.toolTip() == tooltip

    table = page._table
    for column in range(table.columnCount()):
        item = table.horizontalHeaderItem(column)
        assert item is not None
        assert item.text() in TABLE_HEADER_TOOLTIPS
        assert item.toolTip().strip()

    # Подсказки заголовков сохраняются после повторного обновления таблицы
    page.apply_bundle(_make_bundle())
    for column in range(table.columnCount()):
        item = table.horizontalHeaderItem(column)
        assert item is not None
        assert item.toolTip() == TABLE_HEADER_TOOLTIPS[item.text()]


def _visible_tooltip_label():
    """Находит показанный внутренний QTipLabel (Qt6 отдаёт его как QLabel)."""
    from PySide6.QtWidgets import QApplication, QLabel

    app = QApplication.instance()
    assert app is not None
    for _ in range(5):
        app.processEvents()
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QLabel) and widget.isVisible():
                return widget
    return None


def _image_luminance_stats(image) -> dict[str, float]:
    """Количество уникальных цветов и диапазон яркости пикселей QImage."""
    from PySide6.QtGui import QImage

    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = rgba.width(), rgba.height()
    stride = rgba.bytesPerLine()
    raw = np.frombuffer(rgba.constBits(), dtype=np.uint8, count=stride * height)
    pixels = raw.reshape(height, stride)[:, : width * 4].reshape(height, width, 4)
    rgb = pixels[:, :, :3].astype(np.int32)
    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    packed = (rgb[:, :, 0] << 16) | (rgb[:, :, 1] << 8) | rgb[:, :, 2]
    return {
        "unique": float(len(np.unique(packed))),
        "min": float(luma.min()),
        "max": float(luma.max()),
    }


def test_light_appearance_tooltip_palette_contrast(qapp) -> None:
    """QPalette тултипа совпадает с тёмным QSS (иначе текст сливается с фоном)."""
    from PySide6.QtGui import QPalette

    from app.bootstrap import _apply_light_appearance

    previous = qapp.palette()
    try:
        _apply_light_appearance(qapp)
        palette = qapp.palette()
        base = palette.color(QPalette.ColorRole.ToolTipBase)
        text = palette.color(QPalette.ColorRole.ToolTipText)
        assert base.name().upper() == "#0F172A"
        assert text.name().upper() == "#F8FAFC"

        def _luma(color) -> float:
            return (
                0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()
            )

        # Текст должен быть резко светлее фона (не «тёмный на тёмном»)
        assert _luma(text) - _luma(base) > 150.0
    finally:
        qapp.setPalette(previous)


def test_all_tooltips_are_compact_plain_text() -> None:
    """Тултипы — чистый компактный текст без HTML и длинных строк."""
    from app.tools.altseason.legend import (
        KPI_TOOLTIPS,
        TABLE_HEADER_TOOLTIPS,
        TOOLBAR_TOOLTIPS,
        TOOLTIP_LINE_WIDTH,
    )

    tooltips = [
        *TOOLBAR_TOOLTIPS.values(),
        *KPI_TOOLTIPS.values(),
        *TABLE_HEADER_TOOLTIPS.values(),
    ]
    assert tooltips
    for text in tooltips:
        assert text.strip()
        assert max(len(line) for line in text.splitlines()) <= TOOLTIP_LINE_WIDTH
        for tag in ("<div", "<span", "<b>", "<br", "<p"):
            assert tag not in text


def test_all_tooltips_render_with_visible_contrast(qapp) -> None:
    """Реальный QTipLabel рисуется в QImage с контрастным текстом на фоне."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QToolTip

    from app.bootstrap import _apply_light_appearance
    from app.tools.altseason.legend import (
        KPI_TOOLTIPS,
        TABLE_HEADER_TOOLTIPS,
        TOOLBAR_TOOLTIPS,
    )
    from app.ui.theme import APP_STYLESHEET

    tooltips = {
        **{f"toolbar:{key}": text for key, text in TOOLBAR_TOOLTIPS.items()},
        **{f"kpi:{key}": text for key, text in KPI_TOOLTIPS.items()},
        **{f"table:{key}": text for key, text in TABLE_HEADER_TOOLTIPS.items()},
    }
    previous_stylesheet = qapp.styleSheet()
    previous_palette = qapp.palette()
    try:
        _apply_light_appearance(qapp)
        qapp.setStyleSheet(APP_STYLESHEET)
        for _ in range(5):
            qapp.processEvents()
        for name, text in tooltips.items():
            label = None
            for _attempt in range(3):
                QToolTip.showText(QPoint(40, 40), text)
                label = _visible_tooltip_label()
                if label is not None:
                    break
            assert label is not None, f"QTipLabel не показан для {name}"
            assert label.width() <= 640, f"тултип слишком широкий: {name}"
            image = QImage(label.size(), QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.white)
            label.render(image)
            stats = _image_luminance_stats(image)
            # Фон тёмный (#0F172A), текст светлый (#F8FAFC), есть антиалиасинг
            assert stats["min"] <= 60.0, f"нет тёмного фона: {name}"
            assert stats["max"] >= 180.0, f"текст не виден (нет светлых пикселей): {name}"
            assert stats["unique"] >= 4.0, f"плашка однотонная: {name}"
            QToolTip.hideText()
            qapp.processEvents()
    finally:
        QToolTip.hideText()
        qapp.processEvents()
        qapp.setStyleSheet(previous_stylesheet)
        qapp.setPalette(previous_palette)


def _tooltip_targets(page) -> list[tuple[str, str, object]]:
    """Все виджеты страницы с тултипом: KPI-карточки, их QLabel, тулбар, шапка."""
    from PySide6.QtWidgets import QLabel

    targets: list[tuple[str, str, object]] = []
    for key, card in page._kpi_cards.items():
        targets.append((f"kpi-card:{key}", card.toolTip(), card))
        for index, child in enumerate(card.findChildren(QLabel)):
            if child.toolTip():
                targets.append((f"kpi-label:{key}:{index}", child.toolTip(), child))
    for name, widget in (
        ("toolbar-universe", page._universe_combo),
        ("toolbar-window", page._window_combo),
        ("toolbar-basis", page._basis_combo),
        ("toolbar-refresh", page._refresh_btn),
        ("toolbar-legend", page._legend_btn),
    ):
        targets.append((name, widget.toolTip(), widget))
    toolbar = page._universe_combo.parentWidget()
    for label in toolbar.findChildren(QLabel):
        if label.toolTip():
            targets.append((f"toolbar-label:{label.text()}", label.toolTip(), label))
    header = page._table.horizontalHeader()
    for column in range(page._table.columnCount()):
        item = page._table.horizontalHeaderItem(column)
        assert item is not None
        # Qt показывает тултип ячейки от viewport() шапки
        targets.append((f"table-header:{item.text()}", item.toolTip(), header.viewport()))
    return targets


def test_parented_tooltips_render_with_visible_contrast(qapp, tmp_path) -> None:
    """QTipLabel с родителем-w (реальный виджет) не наследует тёмный `color`.

    На Windows Qt6 создаёт QTipLabel как потомка виджета под курсором, поэтому
    любой нескоупленный inline-setStyleSheet с `color:` на этом виджете (или
    селектор-потомок в APP_STYLESHEET) перекрывает QToolTip и делает текст
    невидимым на тёмном фоне.
    """
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QToolTip

    from app.bootstrap import _apply_light_appearance
    from app.tools.altseason.page import AltseasonPage
    from app.ui.theme import APP_STYLESHEET

    config, _path = _make_config(tmp_path)
    bundle = _make_bundle()
    page = AltseasonPage(bundle.params, config=config)
    page.apply_bundle(bundle)
    page.resize(1280, 720)
    page.show()
    qapp.processEvents()

    targets = _tooltip_targets(page)
    assert len([t for t in targets if t[0].startswith("kpi-card:")]) == 5
    assert [t for t in targets if t[0].startswith("kpi-label:")]
    assert len([t for t in targets if t[0].startswith("table-header:")]) == 14
    assert len([t for t in targets if t[0].startswith("toolbar-")]) >= 6

    previous_stylesheet = qapp.styleSheet()
    previous_palette = qapp.palette()
    try:
        _apply_light_appearance(qapp)
        qapp.setStyleSheet(APP_STYLESHEET)
        qapp.processEvents()
        for name, text, widget in targets:
            assert text.strip(), f"пустой тултип: {name}"
            label = None
            for _attempt in range(3):
                QToolTip.showText(QPoint(40, 40), text, widget)
                label = _visible_tooltip_label()
                if label is not None:
                    break
            assert label is not None, f"QTipLabel не показан для {name}"
            image = QImage(label.size(), QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.white)
            label.render(image)
            stats = _image_luminance_stats(image)
            # Фон тёмный (#0F172A), текст светлый (#F8FAFC): текст обязан быть виден
            assert stats["min"] <= 60.0, f"нет тёмного фона: {name}"
            assert stats["max"] >= 180.0, (
                f"текст сливается с фоном для {name}: luma={stats}"
            )
            assert stats["unique"] >= 4.0, f"плашка однотонная: {name}"
            QToolTip.hideText()
            qapp.processEvents()
    finally:
        QToolTip.hideText()
        qapp.processEvents()
        page.stop_timers()
        page.close()
        qapp.setStyleSheet(previous_stylesheet)
        qapp.setPalette(previous_palette)


def test_page_status_methods(qapp, tmp_path) -> None:
    from app.tools.altseason.page import AltseasonPage

    config, _path = _make_config(tmp_path)
    page = AltseasonPage(AltseasonParams(), config=config)
    page.set_loading("Загрузка...")
    assert page.status_state == "loading"
    page.set_error("boom")
    assert page.status_state == "error"
    page.set_status_text("Готово", "ok")
    assert page.status_state == "ok"
    page.stop_timers()
    page.set_page_visible(False)
