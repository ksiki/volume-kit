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
