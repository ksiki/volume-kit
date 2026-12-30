"""Тесты персистентности рисунков CVD & OI Flow и Undo/Redo."""

from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from app.tools.cvd_oi_flow.drawing_storage import (
    STORAGE_VERSION,
    DrawingsRepository,
    drawings_from_dict,
    drawings_to_dict,
)
from app.tools.cvd_oi_flow.drawings import (
    DrawingScope,
    DrawingSet,
    HLine,
    TrendLine,
    VLine,
    scope_for_panel,
)
from tests.test_cvd_oi_flow_stage4 import (
    _bundle,
    _click,
    _key,
    _mouse,
    _point,
)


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


def _sample_set() -> DrawingSet:
    return DrawingSet(
        hlines=[
            HLine(
                id="h1",
                panel_key="price",
                value=61234.5,
                color="#F59E0B",
                scope=scope_for_panel("price", timeframe="1h"),
            ),
            HLine(
                id="h2",
                panel_key="oi",
                value=1.25e9,
                color="#22C55E",
                scope=scope_for_panel(
                    "oi", timeframe="15m", oi_mode="delta", oi_show_exchanges=True
                ),
            ),
        ],
        trendlines=[
            TrendLine(
                id="t1",
                panel_key="spot_cvd",
                t1_ms=1_700_000_000_000,
                v1=-1.5e7,
                t2_ms=1_700_003_600_000,
                v2=2.5e7,
                color="#38BDF8",
                scope=scope_for_panel("spot_cvd", timeframe="4h", cvd_mode="window"),
            )
        ],
        vlines=[VLine(id="v1", t_ms=1_700_001_800_000, color="#EF4444")],
    )


# ==================== СЕРИАЛИЗАЦИЯ ====================


def test_serialization_roundtrip_preserves_coordinates_and_scope() -> None:
    original = _sample_set()
    payload = drawings_to_dict(original)
    assert "selected_id" not in payload
    restored = drawings_from_dict(payload)
    assert [item.id for item in restored.hlines] == ["h1", "h2"]
    assert restored.hlines[0].value == pytest.approx(61234.5)
    assert restored.hlines[0].scope == DrawingScope()
    scope_oi = restored.hlines[1].scope
    assert scope_oi.timeframe == "15m"
    assert scope_oi.oi_mode == "delta"
    assert scope_oi.oi_show_exchanges is True
    assert restored.trendlines[0].t1_ms == 1_700_000_000_000
    assert restored.trendlines[0].v1 == pytest.approx(-1.5e7)
    assert restored.trendlines[0].v2 == pytest.approx(2.5e7)
    assert restored.trendlines[0].scope.cvd_mode == "window"
    assert restored.vlines[0].t_ms == 1_700_001_800_000
    assert restored.vlines[0].color == "#EF4444"
    assert restored.selected_id is None


def test_from_dict_skips_invalid_entries() -> None:
    raw = {
        "hlines": [
            {"id": "ok", "panel_key": "price", "value": 10.0, "color": "#fff"},
            {"id": "bad_nan", "panel_key": "price", "value": float("nan")},
            {"id": "", "panel_key": "price", "value": 1.0},
            {"panel_key": "price", "value": 1.0},
            "garbage",
        ],
        "trendlines": [
            {"id": "t", "panel_key": "price", "t1_ms": 1, "v1": 2, "t2_ms": 3, "v2": "x"},
            {"id": "t2", "panel_key": "price", "t1_ms": "10", "v1": 1.5, "t2_ms": 20, "v2": 2.5},
        ],
        "vlines": [{"id": "v", "t_ms": True}, {"id": "v2", "t_ms": 123}],
    }
    restored = drawings_from_dict(raw)
    assert [item.id for item in restored.hlines] == ["ok"]
    assert [item.id for item in restored.trendlines] == ["t2"]
    assert restored.trendlines[0].t1_ms == 10
    assert [item.id for item in restored.vlines] == ["v2"]
    assert drawings_from_dict("not a dict").count() == 0


# ==================== РЕПОЗИТОРИЙ ====================


def test_repository_persists_per_symbol_and_deletes_only_one(tmp_path) -> None:
    path = tmp_path / "drawings.json"
    repo = DrawingsRepository(path)
    repo.save_symbol("btcusdt", _sample_set())
    repo.save_symbol("ETHUSDT", DrawingSet(vlines=[VLine(id="ev", t_ms=777)]))

    reloaded = DrawingsRepository(path)
    btc = reloaded.load_symbol("BTCUSDT")
    eth = reloaded.load_symbol("ETHUSDT")
    assert btc is not None and btc.count() == 4
    assert eth is not None and eth.count() == 1
    assert reloaded.load_symbol("SOLUSDT") is None

    reloaded.delete_symbol("BTCUSDT")
    assert reloaded.load_symbol("BTCUSDT") is None
    still_eth = reloaded.load_symbol("ETHUSDT")
    assert still_eth is not None and still_eth.vlines[0].t_ms == 777

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == STORAGE_VERSION
    assert "BTCUSDT" not in data["symbols"]
    assert "ETHUSDT" in data["symbols"]


