"""Инструмент CVD & OI Flow: кэш, Live-таймер и связка с фоновым worker."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import cast

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget

from app.core.config import AppSettings
from app.core.logging_setup import log_event
from app.core.tools import BaseTool, ToolContext, register_tool, shutdown_worker
from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.models import (
    DashboardBundle,
    DashboardParams,
    DashboardRaw,
)
from app.services.cvd_oi_flow.store import close_thread_connection
from app.tools.cvd_oi_flow.page import CvdOiFlowPage
from app.ui.workers.cvd_oi_flow_worker import CvdOiFlowWorker

log = logging.getLogger(__name__)

_CACHE_LIMIT = 4


def _params_from_settings(
    settings: AppSettings, timeframe: str | None = None
) -> DashboardParams:
    return DashboardParams(
        timeframe=timeframe or settings.cvd_default_timeframe,
        visible_bars=settings.cvd_visible_bars,
        cvd_mode=settings.cvd_cvd_mode,
        use_bybit=settings.oi_use_bybit,
        use_okx=settings.oi_use_okx,
        tz_offset_hours=settings.tz_offset_hours,
        history_bars=settings.cvd_history_bars,
    )


def _enabled_exchanges(params: DashboardParams) -> tuple[str, ...]:
    enabled = ["binance"]
    if params.use_bybit:
        enabled.append("bybit")
    if params.use_okx:
        enabled.append("okx")
    return tuple(enabled)


@register_tool
class CvdOiFlowTool(BaseTool):
    """Price + OI + Spot/Futures CVD в USDT + Funding Rate."""

    tool_id = "cvd_oi_flow"
    title = "CVD & OI Flow"
    nav_label = "≋  CVD & OI Flow"
    nav_group = "ИНСТРУМЕНТЫ"
    order = 18

    def __init__(self, context: ToolContext) -> None:
        super().__init__(context)
        self._worker: CvdOiFlowWorker | None = None
        self._live_timer: QTimer | None = None
        self._cache: dict[tuple[str, str], DashboardRaw] = {}
        self._bundle: DashboardBundle | None = None
        self._started = False
        self._page_visible = False
        self._refresh_pending = False
        self._settings_snapshot: AppSettings = context.config.current
        self._reload_scheduled = False
        self._event_unsubscribers = [
            context.events.subscribe_config(self._on_config_event),
            context.events.subscribe_symbol(self._on_symbol_event),
        ]

    @property
    def page(self) -> CvdOiFlowPage:
        return cast(CvdOiFlowPage, self.widget)

    def create_widget(self) -> QWidget:
        settings = self.context.config.current
        self._settings_snapshot = settings
        params = _params_from_settings(settings)
        page = CvdOiFlowPage(
            params, settings.cvd_refresh_sec, config=self.context.config
        )
        page.refresh_requested.connect(
            lambda: self.start_fetch("full", manual=True)
        )
        page.timeframe_changed.connect(self._on_timeframe_changed)
        page.cvd_mode_changed.connect(self._on_cvd_mode_changed)
        page.live_toggled.connect(self._on_live_toggled)
        page.visibility_changed.connect(self._on_visibility_changed)
        page.defaults_reset.connect(self._on_defaults_reset)
        page.toast_requested.connect(self.context.host.show_toast)
        page.state_saved.connect(self._on_page_state_saved)

        self._live_timer = QTimer(page)
        self._live_timer.setSingleShot(True)
        self._live_timer.timeout.connect(self._on_live_timeout)
        return page

    def on_first_shown(self) -> None:
        self._started = True

    def on_shown(self) -> None:
        self._page_visible = True
        self._ensure_fresh_or_schedule()

    # ==================== ЗАГРУЗКА ====================

    def start_fetch(self, mode: str = "full", manual: bool = False) -> None:
        if self._worker is not None:
            if mode != "live":
                self._refresh_pending = True
            if manual:
                self.context.host.show_toast("Обновление CVD & OI Flow уже выполняется")
            return

        self._refresh_pending = False
        page = self.page
        symbol = self.context.config.current.symbol
        params = replace(page.current_params, timeframe=page.current_timeframe)
        cache_key = (symbol, params.timeframe)
        cached = self._get_cached_raw(cache_key, params)
        if mode == "live" and cached is None:
            mode = "full"
        if mode != "live" and manual:
            log_event(
                "run_start",
                f"CVD & OI Flow · {symbol} {params.timeframe} · загрузка данных",
                tool="CVD & OI Flow",
                logger_name="app.services.cvd_oi_flow.fetcher",
            )

        page.set_loading("Загрузка...")
        worker = CvdOiFlowWorker(
            symbol=symbol,
            params=params,
            mode=mode,
            cached_raw=cached if mode == "live" else None,
            parent=page,
            use_cache=bool(self.context.config.current.cvd_cache_enabled),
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
        self, worker: CvdOiFlowWorker, bundle: object, raw: object
    ) -> None:
        """Показывает снимок из дискового кэша, пока идёт сетевой синк."""
        if worker is not self._worker:
            return
        if not isinstance(bundle, DashboardBundle) or not isinstance(raw, DashboardRaw):
            return
        if not self.is_widget_created or not self._page_visible:
            return
        current_symbol = self.context.config.current.symbol
        if (
            bundle.symbol != current_symbol
            or bundle.timeframe != self.page.current_timeframe
        ):
            return
        current_params = replace(
            self.page.current_params, timeframe=bundle.timeframe
        )
        if _enabled_exchanges(current_params) != tuple(raw.enabled_exchanges):
            return
        if current_params != bundle.params:
            try:
                bundle = build_dashboard_bundle(
                    raw, current_params, include_bars=False
                )
            except Exception:
                log.exception(
                    "Не удалось пересчитать кэш CVD & OI Flow",
                    extra={"tool": "CVD & OI Flow"},
                )
                return
        key = (bundle.symbol, bundle.timeframe)
        self._cache[key] = raw
        self._trim_cache()
        self._bundle = bundle
        self.page.apply_bundle(bundle)
        # Статус загрузки остаётся видимым до завершения сетевого синка.
        self.page.set_loading("Кэш · обновление...")

    def _on_finished(self, mode: str, bundle: object, raw: object) -> None:
        if not isinstance(bundle, DashboardBundle) or not isinstance(
            raw, DashboardRaw
        ):
            return
        current_symbol = self.context.config.current.symbol
        if (
            bundle.symbol != current_symbol
            or bundle.timeframe != self.page.current_timeframe
        ):
            if self._page_visible:
                QTimer.singleShot(
                    50, lambda: self.start_fetch("full", manual=False)
                )
            return

        current_params = replace(
            self.page.current_params, timeframe=bundle.timeframe
        )
        if _enabled_exchanges(current_params) != tuple(raw.enabled_exchanges):
            if self._page_visible:
                QTimer.singleShot(
                    50, lambda: self.start_fetch("full", manual=False)
                )
            return

        if current_params != bundle.params:
            try:
                bundle = build_dashboard_bundle(
                    raw, current_params, include_bars=False
                )
            except Exception:
                log.exception(
                    "Не удалось пересчитать CVD & OI Flow с актуальными параметрами",
                    extra={"tool": "CVD & OI Flow"},
                )
                self._schedule_live()
                return

        key = (bundle.symbol, bundle.timeframe)
        self._cache[key] = raw
        self._trim_cache()
        self._bundle = bundle
        self.page.apply_bundle(bundle)

        if mode == "full":
            log.info(
                "CVD & OI Flow %s %s: баров %d, spot=%s, OI=%s, funding=%d, источники %s",
                bundle.symbol,
                bundle.timeframe,
                bundle.bar_count,
                bundle.spot_cvd_available,
                bundle.oi_available,
                len(bundle.funding_events),
                bundle.sources_label,
                extra={"tool": "CVD & OI Flow"},
            )
        self._schedule_live()

    def _on_failed(self, mode: str, message: str) -> None:
        if not self.is_widget_created:
            return
        self.page.set_error(message)
        if self.page.is_live_checked():
            self._schedule_live()

    def _cleanup_worker(self, worker: CvdOiFlowWorker) -> None:
        is_current = self._worker is worker
        if not is_current:
            # Воркер уже удалён при отмене/закрытии инструмента.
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
            QTimer.singleShot(50, lambda: self.start_fetch("full", manual=False))

    def _trim_cache(self) -> None:
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.pop(next(iter(self._cache)))

    def _get_cached_raw(
        self, cache_key: tuple[str, str], params: DashboardParams
    ) -> DashboardRaw | None:
        cached = self._cache.get(cache_key)
        if cached is None:
            return None
        if tuple(cached.enabled_exchanges) != _enabled_exchanges(params):
            self._cache.pop(cache_key, None)
            return None
        return cached


    # ==================== LIVE И СОБЫТИЯ UI ====================

    def _schedule_live(self) -> None:
        if self._live_timer is None or not self.is_widget_created:
            return
        settings = self.context.config.current
        interval = int(settings.cvd_refresh_sec)
        live_on = self.page.is_live_checked() and interval > 0
        if not live_on or not self._page_visible:
            self._live_timer.stop()
            return
        self._live_timer.start(interval * 1000)

    def _on_live_timeout(self) -> None:
        if not self.is_widget_created:
            return
        if not self.page.is_live_checked() or not self._page_visible:
            return
        if self._worker is not None:
            self._schedule_live()
            return
        self.start_fetch("live", manual=False)

    def _on_live_toggled(self, enabled: bool) -> None:
        if enabled:
            if self._bundle is None:
                self.start_fetch("full", manual=True)
            else:
                self._schedule_live()
        elif self._live_timer is not None:
            self._live_timer.stop()

    def _on_visibility_changed(self, visible: bool) -> None:
        self._page_visible = visible
        if self.is_widget_created:
            self.page.set_page_visible(visible)
        if not self.is_widget_created:
            return
        if visible:
            self._ensure_fresh_or_schedule()
        elif self._live_timer is not None:
            self._live_timer.stop()

    def _ensure_fresh_or_schedule(self) -> None:
        if not self.is_widget_created:
            return
        interval = max(1, int(self.context.config.current.cvd_refresh_sec))
        stale_ms = max(60_000, interval * 2 * 1000)
        now = int(time.time() * 1000)
        if self._bundle is None:
            if self._worker is not None:
                return
            self.start_fetch("full", manual=True)
            return
        if now - self._bundle.updated_at_ms > stale_ms:
            self.start_fetch("full", manual=False)
            return
        self._schedule_live()


    # ==================== РЕЖИМЫ ОТОБРАЖЕНИЯ / ТФ ====================

    def _rebuild_from_cached(self, params: DashboardParams) -> bool:
        symbol = self.context.config.current.symbol
        cached = self._get_cached_raw((symbol, params.timeframe), params)
        if cached is None:
            return False
        try:
            bundle = build_dashboard_bundle(cached, params, include_bars=False)
        except Exception:
            log.exception(
                "Не удалось пересчитать CVD & OI Flow из кэша",
                extra={"tool": "CVD & OI Flow"},
            )
            return False
        self._bundle = bundle
        self.page.apply_bundle(bundle)
        return True

    def _on_timeframe_changed(self, timeframe: str) -> None:
        if not self.is_widget_created:
            return
        params = replace(self.page.current_params, timeframe=timeframe)
        log_event(
            "run_start",
            f"CVD & OI Flow · {self.context.config.current.symbol} {timeframe} · смена таймфрейма",
            tool="CVD & OI Flow",
            logger_name="app.services.cvd_oi_flow.fetcher",
        )
        if self._rebuild_from_cached(params) and not self._page_visible:
            return
        if self._page_visible:
            self.start_fetch("full", manual=False)

    def _on_cvd_mode_changed(self, mode: str) -> None:
        if not self.is_widget_created:
            return
        params = replace(self.page.current_params, cvd_mode=mode)
        # Пересчёт CVD не требует сети, если сырые данные уже в кэше.
        if self._rebuild_from_cached(params):
            self._schedule_live()
            return
        if self._page_visible:
            self.start_fetch("full", manual=False)

    def _on_defaults_reset(self, timeframe_changed: bool) -> None:
        if not self.is_widget_created:
            return
        params = replace(
            self.page.current_params,
            timeframe=self.page.current_timeframe,
            cvd_mode=self.page.current_params.cvd_mode,
        )
        if timeframe_changed:
            if self._page_visible:
                self.start_fetch("full", manual=False)
            else:
                self._bundle = None
                self._schedule_live()
            return
        if not self._rebuild_from_cached(params):
            if self._page_visible:
                self.start_fetch("full", manual=False)
        self._schedule_live()

    def _on_page_state_saved(self) -> None:
        # Тулбар сам записал состояние в config.json — синхронизируем снапшот,
        # чтобы последующий config_changed не запускал лишнюю загрузку.
        self._settings_snapshot = self.context.config.current


    # ==================== НАСТРОЙКИ / СОБЫТИЯ ====================

    def _on_config_event(self, _settings: AppSettings) -> None:
        self._schedule_reload()

    def _on_symbol_event(self, _symbol: str) -> None:
        self._schedule_reload()

    def _schedule_reload(self) -> None:
        if self._reload_scheduled:
            return
        self._reload_scheduled = True
        QTimer.singleShot(0, self._apply_scheduled_reload)

    def _apply_scheduled_reload(self) -> None:
        self._reload_scheduled = False
        self.reload_config()

    def _loaded_state_matches(self, settings: AppSettings) -> bool:
        if self._bundle is None or self._settings_snapshot != settings:
            return False
        return (
            self._bundle.symbol == settings.symbol.strip().upper()
            and self._bundle.timeframe == settings.cvd_default_timeframe
        )

    def reload_config(self) -> None:
        settings = self.context.config.current
        if self._loaded_state_matches(settings):
            return
        previous = self._settings_snapshot
        self._settings_snapshot = settings
        if not self.is_widget_created:
            return

        current_tf = self.page.current_timeframe
        tf_changed = (
            settings.cvd_default_timeframe != previous.cvd_default_timeframe
        )
        target_tf = settings.cvd_default_timeframe if tf_changed else current_tf
        params = _params_from_settings(settings, target_tf)

        self.page.set_defaults(params, settings.cvd_refresh_sec)

        symbol_changed = settings.symbol != previous.symbol
        exchanges_changed = (
            settings.oi_use_bybit != previous.oi_use_bybit
            or settings.oi_use_okx != previous.oi_use_okx
        )
        cache_key = (settings.symbol, target_tf)
        cached = self._get_cached_raw(cache_key, params)
        cache_too_small = cached is None or len(cached.fut_klines) < (
            settings.cvd_history_bars + 10
        )

        if symbol_changed or exchanges_changed:
            self._cache.clear()
        if symbol_changed:
            self._bundle = None

        if symbol_changed or tf_changed or exchanges_changed or cache_too_small:
            if self._page_visible:
                self.start_fetch(
                    "full", manual=tf_changed or exchanges_changed
                )
            else:
                self._bundle = None
                self._schedule_live()
            return

        if cached is not None:
            try:
                bundle = build_dashboard_bundle(
                    cached, params, include_bars=False
                )
            except Exception:
                log.exception(
                    "Ошибка пересчёта CVD & OI Flow после сохранения настроек",
                    extra={"tool": "CVD & OI Flow"},
                )
                return
            self._bundle = bundle
            self.page.apply_bundle(bundle)
        self._schedule_live()

    # ==================== ЗАВЕРШЕНИЕ ====================

    def shutdown(self, timeout: float = 1.0) -> None:
        for unsubscribe in self._event_unsubscribers:
            try:
                unsubscribe()
            except Exception:
                pass
        self._event_unsubscribers.clear()
        if self._live_timer is not None:
            self._live_timer.stop()
        if self.is_widget_created:
            self.page.stop_timers()
            self.page.set_page_visible(False)
        self._refresh_pending = False
        worker = self._worker
        self._worker = None
        shutdown_worker(worker, max(0.05, float(timeout)), label="CVD & OI Flow")
        self._cache.clear()
        # Закрываем соединение SQLite текущего (главного) потока.
        try:
            close_thread_connection()
        except Exception:
            log.debug(
                "Не удалось закрыть SQLite-соединение CVD & OI Flow",
                exc_info=True,
            )
        super().shutdown(timeout)

