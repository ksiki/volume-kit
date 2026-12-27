"""Единый прокси-осведомлённый HTTP-клиент Volume Kit.

``ProxyAwareSession`` на каждом запросе опрашивает :class:`ProxyManager`,
поэтому переключение прокси, включение/выключение и случайная ротация
применяются мгновенно во всех уже запущенных фоновых потоках.
"""

from __future__ import annotations

import logging
import threading

import requests
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
)
from requests.exceptions import (
    ConnectTimeout,
    ProxyError,
    SSLError,
)

from app.core.proxy import ProxyEntry, get_proxy_manager, mask_credentials

log = logging.getLogger(__name__)

_FALLBACK_ERRORS = (ProxyError, ConnectTimeout, RequestsConnectionError, SSLError)

# Реестр живых HTTP-сессий: позволяет принудительно закрыть их при выходе,
# чтобы зависший сетевой запрос прервался сразу, не дожидаясь таймаута.
_active_sessions: set["ProxyAwareSession"] = set()
_active_sessions_lock = threading.Lock()


def _register_session(session: "ProxyAwareSession") -> None:
    with _active_sessions_lock:
        _active_sessions.add(session)


def _unregister_session(session: "ProxyAwareSession") -> None:
    with _active_sessions_lock:
        _active_sessions.discard(session)


def close_all_http_sessions() -> int:
    """Принудительно закрывает все созданные HTTP-сессии (для shutdown).

    Возвращает количество закрытых сессий. Безопасно вызывать из любого потока.
    """
    with _active_sessions_lock:
        sessions = list(_active_sessions)
        _active_sessions.clear()
    for session in sessions:
        try:
            session.close()
        except Exception:  # noqa: BLE001 - закрытие не должно падать
            log.debug("Не удалось закрыть HTTP-сессию при shutdown", exc_info=True)
    return len(sessions)


class ProxyNotConfiguredError(ProxyError):
    """Прокси включён, но активный прокси не выбран или нет включённых записей."""


def _mask_exception_credentials(exc: BaseException) -> None:
    """Прячет креды в тексте исключения, чтобы они не попали в логи/UI."""

    for index, arg in enumerate(exc.args):
        if isinstance(arg, str):
            masked = mask_credentials(arg)
            if masked != arg:
                try:
                    exc.args = (*exc.args[:index], masked, *exc.args[index + 1 :])
                except Exception:  # noqa: BLE001 - не мешаем исходному исключению
                    log.debug("Не удалось замаскировать креды в тексте исключения")
        elif isinstance(arg, BaseException):
            _mask_exception_credentials(arg)


class ProxyAwareSession(requests.Session):
    """``requests.Session``, динамически использующая прокси из ProxyManager."""

    def __init__(self, proxy_override: ProxyEntry | None = None) -> None:
        super().__init__()
        self._proxy_override = proxy_override
        self._closed = False
        # Приложение само решает, идти через прокси или напрямую.
        # trust_env меняется на каждом запросе (см. request).
        self.trust_env = False
        self.headers.setdefault("User-Agent", "VolumeKit/1.0")
        _register_session(self)

    @property
    def closed(self) -> bool:
        """True, если сессия была закрыта (обычно принудительно при shutdown)."""
        return bool(self._closed)

    def _proxies_for(self, entry: ProxyEntry) -> dict[str, str]:
        manager = get_proxy_manager()
        url = entry.url(manager.remote_dns)
        return {"http": url, "https": url}

    def _send(
        self,
        method: str,
        url: str,
        *,
        proxies: dict[str, str] | None,
        **kwargs,
    ) -> requests.Response:
        kwargs.pop("proxies", None)
        kwargs["proxies"] = proxies
        return super().request(method, url, **kwargs)

    def request(self, method: str, url: str, **kwargs) -> requests.Response:  # type: ignore[override]
        if self._closed:
            raise requests.RequestException("HTTP-сессия закрыта")
        try:
            return self._request_with_proxy(method, url, **kwargs)
        except requests.RequestException as exc:
            _mask_exception_credentials(exc)
            raise

    def _request_with_proxy(self, method: str, url: str, **kwargs) -> requests.Response:
        override = self._proxy_override
        if override is not None:
            self.trust_env = False
            return self._send(
                method,
                url,
                proxies=self._proxies_for(override),
                **kwargs,
            )

        manager = get_proxy_manager()
        if not manager.enabled:
            self.trust_env = True
            return self._send(method, url, proxies=None, **kwargs)

        self.trust_env = False
        proxy = manager.pick_proxy()
        if proxy is None:
            raise ProxyNotConfiguredError(
                "Прокси включён, но активный прокси не выбран "
                "(или нет включённых записей в списке)"
            )

        try:
            return self._send(
                method,
                url,
                proxies=self._proxies_for(proxy),
                **kwargs,
            )
        except _FALLBACK_ERRORS as exc:
            if not manager.random_mode:
                raise

            fallback = manager.pick_proxy(exclude_ids={proxy.id})
            if fallback is None:
                raise

            log.warning(
                "Прокси %s недоступен (%s) — пробуем резервный %s",
                proxy.masked_url(manager.remote_dns),
                mask_credentials(str(exc)),
                fallback.masked_url(manager.remote_dns),
            )
            return self._send(
                method,
                url,
                proxies=self._proxies_for(fallback),
                **kwargs,
            )

    def close(self) -> None:
        self._closed = True
        try:
            super().close()
        finally:
            self._proxy_override = None
            _unregister_session(self)


def create_http_session(proxy_override: ProxyEntry | None = None) -> ProxyAwareSession:
    """Создаёт прокси-осведомлённую сессию для одного потока."""

    return ProxyAwareSession(proxy_override=proxy_override)


def http_request(method: str, url: str, **kwargs) -> requests.Response:
    """Одноразовый запрос через общий прокси-менеджер."""

    with create_http_session() as session:
        return session.request(method, url, **kwargs)