def test_repository_tolerates_corrupt_and_unsupported_files(tmp_path) -> None:
    path = tmp_path / "drawings.json"
    repo = DrawingsRepository(path)

    path.write_text("{broken json", encoding="utf-8")
    assert repo.load_symbol("BTCUSDT") is None
    # Запись после повреждённого файла не падает и восстанавливает файл.
    repo.save_symbol(
        "BTCUSDT",
        DrawingSet(hlines=[HLine(id="h", panel_key="price", value=1.0)]),
    )
    loaded = repo.load_symbol("BTCUSDT")
    assert loaded is not None and loaded.count() == 1

    path.write_text(json.dumps({"version": 999, "symbols": {}}), encoding="utf-8")
    assert repo.load_symbol("BTCUSDT") is None

    path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert repo.load_symbol("BTCUSDT") is None


# ==================== ГРАФИК ====================


def _make_storage_chart(tmp_path, bundle, symbol: str | None = None):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    repo = DrawingsRepository(tmp_path / "drawings.json")
    chart = CvdOiFlowChart(drawing_storage=repo)
    chart.resize(1000, 800)
    if symbol is not None:
        bundle = replace(bundle, symbol=symbol)
    chart.set_bundle(bundle, reset_view=True)
    chart.grab()
    return chart, repo, bundle


def test_chart_restores_drawings_after_restart(qapp, tmp_path) -> None:
    chart, repo, _bundle_obj = _make_storage_chart(tmp_path, _bundle(300))
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.4, 0.5))
    chart.set_tool_mode("vline")
    _click(chart, _point(chart, "price", 0.6, 0.5))
    chart.set_tool_mode("trend")
    _click(chart, _point(chart, "price", 0.3, 0.4))
    _click(chart, _point(chart, "price", 0.6, 0.6))
    assert chart.drawing_count == 3
    saved_value = chart._drawings.hlines[0].value
    saved_trend = (
        chart._drawings.trendlines[0].t1_ms,
        chart._drawings.trendlines[0].v2,
    )
    assert repo.load_symbol("BTCUSDT").count() == 3

    # «Перезапуск»: новый график + новый репозиторий на том же файле.
    restarted, _repo2, _bundle2 = _make_storage_chart(tmp_path, _bundle(300))
    assert restarted.drawing_count == 3
    assert restarted._drawings.hlines[0].value == pytest.approx(saved_value)
    assert (
        restarted._drawings.trendlines[0].t1_ms,
        restarted._drawings.trendlines[0].v2,
    ) == saved_trend
    restarted.grab()


def test_symbol_switch_keeps_separate_saved_sets(qapp, tmp_path) -> None:
    chart, repo, bundle_btc = _make_storage_chart(
        tmp_path, _bundle(300), symbol="BTCUSDT"
    )
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    assert chart.drawing_count == 1

    eth_bundle = replace(bundle_btc, symbol="ETHUSDT")
    chart.set_bundle(eth_bundle, reset_view=True)
    assert chart.drawing_count == 0
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.3, 0.3))
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT") is not None
    assert repo.load_symbol("ETHUSDT") is not None

    # Возврат к BTC: снова видны только его фигуры.
    chart.set_bundle(bundle_btc, reset_view=True)
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT").count() == 1
    assert repo.load_symbol("ETHUSDT").count() == 1


def test_clear_drawings_deletes_only_current_symbol(qapp, tmp_path) -> None:
    chart, repo, bundle_btc = _make_storage_chart(
        tmp_path, _bundle(300), symbol="BTCUSDT"
    )
    eth_bundle = replace(bundle_btc, symbol="ETHUSDT")
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    chart.set_bundle(eth_bundle, reset_view=True)
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.4, 0.4))

    chart.set_bundle(bundle_btc, reset_view=True)
    chart.clear_drawings()
    assert chart.drawing_count == 0
    assert repo.load_symbol("BTCUSDT") is None
    eth = repo.load_symbol("ETHUSDT")
    assert eth is not None and eth.count() == 1



def test_undo_redo_syncs_with_storage(qapp, tmp_path) -> None:
    chart, repo, _bundle_obj = _make_storage_chart(tmp_path, _bundle(300))
    assert not chart.can_undo and not chart.can_redo

    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT").count() == 1

    assert chart.undo_drawings() is True
    assert chart.drawing_count == 0
    assert repo.load_symbol("BTCUSDT") is None
    assert chart.can_redo

    assert chart.redo_drawings() is True
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT").count() == 1
    assert not chart.can_redo

    # Undo после «Очистить» возвращает рисунки и в модель, и в хранилище.
    chart.clear_drawings()
    assert chart.drawing_count == 0
    assert repo.load_symbol("BTCUSDT") is None
    assert chart.undo_drawings() is True
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT").count() == 1


