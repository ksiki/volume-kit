"""Базовые абстракции инструментов: контекст, шина команд и протокол оболочки."""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Protocol

from app.core.config import AppSettings, ConfigService
from app.core.http_client import close_all_http_sessions

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

log = logging.getLogger(__name__)

CommandHandler = Callable[..., Any]
LogCallback = Callable[[dict[str, Any]], None]
ConfigCallback = Callable[[AppSettings], None]
SymbolCallback = Callable[[str], None]


class CommandBus:
    """Именованные команды, доступные инструментам приложения."""

    def __init__(self) -> None:
        self._handlers: dict[str, CommandHandler] = {}

    def register(self, name: str, handler: CommandHandler) -> None:
        if not name:
            raise ValueError("Имя команды не может быть пустым")
        if name in self._handlers:
            raise ValueError(f"Команда уже зарегистрирована: {name}")
        self._handlers[name] = handler

    def unregister(self, name: str) -> None:
        self._handlers.pop(name, None)

    def is_registered(self, name: str) -> bool:
        return name in self._handlers

    def invoke(self, name: str, *args: Any, **kwargs: Any) -> Any:
        handler = self._handlers.get(name)
        if handler is None:
            raise KeyError(f"Команда не зарегистрирована: {name}")
        return handler(*args, **kwargs)


class AppEvents:
    """Лёгкая шина событий приложения для синхронизации инструментов."""

    def __init__(self) -> None:
        self._config_subscribers: list[ConfigCallback] = []
        self._symbol_subscribers: list[SymbolCallback] = []

    def subscribe_config(self, callback: ConfigCallback) -> Callable[[], None]:
        self._config_subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._config_subscribers:
                self._config_subscribers.remove(callback)

        return _unsubscribe

    def subscribe_symbol(self, callback: SymbolCallback) -> Callable[[], None]:
        self._symbol_subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._symbol_subscribers:
                self._symbol_subscribers.remove(callback)

        return _unsubscribe

    def emit_config_changed(self, settings: AppSettings) -> None:
        """Оповещает инструменты о сохранении config.json."""
        for callback in list(self._config_subscribers):
            try:
                callback(settings)
            except Exception:  # noqa: BLE001 - один инструмент не должен ломать другие
                log.exception("Ошибка обработчика config_changed")

    def emit_symbol_changed(self, symbol: str) -> None:
        """Оповещает инструменты о смене текущего тикера."""
        clean = str(symbol).strip().upper()
        for callback in list(self._symbol_subscribers):
            try:
                callback(clean)
            except Exception:  # noqa: BLE001 - один инструмент не должен ломать другие
                log.exception("Ошибка обработчика symbol_changed")


class ToolHost(Protocol):
    """Интерфейс главного окна, который видят инструменты."""

    @property
    def current_symbol(self) -> str: ...

    def show_toast(self, message: str) -> None: ...

    def open_logs(self) -> None: ...

    def set_symbol(self, symbol: str) -> None: ...

    def show_reference_price(self, value: Any) -> None: ...

    def switch_tool(self, tool_id: str) -> None: ...

    def subscribe_logs(self, callback: LogCallback) -> Callable[[], None]: ...


@dataclass
class ToolContext:
    """Зависимости, которые оболочка передаёт каждому инструменту."""

    config: ConfigService
    host: ToolHost
    commands: CommandBus
    events: AppEvents = field(default_factory=AppEvents)


class BaseTool(ABC):
    """Базовый класс инструмента Volume Kit."""

    tool_id: ClassVar[str]
    title: ClassVar[str]
    nav_label: ClassVar[str]
    nav_group: ClassVar[str] = "ИНСТРУМЕНТЫ"
    order: ClassVar[int] = 100

    def __init__(self, context: ToolContext) -> None:
        self._context = context
        self._widget: "QWidget | None" = None

    @property
    def context(self) -> ToolContext:
        return self._context

    @property
    def is_widget_created(self) -> bool:
        return self._widget is not None

    @property
    def widget(self) -> "QWidget":
        """Лениво создаёт и возвращает виджет инструмента."""
        if self._widget is None:
            self._widget = self.create_widget()
            self.on_widget_created()
        return self._widget

    @abstractmethod
    def create_widget(self) -> "QWidget":
        """Создаёт корневой виджет инструмента (вызывается один раз, по требованию)."""

    def on_widget_created(self) -> None:
        """Хук после создания виджета (подписки, сигналы)."""

    def on_first_shown(self) -> None:
        """Хук первого показа вкладки инструмента."""

    def on_shown(self) -> None:
        """Хук каждого показа вкладки инструмента."""

    def shutdown(self, timeout: float = 1.0) -> None:
        """Освобождает ресурсы инструмента при закрытии окна (ограниченный таймаут)."""
        widget = self._widget
        if widget is None:
            return
        cleanup = getattr(widget, "shutdown_resources", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:  # noqa: BLE001 - закрытие не должно падать
                log.exception("Ошибка освобождения ресурсов виджета %s", self.tool_id)


def shutdown_worker(worker: Any, timeout: float = 1.0, *, label: str = "Worker") -> bool:
    """Корректно и быстро останавливает QThread-воркер с жёстким бюджетом.

    Возвращает ``True``, если поток пришлось завершить принудительно.
    Не блокирует выход дольше ``timeout`` + небольшой запас на terminate.
    """
    if worker is None:
        return False
    try:
        running = bool(worker.isRunning())
    except Exception:  # noqa: BLE001
        return False
    if not running:
        _safe_delete_later(worker)
        return False
    cancel = getattr(worker, "cancel", None)
    try:
        if callable(cancel):
            cancel()
        elif hasattr(worker, "requestInterruption"):
            worker.requestInterruption()
    except Exception:  # noqa: BLE001
        log.debug("%s: ошибка отмены воркера", label, exc_info=True)
    # Закрываем активные HTTP-пулы, чтобы зависший сетевой запрос прервался сразу.
    try:
        close_all_http_sessions()
    except Exception:  # noqa: BLE001
        log.debug("%s: ошибка закрытия HTTP-сессий", label, exc_info=True)
    budget_ms = max(1, int(max(0.0, float(timeout)) * 1000))
    forced = False
    try:
        finished = bool(worker.wait(budget_ms))
    except Exception:  # noqa: BLE001
        finished = False
    if not finished:
        forced = True
        log.warning(
            "%s: воркер не завершился за %.2f с — принудительное завершение",
            label,
            float(timeout),
            extra={"tool": label},
        )
        try:
            worker.terminate()
            worker.wait(150)
        except Exception:  # noqa: BLE001
            log.debug("%s: ошибка terminate воркера", label, exc_info=True)
    _safe_delete_later(worker)
    return forced


def _safe_delete_later(worker: Any) -> None:
    delete_later = getattr(worker, "deleteLater", None)
    if callable(delete_later):
        try:
            delete_later()
        except Exception:  # noqa: BLE001
            pass
