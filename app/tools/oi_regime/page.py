"""Страница инструмента OI & Delta Regime: панель управления, график и лента."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.core.config import DEFAULT_CONFIG, ConfigService
from app.services.oi_regime.models import (
    SPOT_STATUS_DIV,
    SPOT_STATUS_SYNC,
    AnomalyEvent,
    RegimeBundle,
    RegimeParams,
)
from app.tools.oi_regime import profiles as tf_profiles
from app.tools.oi_regime.chart_widget import OIRegimeChart
from app.tools.oi_regime.feed_widget import AnomalyFeed
from app.tools.oi_regime.labels import (
    ANOMALY_BG_OPTIONS as _ANOMALY_BG_OPTIONS,
    AUTO_PROFILE_LABEL,
    CLOSE_REGIME_KEYS,
    DEPTH_LABEL,
    HIDE_CLOSES_LABEL,
    LAYER_OPTIONS as _LAYER_DEFAULTS,
    SENSITIVITY_PRESETS as _PRESETS,
    WEAK_SPOT_LABEL,
)
from app.tools.oi_regime.legend_dialog import OIRegimeLegendDialog
from app.tools.oi_regime.stats_dialog import OutcomeStatsDialog
from app.ui.widgets import repolish

log = logging.getLogger(__name__)

SAVE_DEBOUNCE_MS = 300

_LAYER_SETTINGS_ATTR = {
    "multi_bar": "oi_show_multi_bar",
    "trap_levels": "oi_show_trap_levels",
    "standalone": "oi_show_standalone_absorption",
    "spot_z": "oi_show_spot_z",
}


def _fmt_atr_price(value: float | None) -> str:
    """Компактная цена ATR для плашки тулбара."""
    if value is None:
        return "—"
    if abs(value) >= 100:
        return f"${value:,.1f}"
    if abs(value) >= 1:
        return f"${value:,.2f}"
    return f"${value:.4f}"


_TIMEFRAMES = ("5m", "15m", "1h", "4h")


class OIRegimePage(QWidget):
    """Компактная панель управления + график + лента аномалий."""

    refresh_requested = Signal()
    timeframe_changed = Signal(str)
    params_changed = Signal(dict)
    filters_changed = Signal()
    live_toggled = Signal(bool)
    visibility_changed = Signal(bool)
    defaults_reset = Signal(bool)  # True, если таймфрейм изменился
    toast_requested = Signal(str)

    def __init__(
        self,
        params: RegimeParams,
        refresh_sec: int = 60,
        parent: QWidget | None = None,
        config: ConfigService | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._params = params
        self._bundle: RegimeBundle | None = None
        self._updating = False
        self._refresh_sec = int(refresh_sec)
        self._tf = params.timeframe
        self._layer_actions: dict[str, QAction] = {}
        self._bg_actions: dict[str, QAction] = {}
        self._stats_dialog: OutcomeStatsDialog | None = None
        self._legend_dialog: OIRegimeLegendDialog | None = None
        self._feed_sizes: list[int] | None = None
        self._params_timer = QTimer(self)
        self._params_timer.setSingleShot(True)
        self._params_timer.setInterval(110)
        self._params_timer.timeout.connect(self._emit_params)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self._save_toolbar_state)

        self._build_ui()
        self.set_defaults(params, refresh_sec)

    # ==================== ПОСТРОЕНИЕ ====================

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.chart = OIRegimeChart()
        self.feed = AnomalyFeed()
        self.feed.event_clicked.connect(self.chart.center_on_timestamp)

        root.addWidget(self._build_toolbar())

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(1)

        chart_panel = QFrame()
        chart_panel.setObjectName("OiChartPanel")
        chart_lay = QVBoxLayout(chart_panel)
        chart_lay.setContentsMargins(0, 0, 0, 0)
        chart_lay.addWidget(self.chart)
        self._splitter.addWidget(chart_panel)

        feed_panel = QFrame()
        feed_panel.setObjectName("OiFeedPanel")
        feed_panel.setMinimumWidth(240)
        feed_lay = QVBoxLayout(feed_panel)
        feed_lay.setContentsMargins(0, 0, 0, 0)
        feed_lay.addWidget(self.feed)
        self._feed_panel = feed_panel
        self._splitter.addWidget(feed_panel)

        self._splitter.setStretchFactor(0, 77)
        self._splitter.setStretchFactor(1, 23)
        self._splitter.setSizes([780, 240])
        root.addWidget(self._splitter, 1)

    def _make_chip(self, text: str, tooltip: str = "") -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("FilterChip")
        btn.setProperty("active", False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.setMinimumHeight(26)
        btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        repolish(btn)
        return btn

    def _build_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("OiToolbar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(16, 8, 16, 8)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)

        tf_label = QLabel("ТФ")
        tf_label.setObjectName("OiToolbarLabel")
        row1.addWidget(tf_label)

        self._tf_buttons: dict[str, QPushButton] = {}
        for tf in _TIMEFRAMES:
            btn = self._make_chip(tf, f"Таймфрейм {tf}")
            btn.setFixedWidth(42)
            btn.clicked.connect(lambda _checked=False, value=tf: self._on_tf_clicked(value))
            self._tf_buttons[tf] = btn
            row1.addWidget(btn)

        sep = QFrame()
        sep.setObjectName("SidebarDivider")
        sep.setFixedWidth(1)
        sep.setFixedHeight(20)
        row1.addWidget(sep)

        preset_label = QLabel("Пресет")
        preset_label.setObjectName("OiToolbarLabel")
        row1.addWidget(preset_label)

        self._preset_buttons: dict[str, QPushButton] = {}
        for key, text, _toi, _td in _PRESETS:
            btn = self._make_chip(
                text,
                f"Пресет {text}: порог OI {_toi:.1f}σ / порог Δ {_td:.1f}σ",
            )
            btn.clicked.connect(lambda _checked=False, value=key: self._apply_preset(value))
            self._preset_buttons[key] = btn
            row1.addWidget(btn)

        self._auto_btn = self._make_chip(
            AUTO_PROFILE_LABEL,
            "Авто-профиль ТФ: окно и пресет подставляются под таймфрейм",
        )
        self._auto_btn.clicked.connect(lambda _checked=False: self._on_auto_clicked())
        row1.addWidget(self._auto_btn)

        row1.addStretch(1)

        # Инфо-бейджи ATR и OI-архива — в свободной центральной части 1-й строки.
        self._atr_lbl = QLabel("ATR(14): —")
        self._atr_lbl.setObjectName("OiAtrBadge")
        self._atr_lbl.setToolTip("Wilder ATR(14) по закрытым свечам текущего таймфрейма")
        self._atr_lbl.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )

        self._archive_lbl = QLabel("Архив: —")
        self._archive_lbl.setObjectName("OiToolbarLabel")
        self._archive_lbl.setToolTip(
            "С какой даты копится OI-архив SQLite и сколько закрытых баров с OI "
            "участвует в статистике"
        )
        self._archive_lbl.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )
        row1.addWidget(self._atr_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        row1.addSpacing(6)
        row1.addWidget(self._archive_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        row1.addSpacing(8)
        row1.addStretch(1)

        self._status_lbl = QLabel("Готово к загрузке")
        self._status_lbl.setObjectName("OiStatusBadge")
        self._status_lbl.setProperty("state", "ok")
        self._status_lbl.setMinimumWidth(0)
        self._status_lbl.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        self._status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        repolish(self._status_lbl)

        self._live_cb = QCheckBox("Live")
        self._live_cb.setToolTip("Автообновление по таймеру из настроек")
        self._live_cb.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._live_cb.toggled.connect(self._on_live_toggled)

        self._refresh_btn = QPushButton("↻ Обновить")
        self._refresh_btn.setObjectName("SecondaryBtn")
        self._refresh_btn.setFixedHeight(28)
        self._refresh_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._refresh_btn.setToolTip(
            "Полностью обновить данные: Binance Futures + активные источники OI"
        )
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)

        self._reset_btn = QPushButton("↺ Сброс")
        self._reset_btn.setObjectName("SecondaryBtn")
        self._reset_btn.setFixedHeight(28)
        self._reset_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._reset_btn.setToolTip(
            "Сбросить параметры и фильтры OI & Delta Regime к значениям по умолчанию"
        )
        self._reset_btn.clicked.connect(self._reset_toolbar_defaults)

        row1.addWidget(self._status_lbl)
        row1.addWidget(self._live_cb)
        row1.addWidget(self._refresh_btn)
        row1.addWidget(self._reset_btn)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)

        self._abs_cb = QCheckBox("Поглощения")
        self._abs_cb.setToolTip("Только с Поглощением: фильтровать ленту и маркеры графика")
        self._abs_cb.toggled.connect(self._on_filter_options_changed)
        self._weak_cb = QCheckBox(WEAK_SPOT_LABEL)
        self._weak_cb.setToolTip("Скрыть слабые без Спота: только подтверждение или дивергенция спота")
        self._weak_cb.toggled.connect(self._on_filter_options_changed)
        self._closes_cb = QCheckBox(HIDE_CLOSES_LABEL)
        self._closes_cb.setToolTip(
            "Скрыть события и зоны закрытия позиций (−Лонг / −Шорт) на графике и в ленте"
        )
        self._closes_cb.toggled.connect(self._on_filter_options_changed)
        self._z_cb = QCheckBox("Z-score")
        self._z_cb.setToolTip("Показывать или скрывать подграфик Z-score")
        self._z_cb.setChecked(True)
        self._z_cb.toggled.connect(self._on_zscore_toggled)

        self._layers_btn = QPushButton("Слои ▾")
        self._layers_btn.setObjectName("FilterChip")
        self._layers_btn.setMinimumHeight(26)
        self._layers_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._layers_btn.setToolTip("Дополнительные слои графика")
        self._layers_menu = QMenu(self._layers_btn)
        for key, (config_key, label) in _LAYER_DEFAULTS.items():
            action = self._layers_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(bool(DEFAULT_CONFIG[config_key]))
            action.toggled.connect(
                lambda checked, layer=key: self._on_layer_toggled(layer, checked)
            )
            self._layer_actions[key] = action
        self._layers_menu.addSeparator()
        self._bg_menu = self._layers_menu.addMenu("Фон аномалий")
        self._bg_group = QActionGroup(self._bg_menu)
        self._bg_group.setExclusive(True)
        default_bg = str(DEFAULT_CONFIG.get("OI_ANOMALY_BG", "medium"))
        for mode, label in _ANOMALY_BG_OPTIONS:
            bg_action = self._bg_menu.addAction(f"Фон аномалий: {label}")
            bg_action.setCheckable(True)
            bg_action.setChecked(mode == default_bg)
            self._bg_group.addAction(bg_action)
            bg_action.triggered.connect(
                lambda _checked=False, value=mode: self._on_bg_selected(value)
            )
            self._bg_actions[mode] = bg_action
        self._layers_btn.clicked.connect(self._show_layers_menu)
        repolish(self._layers_btn)

        self._stats_btn = QPushButton("Статистика")
        self._stats_btn.setObjectName("SecondaryBtn")
        self._stats_btn.setFixedHeight(26)
        self._stats_btn.setToolTip(
            "Долгосрочная статистика сетапов по всей базе SQLite-архива"
        )
        self._stats_btn.clicked.connect(self._show_stats)

        self._legend_btn = QPushButton("? Легенда")
        self._legend_btn.setObjectName("SecondaryBtn")
        self._legend_btn.setFixedHeight(26)
        self._legend_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._legend_btn.setToolTip(
            "Справочник всех обозначений, слоёв и метрик инструмента"
        )
        self._legend_btn.clicked.connect(self._show_legend)

        self._feed_cb = QCheckBox("Лента")
        self._feed_cb.setToolTip(
            "Показывать правую панель «Лента аномалий» (при скрытии график на всю ширину)"
        )
        self._feed_cb.setChecked(True)
        self._feed_cb.toggled.connect(self._on_feed_toggled)

        # Строка 2: фильтры, инструменты и (справа) параметры расчёта.
        row2.addWidget(self._abs_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._weak_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._closes_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._z_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        sep2 = QFrame()
        sep2.setObjectName("SidebarDivider")
        sep2.setFixedWidth(1)
        sep2.setFixedHeight(18)
        row2.addWidget(sep2, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._layers_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._stats_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._legend_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._feed_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addStretch(1)

        self._toi_spin = QDoubleSpinBox()
        self._toi_spin.setRange(0.5, 6.0)
        self._toi_spin.setSingleStep(0.1)
        self._toi_spin.setDecimals(1)
        self._toi_spin.setFixedWidth(72)
        self._toi_spin.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._toi_spin.setToolTip("Минимальный Z-score изменения OI (в σ)")
        self._toi_spin.valueChanged.connect(self._on_spin_changed)
        toi_label = QLabel("Порог OI")
        toi_label.setObjectName("OiToolbarLabel")
        toi_label.setToolTip("Минимальный Z-score изменения OI (в σ)")
        row2.addWidget(toi_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._toi_spin, 0, Qt.AlignmentFlag.AlignVCenter)

        self._tdelta_spin = QDoubleSpinBox()
        self._tdelta_spin.setRange(0.5, 6.0)
        self._tdelta_spin.setSingleStep(0.1)
        self._tdelta_spin.setDecimals(1)
        self._tdelta_spin.setFixedWidth(72)
        self._tdelta_spin.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._tdelta_spin.setToolTip("Минимальный Z-score фьючерсной дельты (в σ)")
        self._tdelta_spin.valueChanged.connect(self._on_spin_changed)
        tdelta_label = QLabel("Порог Δ")
        tdelta_label.setObjectName("OiToolbarLabel")
        tdelta_label.setToolTip("Минимальный Z-score фьючерсной дельты (в σ)")
        row2.addWidget(tdelta_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._tdelta_spin, 0, Qt.AlignmentFlag.AlignVCenter)

        self._window_spin = QSpinBox()
        self._window_spin.setRange(15, 400)
        self._window_spin.setFixedWidth(72)
        self._window_spin.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._window_spin.setToolTip("Размер скользящего окна свечей N")
        self._window_spin.valueChanged.connect(self._on_spin_changed)
        window_label = QLabel("Окно")
        window_label.setObjectName("OiToolbarLabel")
        window_label.setToolTip("Размер скользящего окна свечей N")
        row2.addWidget(window_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._window_spin, 0, Qt.AlignmentFlag.AlignVCenter)

        self._depth_spin = QSpinBox()
        self._depth_spin.setRange(200, 3000)
        self._depth_spin.setSingleStep(100)
        self._depth_spin.setFixedWidth(84)
        self._depth_spin.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._depth_spin.setToolTip(
            "Глубина графика: сколько последних закрытых баров загружать и показывать "
            "(200…3000). Статистика и уровни считаются только по загруженной глубине."
        )
        self._depth_spin.valueChanged.connect(self._on_depth_changed)
        depth_label = QLabel(DEPTH_LABEL)
        depth_label.setObjectName("OiToolbarLabel")
        depth_label.setToolTip(self._depth_spin.toolTip())
        row2.addWidget(depth_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row2.addWidget(self._depth_spin, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(row2)

        # Вертикальное центрирование всех виджетов строк.
        for row in (row1, row2):
            for index in range(row.count()):
                widget = row.itemAt(index).widget()
                if widget is not None:
                    row.setAlignment(widget, Qt.AlignmentFlag.AlignVCenter)
        return bar


    # ==================== СОСТОЯНИЕ И ПАРАМЕТРЫ ====================

    @property
    def current_timeframe(self) -> str:
        return self._tf

    @property
    def current_params(self) -> RegimeParams:
        return self._params

    @property
    def bundle(self) -> RegimeBundle | None:
        return self._bundle

    def set_defaults(self, params: RegimeParams, refresh_sec: int) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._updating = True
        try:
            self._params = params
            self._refresh_sec = int(refresh_sec)
            self._set_timeframe_ui(params.timeframe)
            with QSignalBlocker(self._toi_spin):
                self._toi_spin.setValue(params.threshold_oi)
            with QSignalBlocker(self._tdelta_spin):
                self._tdelta_spin.setValue(params.threshold_delta)
            with QSignalBlocker(self._window_spin):
                self._window_spin.setValue(params.z_window)
            self._update_preset_state()
            self.chart.set_thresholds(params.threshold_oi, params.threshold_delta)
            self._restore_toolbar_state()
        finally:
            self._updating = False

    def _restore_toolbar_state(self) -> None:
        """Восстанавливает чекбоксы и фильтры из ConfigService без сигналов и записи на диск."""
        settings = self._config.current if self._config is not None else None
        only_absorption = (
            settings.oi_only_absorption
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_ONLY_ABSORPTION"])
        )
        hide_weak = (
            settings.oi_hide_weak_no_spot
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_HIDE_WEAK_NO_SPOT"])
        )
        show_z = (
            settings.oi_show_z_subplot
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_SHOW_Z_SUBPLOT"])
        )
        live_enabled = (
            settings.oi_live_enabled
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_LIVE_ENABLED"])
        )
        hide_closes = (
            bool(settings.oi_hide_closes)
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_HIDE_CLOSES"])
        )
        show_feed = (
            bool(settings.oi_show_feed)
            if settings is not None
            else bool(DEFAULT_CONFIG["OI_SHOW_FEED"])
        )
        depth = (
            int(settings.oi_visible_bars)
            if settings is not None
            else int(DEFAULT_CONFIG["OI_VISIBLE_BARS"])
        )
        z_window, resolved_toi, resolved_td = tf_profiles.resolve_for_tf(
            settings, self._tf
        )
        with QSignalBlocker(self._abs_cb):
            self._abs_cb.setChecked(bool(only_absorption))
        with QSignalBlocker(self._weak_cb):
            self._weak_cb.setChecked(bool(hide_weak))
        with QSignalBlocker(self._closes_cb):
            self._closes_cb.setChecked(bool(hide_closes))
        with QSignalBlocker(self._z_cb):
            self._z_cb.setChecked(bool(show_z))
        with QSignalBlocker(self._feed_cb):
            self._feed_cb.setChecked(bool(show_feed))
        self._apply_feed_visibility(bool(show_feed))
        with QSignalBlocker(self._depth_spin):
            self._depth_spin.setValue(max(200, min(3000, int(depth))))
        with QSignalBlocker(self._toi_spin):
            self._toi_spin.setValue(float(resolved_toi))
        with QSignalBlocker(self._tdelta_spin):
            self._tdelta_spin.setValue(float(resolved_td))
        with QSignalBlocker(self._window_spin):
            self._window_spin.setValue(int(z_window))
        self._update_preset_state()
        self.chart.set_thresholds(float(resolved_toi), float(resolved_td))
        self._params = replace(
            self._params,
            z_window=int(z_window),
            threshold_oi=round(float(resolved_toi), 2),
            threshold_delta=round(float(resolved_td), 2),
            visible_bars=int(depth),
        )
        self._update_auto_state()
        for key, (config_key, _label) in _LAYER_DEFAULTS.items():
            default = bool(DEFAULT_CONFIG[config_key])
            if settings is not None:
                value = bool(getattr(settings, _LAYER_SETTINGS_ATTR[key], default))
            else:
                value = default
            action = self._layer_actions.get(key)
            if action is not None:
                with QSignalBlocker(action):
                    action.setChecked(value)
        bg_mode = (
            str(settings.oi_anomaly_bg)
            if settings is not None
            else str(DEFAULT_CONFIG.get("OI_ANOMALY_BG", "medium"))
        )
        for mode, action in self._bg_actions.items():
            with QSignalBlocker(action):
                action.setChecked(mode == bg_mode)
        self.chart.set_show_zscore(bool(show_z))
        self._apply_layers()
        self._apply_filters()
        self._update_live_availability()
        with QSignalBlocker(self._live_cb):
            self._live_cb.setChecked(bool(live_enabled) and self._refresh_sec > 0)

    def set_live_checked(self, checked: bool) -> None:
        with QSignalBlocker(self._live_cb):
            self._live_cb.setChecked(bool(checked))

    def is_live_checked(self) -> bool:
        return self._live_cb.isChecked()

    def _update_live_availability(self) -> None:
        enabled = self._refresh_sec > 0
        self._live_cb.setEnabled(enabled)
        if not enabled:
            with QSignalBlocker(self._live_cb):
                self._live_cb.setChecked(False)
            self._live_cb.setToolTip("Автообновление отключено (OI_REFRESH_SEC = 0)")
        else:
            self._live_cb.setToolTip(
                f"Автообновление каждые {self._refresh_sec} сек (пауза вне вкладки)"
            )

    def set_refresh_sec(self, refresh_sec: int) -> None:
        self._refresh_sec = int(refresh_sec)
        self._update_live_availability()

    def _set_timeframe_ui(self, timeframe: str) -> None:
        tf = timeframe if timeframe in _TIMEFRAMES else "1h"
        self._tf = tf
        for key, btn in self._tf_buttons.items():
            btn.setProperty("active", key == tf)
            repolish(btn)

    def _on_tf_clicked(self, timeframe: str) -> None:
        if timeframe == self._tf:
            return
        self._set_timeframe_ui(timeframe)
        self._params = replace(self._params, timeframe=timeframe)
        settings = self._settings_snapshot()
        if tf_profiles.auto_enabled(settings):
            # Авто-профиль: подставляем профиль нового ТФ (или его ручной override).
            self._apply_values_to_spins(
                tf_profiles.resolve_for_tf(settings, timeframe), save=False
            )
        else:
            self._update_auto_state()
        self._save_toolbar_state()
        self.timeframe_changed.emit(timeframe)

    def _update_preset_state(self) -> None:
        toi = round(self._toi_spin.value(), 2)
        td = round(self._tdelta_spin.value(), 2)
        for key, _text, preset_toi, preset_td in _PRESETS:
            active = abs(toi - preset_toi) < 1e-6 and abs(td - preset_td) < 1e-6
            self._preset_buttons[key].setProperty("active", active)
            repolish(self._preset_buttons[key])

    def _apply_preset(self, key: str) -> None:
        preset = next((item for item in _PRESETS if item[0] == key), None)
        if preset is None:
            return
        _key, _text, toi, td = preset
        self._updating = True
        try:
            with QSignalBlocker(self._toi_spin):
                self._toi_spin.setValue(toi)
            with QSignalBlocker(self._tdelta_spin):
                self._tdelta_spin.setValue(td)
            self._update_preset_state()
        finally:
            self._updating = False
        self.chart.set_thresholds(toi, td)
        self._save_toolbar_state()
        self._params_timer.start()

    def _on_spin_changed(self, _value: float | int) -> None:
        if self._updating:
            return
        self._update_preset_state()
        self.chart.set_thresholds(self._toi_spin.value(), self._tdelta_spin.value())
        self._params_timer.start()
        self._save_timer.start()

    def _on_depth_changed(self, _value: int) -> None:
        if self._updating:
            return
        self._params_timer.start()
        self._save_timer.start()

    def _on_filter_options_changed(self, _checked: bool = False) -> None:
        if self._updating:
            return
        self._apply_filters()
        self._save_toolbar_state()
        self.filters_changed.emit()

    def current_stats_filters(self) -> tuple[bool, bool, bool]:
        """Активные UI-фильтры, синхронные с графиком/лентой/статистикой."""
        return (
            bool(self._abs_cb.isChecked()),
            bool(self._weak_cb.isChecked()),
            bool(self._closes_cb.isChecked()),
        )

    def _on_zscore_toggled(self, enabled: bool) -> None:
        self.chart.set_show_zscore(enabled)
        if self._updating:
            return
        self._save_toolbar_state()

    def _apply_feed_visibility(self, visible: bool) -> None:
        """Скрывает/показывает правую панель ленты; график занимает всю ширину."""
        panel = self._feed_panel
        if visible:
            if not panel.isHidden():
                return
            panel.show()
            if self._feed_sizes:
                self._splitter.setSizes(self._feed_sizes)
            return
        if panel.isHidden():
            return
        sizes = self._splitter.sizes()
        if len(sizes) == 2 and sizes[1] > 0:
            self._feed_sizes = sizes
        panel.hide()

    def _on_feed_toggled(self, checked: bool) -> None:
        self._apply_feed_visibility(bool(checked))
        if self._updating:
            return
        self._save_toolbar_state()

    def _show_layers_menu(self) -> None:
        self._layers_menu.exec(
            self._layers_btn.mapToGlobal(self._layers_btn.rect().bottomLeft())
        )

    def _on_layer_toggled(self, _key: str, _checked: bool) -> None:
        self._apply_layers()
        if self._updating:
            return
        self._save_toolbar_state()

    def _apply_layers(self) -> None:
        flags = {
            key: bool(action.isChecked()) for key, action in self._layer_actions.items()
        }
        self.chart.set_overlays(
            show_multi_bar=flags.get("multi_bar", False),
            show_trap_levels=flags.get("trap_levels", False),
            show_spot_z=flags.get("spot_z", False),
            show_standalone_absorption=flags.get("standalone", False),
        )
        self.chart.set_anomaly_background(self._bg_mode_from_actions())

    def _bg_mode_from_actions(self) -> str:
        for mode, action in self._bg_actions.items():
            if action.isChecked():
                return mode
        settings = self._settings_snapshot()
        if settings is not None:
            return str(settings.oi_anomaly_bg)
        return str(DEFAULT_CONFIG.get("OI_ANOMALY_BG", "medium"))

    def _on_bg_selected(self, mode: str) -> None:
        """Выбор интенсивности фоновых полос аномалий в подменю «Слои»."""
        for key, action in self._bg_actions.items():
            with QSignalBlocker(action):
                action.setChecked(key == mode)
        self.chart.set_anomaly_background(mode)
        if self._updating:
            return
        self._save_toolbar_state()

    def _show_stats(self) -> None:
        if self._stats_dialog is None:
            self._stats_dialog = OutcomeStatsDialog(self)
        self._stats_dialog.set_bundle(self._bundle, self._filters_text())
        self._stats_dialog.show()
        self._stats_dialog.raise_()
        self._stats_dialog.activateWindow()

    def _filters_text(self) -> str:
        """Короткое описание активных фильтров/порогов для шапки статистики."""
        active: list[str] = []
        if self._abs_cb.isChecked():
            active.append("Только с Поглощением")
        if self._weak_cb.isChecked():
            active.append("Скрыть слабые без Спота")
        if self._closes_cb.isChecked():
            active.append(HIDE_CLOSES_LABEL)
        filters_part = "; ".join(active) if active else "нет"
        preset_part = (
            f"порог OI {self._toi_spin.value():.1f}σ / Δ {self._tdelta_spin.value():.1f}σ"
        )
        return f"{filters_part} · {preset_part}"

    def _show_legend(self) -> None:
        """Открывает немодальный справочник обозначений, не блокируя график."""
        if self._legend_dialog is None:
            self._legend_dialog = OIRegimeLegendDialog(self)
        self._legend_dialog.show()
        self._legend_dialog.raise_()
        self._legend_dialog.activateWindow()

    def _settings_snapshot(self):
        """Текущий снимок настроек (или None, если страница создана без ConfigService)."""
        return self._config.current if self._config is not None else None

    def _overrides_payload(self) -> dict[str, dict[str, float]]:
        """Override-словарь с учётом текущих значений спинеров (только текущий ТФ)."""
        settings = self._settings_snapshot()
        current = settings.oi_tf_profile_overrides if settings is not None else {}
        z_window = int(self._window_spin.value())
        toi = round(float(self._toi_spin.value()), 2)
        td = round(float(self._tdelta_spin.value()), 2)
        if tf_profiles.matches_profile(settings, self._tf, z_window, toi, td):
            return tf_profiles.without_override(current, self._tf)
        return tf_profiles.with_override(current, self._tf, z_window, toi, td)

    def _apply_values_to_spins(
        self, values: tuple[int, float, float], *, save: bool = True
    ) -> None:
        """Ставит окно/пороги в спинеры без сигналов и (опционально) сохраняет состояние."""
        z_window, toi, td = values
        self._updating = True
        try:
            with QSignalBlocker(self._window_spin):
                self._window_spin.setValue(int(z_window))
            with QSignalBlocker(self._toi_spin):
                self._toi_spin.setValue(float(toi))
            with QSignalBlocker(self._tdelta_spin):
                self._tdelta_spin.setValue(float(td))
            self._update_preset_state()
            self.chart.set_thresholds(float(toi), float(td))
        finally:
            self._updating = False
        self._params = replace(
            self._params,
            z_window=int(z_window),
            threshold_oi=round(float(toi), 2),
            threshold_delta=round(float(td), 2),
        )
        self._update_auto_state()
        if save:
            self._save_toolbar_state()

    def _update_auto_state(self) -> None:
        """Подсветка чипа «Авто»: активен, когда авто-профиль включён и нет override ТФ."""
        settings = self._settings_snapshot()
        active = tf_profiles.auto_enabled(settings) and not tf_profiles.has_override(
            settings, self._tf
        )
        self._auto_btn.setProperty("active", active)
        if settings is None or active:
            tip = "Авто-профиль ТФ: окно и пресет подставляются под таймфрейм"
        else:
            tip = f"Ручной override для {self._tf}: нажмите, чтобы вернуть авто-профиль"
        self._auto_btn.setToolTip(tip)
        repolish(self._auto_btn)

    def _on_auto_clicked(self) -> None:
        """«Авто»: очищает ручной override текущего ТФ и возвращает профиль ТФ."""
        settings = self._settings_snapshot()
        current = settings.oi_tf_profile_overrides if settings is not None else {}
        overrides = tf_profiles.without_override(current, self._tf)
        self._apply_values_to_spins(
            tf_profiles.profile_values(settings, self._tf), save=False
        )
        self._save_toolbar_state(
            {"OI_TF_AUTO_PROFILE": True, "OI_TF_PROFILE_OVERRIDES": overrides}
        )
        self.toast_requested.emit(f"Авто-профиль для {self._tf} применён")

    def _toolbar_state_payload(self) -> dict[str, object]:
        """Актуальное состояние тулбара в формате ключей config.json."""
        payload: dict[str, object] = {
            "OI_DEFAULT_TIMEFRAME": self._tf,
            "OI_THRESHOLD_OI": round(float(self._toi_spin.value()), 2),
            "OI_THRESHOLD_DELTA": round(float(self._tdelta_spin.value()), 2),
            "OI_Z_WINDOW": int(self._window_spin.value()),
            "OI_VISIBLE_BARS": int(self._depth_spin.value()),
            "OI_ONLY_ABSORPTION": self._abs_cb.isChecked(),
            "OI_HIDE_WEAK_NO_SPOT": self._weak_cb.isChecked(),
            "OI_HIDE_CLOSES": self._closes_cb.isChecked(),
            "OI_SHOW_Z_SUBPLOT": self._z_cb.isChecked(),
            "OI_SHOW_FEED": self._feed_cb.isChecked(),
            "OI_LIVE_ENABLED": self._live_cb.isChecked(),
            "OI_TF_PROFILE_OVERRIDES": self._overrides_payload(),
            "OI_ANOMALY_BG": self._bg_mode_from_actions(),
        }
        for key, (config_key, _label) in _LAYER_DEFAULTS.items():
            action = self._layer_actions.get(key)
            payload[config_key] = (
                bool(action.isChecked())
                if action is not None
                else bool(DEFAULT_CONFIG[config_key])
            )
        return payload

    def _save_toolbar_state(self, extra: dict[str, object] | None = None) -> None:
        """Тихо сохраняет состояние тулбара в config.json (без toast и спама в логах)."""
        if self._config is None:
            return
        payload = self._toolbar_state_payload()
        if extra:
            payload.update(extra)
        try:
            self._config.patch_raw(payload)
        except Exception:
            log.warning("Не удалось сохранить состояние тулбара OI Regime", exc_info=True)
        self._update_auto_state()

    def _reset_toolbar_defaults(self) -> None:
        """Сбрасывает тулбар к дефолтам и возвращает авто-профиль для ТФ по умолчанию."""
        self._params_timer.stop()
        self._save_timer.stop()
        old_tf = self._tf
        default_tf = str(DEFAULT_CONFIG["OI_DEFAULT_TIMEFRAME"])
        settings = self._settings_snapshot()
        default_window, default_toi, default_tdelta = tf_profiles.profile_values(
            settings, default_tf
        )
        default_depth = int(DEFAULT_CONFIG["OI_VISIBLE_BARS"])

        self._updating = True
        try:
            self._set_timeframe_ui(default_tf)
            self._params = replace(
                self._params, timeframe=default_tf, visible_bars=default_depth
            )
            with QSignalBlocker(self._toi_spin):
                self._toi_spin.setValue(default_toi)
            with QSignalBlocker(self._tdelta_spin):
                self._tdelta_spin.setValue(default_tdelta)
            with QSignalBlocker(self._window_spin):
                self._window_spin.setValue(default_window)
            with QSignalBlocker(self._depth_spin):
                self._depth_spin.setValue(default_depth)
            with QSignalBlocker(self._abs_cb):
                self._abs_cb.setChecked(bool(DEFAULT_CONFIG["OI_ONLY_ABSORPTION"]))
            with QSignalBlocker(self._weak_cb):
                self._weak_cb.setChecked(bool(DEFAULT_CONFIG["OI_HIDE_WEAK_NO_SPOT"]))
            with QSignalBlocker(self._closes_cb):
                self._closes_cb.setChecked(bool(DEFAULT_CONFIG["OI_HIDE_CLOSES"]))
            with QSignalBlocker(self._z_cb):
                self._z_cb.setChecked(bool(DEFAULT_CONFIG["OI_SHOW_Z_SUBPLOT"]))
            with QSignalBlocker(self._feed_cb):
                self._feed_cb.setChecked(bool(DEFAULT_CONFIG["OI_SHOW_FEED"]))
            self._apply_feed_visibility(bool(DEFAULT_CONFIG["OI_SHOW_FEED"]))
            self.chart.set_show_zscore(self._z_cb.isChecked())
            self.chart.set_thresholds(float(default_toi), float(default_tdelta))
            for key, (config_key, _label) in _LAYER_DEFAULTS.items():
                action = self._layer_actions.get(key)
                if action is not None:
                    with QSignalBlocker(action):
                        action.setChecked(bool(DEFAULT_CONFIG[config_key]))
            default_bg = str(DEFAULT_CONFIG.get("OI_ANOMALY_BG", "medium"))
            for mode, action in self._bg_actions.items():
                with QSignalBlocker(action):
                    action.setChecked(mode == default_bg)
            self._apply_layers()
            self._update_preset_state()
            self._update_live_availability()
            with QSignalBlocker(self._live_cb):
                self._live_cb.setChecked(
                    bool(DEFAULT_CONFIG["OI_LIVE_ENABLED"]) and self._refresh_sec > 0
                )
        finally:
            self._updating = False

        self._save_toolbar_state(
            {"OI_TF_AUTO_PROFILE": True, "OI_TF_PROFILE_OVERRIDES": {}}
        )
        self._apply_filters()
        self._emit_params()
        self.defaults_reset.emit(old_tf != default_tf)
        self.toast_requested.emit("Параметры OI & Delta Regime сброшены к дефолтам")

    def _emit_params(self) -> None:
        self._params = replace(
            self._params,
            threshold_oi=round(self._toi_spin.value(), 2),
            threshold_delta=round(self._tdelta_spin.value(), 2),
            z_window=int(self._window_spin.value()),
            visible_bars=int(self._depth_spin.value()),
        )
        self.chart.set_thresholds(self._params.threshold_oi, self._params.threshold_delta)
        self.params_changed.emit(
            {
                "threshold_oi": self._params.threshold_oi,
                "threshold_delta": self._params.threshold_delta,
                "z_window": self._params.z_window,
                "visible_bars": self._params.visible_bars,
            }
        )


    # ==================== ДАННЫЕ И СТАТУС ====================

    def stop_timers(self) -> None:
        """Останавливает все QTimer страницы (вызывается при shutdown инструмента)."""
        for timer in (self._params_timer, self._save_timer):
            if timer.isActive():
                timer.stop()

    def clear_data(self) -> None:
        """Очищает график/ленту/плашки при смене тикера (до прихода новых данных)."""
        self._bundle = None
        self.chart.clear()
        self.feed.set_events([], total_count=0)
        self._update_atr_badge(None)
        self._update_archive_badge(None)

    def apply_bundle(self, bundle: RegimeBundle) -> None:
        old_key = (self._bundle.symbol, self._bundle.timeframe) if self._bundle else None
        new_key = (bundle.symbol, bundle.timeframe)
        self._bundle = bundle
        self._params = bundle.params
        self.chart.set_bundle(bundle, reset_view=old_key != new_key or old_key is None)
        self.feed.set_tz_offset(bundle.params.tz_offset_hours)
        self._apply_filters()
        self._update_atr_badge(bundle)
        self._update_archive_badge(bundle)
        if self._stats_dialog is not None and self._stats_dialog.isVisible():
            self._stats_dialog.set_bundle(bundle, self._filters_text())
        self._set_status(
            f"{bundle.sources_label} · {bundle.updated_at}",
            "warn" if bundle.warnings else "ok",
            warnings=bundle.warnings,
        )
        self._refresh_btn.setEnabled(True)

    def set_loading(self, stage: str = "Загрузка...", *, reset_atr: bool = True) -> None:
        """Переводит страницу в состояние загрузки.

        ``reset_atr=False`` используется для тихого (фонового) Live-обновления: уже
        показанный ATR(14) не мигает на «—», пока не придёт новый отчёт.
        """
        self.set_status_text(stage, "loading")
        self._refresh_btn.setEnabled(False)
        if reset_atr:
            self._update_atr_badge(None)

    def _update_atr_badge(self, bundle: RegimeBundle | None) -> None:
        """Компактная плашка текущего Wilder ATR(14) во второй строке тулбара."""
        atr = bundle.current_atr14 if bundle is not None else None
        pct = bundle.current_atr14_pct if bundle is not None else None
        if atr is None:
            self._atr_lbl.setText("ATR(14): —")
            self._atr_lbl.setToolTip(
                "Wilder ATR(14) по закрытым свечам появится после загрузки данных"
            )
            return
        suffix = f" ({pct:.2f}%)" if pct is not None else ""
        self._atr_lbl.setText(f"ATR(14): {_fmt_atr_price(atr)}{suffix}")
        self._atr_lbl.setToolTip(
            "Wilder ATR(14) по закрытым свечам · "
            + (f"{pct:.2f}% от цены" if pct is not None else "процент от цены недоступен")
        )

    def _update_archive_badge(self, bundle: RegimeBundle | None) -> None:
        """Ненавязчивая строка OI-архива: с какой даты копится и сколько баров с OI."""
        cov = bundle.archive_coverage if bundle is not None else None
        stats = bundle.setup_stats if bundle is not None else None
        first = cov.first_oi_ts_ms if cov is not None else (
            stats.first_oi_ts_ms if stats is not None else None
        )
        last = cov.last_oi_ts_ms if cov is not None else (
            stats.last_oi_ts_ms if stats is not None else None
        )
        oi_bars = cov.oi_bars if cov is not None else (
            stats.oi_bars if stats is not None else 0
        )
        total = cov.total_bars if cov is not None else (
            stats.generated_bars if stats is not None else 0
        )
        if first is None:
            self._archive_lbl.setText("Архив: —")
            self._archive_lbl.setToolTip(
                "OI-архив SQLite пуст — статистика появится после накопления баров с OI"
            )
            return
        first_text = datetime.fromtimestamp(
            max(0, int(first)) / 1000.0, tz=timezone.utc
        ).strftime("%d.%m.%Y")
        last_text = (
            datetime.fromtimestamp(max(0, int(last)) / 1000.0, tz=timezone.utc).strftime(
                "%d.%m.%Y"
            )
            if last is not None
            else "—"
        )
        self._archive_lbl.setText(f"Архив: {int(oi_bars)}б")
        self._archive_lbl.setToolTip(
            f"OI-архив SQLite: с {first_text} по {last_text} · закрытых баров с OI: "
            f"{oi_bars} · всего закрытых баров в архиве: {total}"
        )

    def set_error(self, message: str) -> None:
        self._set_status(f"Ошибка: {message}", "error", warnings=[message])
        self._refresh_btn.setEnabled(True)

    def set_status_text(self, text: str, state: str = "ok", warnings: list[str] | None = None) -> None:
        if state == "loading" and "агрузка" in text:
            text = "Загрузка..."
        self._set_status(text, state, warnings=warnings)

    @property
    def status_state(self) -> str:
        return str(self._status_lbl.property("state") or "")

    def _set_status(
        self, text: str, state: str, warnings: list[str] | None = None
    ) -> None:
        self._status_lbl.setText(text)
        self._status_lbl.setProperty("state", state)
        self._status_lbl.setToolTip("\n".join(warnings or []))
        repolish(self._status_lbl)

    def _filtered_events(self) -> list[AnomalyEvent]:
        if self._bundle is None:
            return []
        only_absorption = self._abs_cb.isChecked()
        hide_weak = self._weak_cb.isChecked()
        hide_closes = self._closes_cb.isChecked()
        result: list[AnomalyEvent] = []
        for event in self._bundle.events:
            if only_absorption and not event.is_absorption:
                continue
            if hide_weak and event.spot_status not in (
                SPOT_STATUS_SYNC,
                SPOT_STATUS_DIV,
            ):
                continue
            if hide_closes and event.regime_key in CLOSE_REGIME_KEYS:
                continue
            result.append(event)
        return result

    def _apply_filters(self, _checked: bool | None = None) -> None:
        self.chart.set_filters(
            self._abs_cb.isChecked(),
            self._weak_cb.isChecked(),
            self._closes_cb.isChecked(),
        )
        total = len(self._bundle.events) if self._bundle is not None else 0
        self.feed.set_events(self._filtered_events(), total_count=total)

    def _on_live_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        self._save_toolbar_state()
        self.live_toggled.emit(bool(checked))

    # ==================== ВИДИМОСТЬ ====================

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().hideEvent(event)
        self.visibility_changed.emit(False)
        if self._params_timer.isActive():
            self._params_timer.stop()
            self._emit_params()