def test_keyboard_undo_redo(qapp, tmp_path) -> None:
    from PySide6.QtCore import Qt

    chart, repo, _bundle_obj = _make_storage_chart(tmp_path, _bundle(300))
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    _key(chart, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert chart.drawing_count == 0
    assert repo.load_symbol("BTCUSDT") is None
    _key(chart, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert chart.drawing_count == 0  # стек пуст — no-op
    _key(chart, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert chart.drawing_count == 1
    _key(chart, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    _key(
        chart,
        Qt.Key.Key_Z,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    assert chart.drawing_count == 1


def test_drag_persists_only_after_release(qapp, tmp_path) -> None:
    from PySide6.QtCore import Qt

    chart, repo, _bundle_obj = _make_storage_chart(tmp_path, _bundle(300))
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    before = repo.load_symbol("BTCUSDT").hlines[0].value
    assert chart.can_undo and not chart.can_redo

    start = _point(chart, "price", 0.5, 0.5)
    end = _point(chart, "price", 0.5, 0.4)
    _mouse(chart, "press", start)
    _mouse(chart, "move", end, modifiers=Qt.KeyboardModifier.NoModifier)
    # Во время перетаскивания в хранилище ничего не пишется.
    assert repo.load_symbol("BTCUSDT").hlines[0].value == pytest.approx(before)
    _mouse(chart, "release", end, modifiers=Qt.KeyboardModifier.NoModifier)
    after = repo.load_symbol("BTCUSDT").hlines[0].value
    assert after != pytest.approx(before)

    # Undo перетаскивания возвращает координату.
    assert chart.undo_drawings() is True
    assert repo.load_symbol("BTCUSDT").hlines[0].value == pytest.approx(before)


def test_selected_delete_persists_and_undo_restores(qapp, tmp_path) -> None:
    from PySide6.QtCore import Qt

    chart, repo, _bundle_obj = _make_storage_chart(tmp_path, _bundle(300))
    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    pos = _point(chart, "price", 0.5, 0.5)
    _mouse(chart, "press", pos)
    _mouse(chart, "release", pos)
    assert chart._drawings.selected_id is not None
    _key(chart, Qt.Key.Key_Delete)
    assert chart.drawing_count == 0
    assert repo.load_symbol("BTCUSDT") is None
    assert chart.undo_drawings() is True
    assert chart.drawing_count == 1
    assert repo.load_symbol("BTCUSDT").count() == 1




def test_page_wires_undo_redo_buttons(qapp) -> None:
    from app.services.cvd_oi_flow.models import DashboardParams
    from app.tools.cvd_oi_flow.page import CvdOiFlowPage

    params = DashboardParams(timeframe="1h", history_bars=300, visible_bars=100)
    page = CvdOiFlowPage(params, 60, config=None)
    # Без config (тесты) хранилище отключено.
    assert page._drawing_storage is None
    page.resize(1100, 760)
    page.layout().activate()
    page.chart.resize(1100, 650)
    page.apply_bundle(_bundle(300))
    chart = page.chart
    chart.grab()
    assert not page._undo_btn.isEnabled()
    assert not page._redo_btn.isEnabled()

    chart.set_tool_mode("hline")
    _click(chart, _point(chart, "price", 0.5, 0.5))
    assert page._undo_btn.isEnabled()
    assert not page._redo_btn.isEnabled()

    page._undo_btn.click()
    assert chart.drawing_count == 0
    assert not page._undo_btn.isEnabled()
    assert page._redo_btn.isEnabled()

    page._redo_btn.click()
    assert chart.drawing_count == 1
    assert page._undo_btn.isEnabled()
    assert not page._redo_btn.isEnabled()
    page.deleteLater()


def test_two_charts_on_same_repository_restore_independently(qapp, tmp_path) -> None:
    # Два графика на одном хранилище не делят in-memory DrawingStore.
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    repo = DrawingsRepository(tmp_path / "drawings.json")
    repo.save_symbol(
        "BTCUSDT",
        DrawingSet(hlines=[HLine(id="h", panel_key="price", value=42.0)]),
    )
    bundle = _bundle(120)
    first = CvdOiFlowChart(drawing_storage=repo)
    second = CvdOiFlowChart(drawing_storage=repo)
    for chart in (first, second):
        chart.resize(900, 700)
        chart.set_bundle(bundle, reset_view=True)
        assert chart.drawing_count == 1
        assert chart._drawings.hlines[0].value == pytest.approx(42.0)
