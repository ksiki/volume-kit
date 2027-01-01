"""Инструмент Альтсезон: связка страницы с фоновым воркером и кэшем."""

from __future__ import annotations

import logging
import time

from PySide6.QtWidgets import QWidget

from app.core.config import AppSettings
from app.core.tools import BaseTool, ToolContext, register_tool, shutdown_worker
from app.services.altseason.engine import build_altseason_bundle
from app.services.altseason.models import (
    AltseasonBundle,
    AltseasonParams,
    AltseasonRaw,
)
from app.services.altseason.store import close_thread_connection
from app.tools.altseason.page import AltseasonPage
from app.ui.workers.altseason_worker import AltseasonWorker

log = logging.getLogger(__name__)

_STALE_AFTER_MS = 30 * 60 * 1000  # 30 минут: дневные данные не требуют частого синка


def _params_from_settings(settings: AppSettings) -> AltseasonParams:
    return AltseasonParams(
        universe_size=int(settings.altseason_universe_size),
        window_days=int(settings.altseason_window_days),
        volume_basis=str(settings.altseason_volume_basis),
    )


@register_tool
class AltseasonTool(BaseTool):
    """Altseason Detector & Market Rotation Analyzer."""

    tool_id = "altseason"
    title = "Altseason Detector"
    nav_label = "◈  Altseason"
    nav_group = "ИНСТРУМЕНТЫ"
    order = 19

    def __init__(self, context: ToolContext) -> None:
        super().__init__(context)
        self._worker: AltseasonWorker | None = None
        self._bundle: AltseasonBundle | None = None
        self._raw_cache: AltseasonRaw | None = None
        self._started = False
        self._page_visible = False
        self._refresh_pending = False
        self._settings_snapshot: AppSettings = context.config.current
        self._event_unsubscribers = [
            context.events.subscribe_config(self._on_config_event),
        ]

    @property
    def page(self) -> AltseasonPage:
        widget = self.widget
        assert isinstance(widget, AltseasonPage)
        return widget

    def create_widget(self) -> QWidget:
        settings = self.context.config.current
        self._settings_snapshot = settings
        page = AltseasonPage(
            _params_from_settings(settings), config=self.context.config
        )
        page.refresh_requested.connect(lambda: self.start_fetch("full", manual=True))
        page.params_changed.connect(self._on_params_changed)
        page.toast_requested.connect(self.context.host.show_toast)
        page.symbol_requested.connect(self._on_symbol_requested)
        page.switch_tool_requested.connect(self.context.host.switch_tool)
        page.visibility_changed.connect(self._on_visibility_changed)
        return page

    def on_first_shown(self) -> None:
        self._started = True

    def on_shown(self) -> None:
        self._page_visible = True
        if not self.is_widget_created or self._worker is not None:
            return
        now = int(time.time() * 1000)
        if self._bundle is None or now - self._bundle.updated_at_ms > _STALE_AFTER_MS:
            self.start_fetch("full", manual=False)

    # ==================== ЗАГРУЗКА ====================

    def start_fetch(self, mode: str = "full", manual: bool = False) -> None:
        if self._worker is not None:
            if manual:
                self._refresh_pending = True
                self.context.host.show_toast("Обновление Альтсезона уже выполняется")
            return
        self._refresh_pending = False
        page = self.page
        params = page.current_params
        if manual:
            params = AltseasonParams(
                universe_size=params.universe_size,
                window_days=params.window_days,
                volume_basis=params.volume_basis,
                include_macro=params.include_macro,
                cache_enabled=params.cache_enabled,
                force_refresh=True,
            )
        page.set_loading("Загрузка...")
        worker = AltseasonWorker(
            params=params,
            mode=mode,
            cached_raw=None,
            parent=page,
            use_cache=True,
        )
        worker.stage_changed.connect(self._on_stage)
        worker.cached_ready.connect(
            lambda b, r, w=worker: self._on_cached_ready(w, b, r)
        )
        worker.finished_ok.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(lambda w=worker: self._cleanup_worker(w))
        self._worker = worker
        worker.start()

    def _on_stage(self, text: str) -> None:
        if self.is_widget_created:
            self.page.set_status_text(text, "loading")

    def _on_cached_ready(
        self, worker: AltseasonWorker, bundle: object, raw: object
    ) -> None:
        if worker is not self._worker:
            return
        if not isinstance(bundle, AltseasonBundle) or not isinstance(raw, AltseasonRaw):
            return
        if not self.is_widget_created:
            return
        self._raw_cache = raw
        target = self.page.current_params
        if bundle.params != target:
            try:
                bundle = build_altseason_bundle(raw, target)
            except Exception:
                log.exception("Не удалось пересчитать кэш Альтсезона")
                return
        self._bundle = bundle
        self.page.apply_bundle(bundle)
        self.page.set_loading("Кэш · обновление...")

    def _on_finished(self, mode: str, bundle: object, raw: object) -> None:
        if not isinstance(bundle, AltseasonBundle) or not isinstance(raw, AltseasonRaw):
            return
        if not self.is_widget_created:
            return
        self._raw_cache = raw
        target = self.page.current_params
        if bundle.params != target:
            try:
                bundle = build_altseason_bundle(raw, target)
            except Exception:
                log.exception(
                    "Не удалось пересчитать Альтсезон с актуальными параметрами"
                )
                return
        self._bundle = bundle
        self.page.apply_bundle(bundle)
        log.info(
            "Альтсезон: универсум BTC+%d, window=%dd, score=%s, режим=%s",
            bundle.alt_count,
            bundle.params.window_days,
            bundle.composite_score,
            bundle.regime_label,
            extra={"tool": "Altseason"},
        )

    def _on_failed(self, _mode: str, message: str) -> None:
        if self.is_widget_created:
            self.page.set_error(message)

    def _cleanup_worker(self, worker: AltseasonWorker) -> None:
        if self._worker is not worker:
            return
        self._worker = None
        worker.deleteLater()
        if (
            not self._refresh_pending
            and self.is_widget_created
            and self.page.status_state == "loading"
        ):
            self.page.set_status_text("Обновление не завершилось", "warn")
        if self._refresh_pending and self._page_visible:
            self._refresh_pending = False
            self.start_fetch("full", manual=True)

    # ==================== СОБЫТИЯ UI ====================

    def _on_params_changed(self, params: AltseasonParams) -> None:
        if not self.is_widget_created:
            return
        raw = self._raw_cache
        if raw is not None and raw.universe:
            try:
                bundle = build_altseason_bundle(raw, params)
            except Exception:
                log.exception("Не удалось пересчитать Альтсезон из кэша")
                bundle = None
            if bundle is not None:
                self._bundle = bundle
                self.page.apply_bundle(bundle)
                return
        if self._page_visible:
            self.start_fetch("full", manual=False)

    def _on_symbol_requested(self, symbol: str) -> None:
        clean = str(symbol).strip().upper()
        if not clean:
            return
        self.context.host.set_symbol(clean)
        self.context.host.show_toast(f"Текущий тикер: {clean}")

    def _on_visibility_changed(self, visible: bool) -> None:
        self._page_visible = bool(visible)
        if self.is_widget_created:
            self.page.set_page_visible(visible)
        if visible and self._bundle is None and self._worker is None:
            self.start_fetch("full", manual=False)

    # ==================== НАСТРОЙКИ ====================

    def _on_config_event(self, _settings: AppSettings) -> None:
        self.reload_config()

    def reload_config(self) -> None:
        settings = self.context.config.current
        if settings == self._settings_snapshot:
            return
        previous = self._settings_snapshot
        self._settings_snapshot = settings
        if not self.is_widget_created:
            return
        changed = (
            settings.altseason_universe_size != previous.altseason_universe_size
            or settings.altseason_window_days != previous.altseason_window_days
            or settings.altseason_volume_basis != previous.altseason_volume_basis
        )
        if not changed:
            return
        params = _params_from_settings(settings)
        self.page.set_defaults(params)
        raw = self._raw_cache
        if raw is not None and raw.universe:
            try:
                bundle = build_altseason_bundle(raw, params)
            except Exception:
                log.exception("Не удалось пересчитать Альтсезон после смены настроек")
                if self._page_visible:
                    self.start_fetch("full", manual=False)
                return
            self._bundle = bundle
            self.page.apply_bundle(bundle)
            return
        if self._page_visible:
            self.start_fetch("full", manual=False)

    # ==================== ЗАВЕРШЕНИЕ ====================

    def shutdown(self, timeout: float = 1.0) -> None:
        for unsubscribe in self._event_unsubscribers:
            try:
                unsubscribe()
            except Exception:
                log.debug("Ошибка отписки события Альтсезона", exc_info=True)
        self._event_unsubscribers.clear()
        if self.is_widget_created:
            self.page.stop_timers()
            self.page.set_page_visible(False)
        self._refresh_pending = False
        worker = self._worker
        self._worker = None
        shutdown_worker(worker, max(0.05, float(timeout)), label="Altseason")
        self._raw_cache = None
        try:
            close_thread_connection()
        except Exception:
            log.debug("Не удалось закрыть SQLite-соединение Альтсезона", exc_info=True)
        super().shutdown(timeout)