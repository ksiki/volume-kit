"""Тесты shutdown (потоки/HTTP/SQLite), статистики и UI-вёрстки OI Regime."""

from __future__ import annotations

import copy
import os
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QLabel, QPushButton

from app.core.config import DEFAULT_CONFIG, AppSettings, ConfigService
from app.core.http_client import close_all_http_sessions, create_http_session
from app.core.tools import AppEvents, CommandBus, ToolContext, shutdown_worker
from app.services.oi_regime.models import AnomalyEvent, CandleBar, RegimeParams
from app.services.oi_regime.setups import compute_setup_stats
from app.services.store import oi_store as oi_store_module
from app.services.store.oi_store import OiStore
from app.tools.oi_regime.legend_dialog import OIRegimeLegendDialog
from app.tools.oi_regime.page import OIRegimePage
from app.tools.oi_regime.stats_dialog import OutcomeStatsDialog
from app.tools.oi_regime.tool import OIRegimeTool


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ==================== SHUTDOWN: HTTP / SQLITE / WORKERS ====================


def test_close_all_http_sessions_closes_active_sessions() -> None:
    s1 = create_http_session()
    s2 = create_http_session()
    assert s1.closed is False and s2.closed is False
    assert close_all_http_sessions() >= 2
    assert s1.closed is True and s2.closed is True
    s3 = create_http_session()
    assert s3.closed is False
    s3.close()


def test_oi_store_close_and_singleton_shutdown(tmp_path, monkeypatch) -> None:
    import pandas as pd

    store = OiStore(tmp_path / "oi.sqlite")
    frame = pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "oi_binance_start": [900.0],
            "oi_binance_end": [950.0],
            "is_closed": [True],
        },
        index=pd.Index([1_000], name="open_time_ms"),
    )
    store.upsert_bars("BTCUSDT", "1h", frame)
    store.close()
    assert len(store.read_bars("BTCUSDT", "1h")) == 1

    monkeypatch.setattr(oi_store_module, "_default_store", store)
    oi_store_module.close_oi_store()
    assert oi_store_module._default_store is None



class _SlowWorker:
    """Заглушка воркера (интерфейс QThread), игнорирующая отмену."""

    def __init__(self, delay: float = 5.0, *, cooperative: bool = False) -> None:
        self._stop = threading.Event()
        self._delay = delay
        self._cooperative = cooperative
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.cancelled = False
        self.terminated = False
        self.deleted = False

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        self._stop.wait(self._delay)

    def isRunning(self) -> bool:  # noqa: N802
        return self._thread.is_alive()

    def cancel(self) -> None:
        self.cancelled = True
        if self._cooperative:
            self._stop.set()

    def wait(self, ms: int = 0) -> bool:  # noqa: N802
        end = time.monotonic() + max(0, ms) / 1000.0
        while time.monotonic() < end:
            if not self._thread.is_alive():
                return True
            time.sleep(0.01)
        return not self._thread.is_alive()

    def terminate(self) -> None:  # noqa: N802
        self.terminated = True
        self._stop.set()

    def deleteLater(self) -> None:  # noqa: N802
        self.deleted = True


def test_shutdown_worker_bounded_and_cooperative() -> None:
    uncooperative = _SlowWorker(delay=5.0)
    uncooperative.start()
    time.sleep(0.02)
    started = time.monotonic()
    forced = shutdown_worker(uncooperative, timeout=0.2, label="Test")
    elapsed = time.monotonic() - started
    assert forced is True
    assert uncooperative.cancelled and uncooperative.terminated
    assert uncooperative.deleted is True
    assert elapsed < 0.8, f"shutdown blocked for {elapsed:.2f}s"

    cooperative = _SlowWorker(delay=5.0, cooperative=True)
    cooperative.start()
    time.sleep(0.02)
    started = time.monotonic()
    forced = shutdown_worker(cooperative, timeout=0.5, label="TestCoop")
    assert forced is False
    assert time.monotonic() - started < 0.4
    assert cooperative.deleted is True


def test_oi_regime_tool_shutdown_stops_timer_and_worker(qapp, tmp_path) -> None:
    settings = AppSettings.from_raw(
        copy.deepcopy(DEFAULT_CONFIG), tmp_path / "config.json"
    )
    context = ToolContext(
        config=SimpleNamespace(current=settings),  # type: ignore[arg-type]
        host=SimpleNamespace(),
        commands=CommandBus(),
        events=AppEvents(),
    )
    tool = OIRegimeTool(context)
    timer = QTimer()
    timer.start(10_000)
    tool._live_timer = timer
    worker = _SlowWorker(delay=5.0)
    worker.start()
    time.sleep(0.02)
    tool._worker = worker
    tool._cache = {("BTCUSDT", "1h"): object()}
    tool._refresh_pending = True

    started = time.monotonic()
    tool.shutdown(timeout=0.25)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"tool.shutdown blocked for {elapsed:.2f}s"
    assert timer.isActive() is False
    assert tool._worker is None
    assert tool._cache == {}
    assert worker.terminated is True
    assert tool._event_unsubscribers == []


