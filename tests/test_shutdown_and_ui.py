"""Тесты shutdown общих ресурсов: HTTP-сессии и bounded-остановка воркеров."""

from __future__ import annotations

import threading
import time

from app.core.http_client import close_all_http_sessions, create_http_session
from app.core.tools import shutdown_worker


def test_close_all_http_sessions_closes_active_sessions() -> None:
    s1 = create_http_session()
    s2 = create_http_session()
    assert s1.closed is False and s2.closed is False
    assert close_all_http_sessions() >= 2
    assert s1.closed is True and s2.closed is True
    s3 = create_http_session()
    assert s3.closed is False
    s3.close()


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
