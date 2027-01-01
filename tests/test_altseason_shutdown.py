"""Тесты Altseason: регистрация, shutdown ≤ бюджета, отмена воркера, отсутствие Qt в сервисе."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest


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


class _SlowWorker:
    """Фейковый «зависший» воркер с интерфейсом QThread."""

    def __init__(self, delay: float = 5.0) -> None:
        self._stop = threading.Event()
        self._delay = delay
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.cancelled = False
        self.terminated = False
        self.deleted = False

    def _run(self) -> None:
        self._stop.wait(self._delay)

    def start(self) -> None:
        self._thread.start()

    def isRunning(self) -> bool:
        return self._thread.is_alive()

    def cancel(self) -> None:
        self.cancelled = True

    def wait(self, ms: int = 0) -> bool:
        end = time.monotonic() + max(0, ms) / 1000.0
        while time.monotonic() < end:
            if not self._thread.is_alive():
                return True
            time.sleep(0.01)
        return not self._thread.is_alive()

    def terminate(self) -> None:
        self.terminated = True
        self._stop.set()

    def deleteLater(self) -> None:
        self.deleted = True


class _FakeHost:
    def __init__(self) -> None:
        self.symbol = "BTCUSDT"
        self.toasts: list[str] = []
        self.switched: list[str] = []

    @property
    def current_symbol(self) -> str:
        return self.symbol

    def show_toast(self, message: str) -> None:
        self.toasts.append(message)

    def open_logs(self) -> None:
        pass

    def set_symbol(self, symbol: str) -> None:
        self.symbol = symbol

    def show_reference_price(self, value: object) -> None:
        pass

    def switch_tool(self, tool_id: str) -> None:
        self.switched.append(tool_id)

    def subscribe_logs(self, callback) -> callable:
        return lambda: None


def _make_context(tmp_path: Path):
    from app.core.config import DEFAULT_CONFIG, ConfigService
    from app.core.tools import CommandBus, ToolContext

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(copy.deepcopy(DEFAULT_CONFIG), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    config = ConfigService(path)
    host = _FakeHost()
    return ToolContext(config=config, host=host, commands=CommandBus()), host


def test_registry_contains_altseason() -> None:
    from app.tools import register_builtin_tools

    registry = register_builtin_tools()
    assert "altseason" in registry
    cls = registry.get("altseason")
    assert cls.tool_id == "altseason"
    assert cls.order == 19
    assert cls.nav_group == "ИНСТРУМЕНТЫ"
    assert cls.nav_label == "◈  Альтсезон"
    ordered = [c.tool_id for c in registry.classes()]
    assert ordered.index("cvd_oi_flow") < ordered.index("altseason")
    assert ordered.index("altseason") < ordered.index("liq_heatmap")


def test_tool_shutdown_bounded_with_hanging_worker(qapp, tmp_path) -> None:
    from app.tools.altseason.tool import AltseasonTool

    context, _host = _make_context(tmp_path)
    tool = AltseasonTool(context)
    worker = _SlowWorker(delay=5.0)
    worker.start()
    time.sleep(0.02)
    tool._worker = worker  # type: ignore[assignment]

    started = time.monotonic()
    tool.shutdown(timeout=0.25)
    elapsed = time.monotonic() - started
    assert elapsed < 1.2, f"shutdown занял {elapsed:.2f}s"
    assert worker.cancelled is True
    assert worker.terminated is True
    assert worker.deleted is True
    assert tool._worker is None


def test_tool_create_widget_and_shutdown(qapp, tmp_path) -> None:
    from app.tools.altseason.page import AltseasonPage
    from app.tools.altseason.tool import AltseasonTool

    context, host = _make_context(tmp_path)
    tool = AltseasonTool(context)
    widget = tool.widget
    assert isinstance(widget, AltseasonPage)
    assert widget.current_params.universe_size == 50
    assert widget.current_params.window_days == 180
    assert widget.current_params.volume_basis == "both"

    # Символ из таблицы -> host.set_symbol + тост
    tool._on_symbol_requested("solusdt")
    assert host.symbol == "SOLUSDT"
    assert host.toasts

    started = time.monotonic()
    tool.shutdown(timeout=0.3)
    assert time.monotonic() - started < 1.2


def test_worker_cancel_sets_event(qapp) -> None:
    from app.services.altseason.models import AltseasonParams
    from app.ui.workers.altseason_worker import AltseasonWorker

    worker = AltseasonWorker(params=AltseasonParams())
    assert worker._is_cancelled() is False
    worker.cancel()
    assert worker._is_cancelled() is True


def test_service_package_has_no_qt_imports() -> None:
    code = (
        "import sys; "
        "import app.services.altseason; "
        "import app.services.altseason.client; "
        "import app.services.altseason.universe; "
        "import app.services.altseason.store; "
        "import app.services.altseason.fetcher; "
        "import app.services.altseason.engine; "
        "assert not any(m.startswith('PySide6') for m in sys.modules), "
        "[m for m in sys.modules if m.startswith('PySide6')]"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(Path(__file__).resolve().parents[1]),
        check=False,
    )
    assert result.returncode == 0, result.stderr