def test_oi_show_feed_toggle_persists_and_expands_chart(qapp, tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config = ConfigService(config_path)
    assert DEFAULT_CONFIG["OI_SHOW_FEED"] is True
    assert config.current.oi_show_feed is True

    page = OIRegimePage(RegimeParams(), 60, config=config)
    page.resize(1500, 700)
    page.show()
    qapp.processEvents()
    assert page._feed_cb.isChecked()
    assert not page._feed_panel.isHidden()
    chart_w = page.chart.width()

    # Скрытие ленты: график растягивается, флаг сразу сохраняется в config.json.
    page._feed_cb.setChecked(False)
    qapp.processEvents()
    assert page._feed_panel.isHidden()
    assert page.chart.width() > chart_w
    assert config.load_raw()["OI_SHOW_FEED"] is False
    assert config.current.oi_show_feed is False

    # «Перезапуск»: новая страница восстанавливает скрытое состояние из конфига.
    page.close()
    page.deleteLater()
    qapp.processEvents()
    config2 = ConfigService(config_path)
    page2 = OIRegimePage(RegimeParams(), 60, config=config2)
    page2.show()
    qapp.processEvents()
    assert not page2._feed_cb.isChecked()
    assert page2._feed_panel.isHidden()

    # Повторное включение сохраняет True.
    page2._feed_cb.setChecked(True)
    qapp.processEvents()
    assert not page2._feed_panel.isHidden()
    assert ConfigService(config_path).load_raw()["OI_SHOW_FEED"] is True

    # «↺ Сброс» возвращает ленту к дефолту True.
    page2._feed_cb.setChecked(False)
    qapp.processEvents()
    assert page2._feed_panel.isHidden()
    page2._reset_toolbar_defaults()
    qapp.processEvents()
    assert page2._feed_cb.isChecked()
    assert not page2._feed_panel.isHidden()
    assert ConfigService(config_path).load_raw()["OI_SHOW_FEED"] is True
    page2.close()
    page2.deleteLater()


def test_oi_regime_page_stop_timers(qapp) -> None:
    page = OIRegimePage(RegimeParams(), 60)
    page._params_timer.start()
    page._save_timer.start()
    assert page._params_timer.isActive() and page._save_timer.isActive()
    page.stop_timers()
    assert not page._params_timer.isActive()
    assert not page._save_timer.isActive()
    page.deleteLater()



# ==================== СТАТИСТИКА ====================


def test_stats_dialog_headers_use_bars_unit(qapp) -> None:
    dialog = OutcomeStatsDialog()
    dialog.set_stats(None, horizons=(3, 6, 12))
    all_headers: list[str] = []
    for table in dialog._tables.values():
        for col in range(table.columnCount()):
            item = table.horizontalHeaderItem(col)
            if item is not None:
                all_headers.append(item.text())
    for expected in ("MFE 3б", "MAE 6б", "Close 12б"):
        assert expected in all_headers
    assert not any("%" in header for header in all_headers)
    assert "1R = ATR14" in dialog._hint.text()
    dialog.close()


def _make_spot_bar(
    index: int,
    *,
    multi_key: str | None = None,
    spot_delta: float | None = None,
) -> CandleBar:
    open_time = 1_700_000_000_000 + index * 3_600_000
    return CandleBar(
        open_time_ms=open_time,
        close_time_ms=open_time + 3_600_000 - 1,
        open=100.0,
        high=102.0,
        low=98.0,
        close=101.0,
        volume_base=1000.0,
        taker_buy_base=500.0,
        fut_delta=10.0,
        spot_available=spot_delta is not None,
        spot_delta=spot_delta,
        delta_oi_total=100.0,
        is_live=False,
        live_start_estimated=False,
        is_warmup=False,
        has_oi=True,
        z_doi=0.0,
        z_fut_delta=0.0,
        z_spot_delta=None,
        regime_key=None,
        regime_label=None,
        marker=None,
        color=None,
        is_anomaly=False,
        is_absorption=False,
        absorption_side=None,
        absorption_reason=None,
        spot_status="SYNC" if spot_delta is not None else "UNAVAILABLE",
        delta_oi_pct=0.1,
        multi_regime_key=multi_key,
        atr14=1.0,
    )


def test_subtype_spot_slices_split_quality_without_duplicates() -> None:
    params = RegimeParams(multi_bar_window=4)
    bars: list[CandleBar] = []
    for index in range(14):
        multi_key = None
        spot_delta = None
        if 0 <= index <= 3:
            multi_key = "LONG_BUILD"
            spot_delta = 5.0   # спот подтверждает LONG-набор
        elif 8 <= index <= 11:
            multi_key = "LONG_BUILD"
            spot_delta = -5.0  # спот дивергирует с LONG-набором
        bars.append(_make_spot_bar(index, multi_key=multi_key, spot_delta=spot_delta))

    stats = compute_setup_stats(bars, params, horizons=(1,))
    rows = stats.rows_for("multi_subtype")
    assert rows, "ожидались строки подтипов «М-бар +»"
    labels = [row.label for row in rows]
    assert not any("со спотом" in label for label in labels)
    assert not any("без спота" in label for label in labels)

    base_rows = [row for row in rows if "·" in row.label and "спот" not in row.label]
    confirmed = [row for row in rows if row.label.endswith("· спот подтверждён")]
    divergent = [row for row in rows if row.label.endswith("· дивергенция спота")]
    assert confirmed and divergent
    for base in base_rows:
        assert base.count == 2
    for row in confirmed + divergent:
        assert row.count == 1
    assert len(confirmed) == 2 and len(divergent) == 2
