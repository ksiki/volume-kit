"""Страница инструмента CVD & OI Flow: тулбар и многопанельный график."""

from __future__ import annotations

import logging
import time
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.core.config import DEFAULT_CONFIG, ConfigService
from app.core.paths import DRAWINGS_PATH
from app.services.cvd_oi_flow.models import DashboardBundle, DashboardParams
from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart
from app.tools.cvd_oi_flow.drawing_storage import DrawingsRepository
from app.tools.cvd_oi_flow.drawings import (
    TOOL_CURSOR,
    TOOL_HLINE,
    TOOL_TREND,
    TOOL_VLINE,
)
from app.tools.cvd_oi_flow.labels import (
    PANEL_ORDER,
    PANEL_TITLES,
    fmt_countdown,
    fmt_rate,
    format_utc_time,
)
from app.ui.widgets import prepare_combo_box, repolish

log = logging.getLogger(__name__)

SAVE_DEBOUNCE_MS = 300
_TIMEFRAMES = ("5m", "15m", "1h", "4h")
_CVD_MODES = ("window", "visible", "utc", "week")
_PANEL_CONFIG_KEYS: dict[str, str] = {
    "price": "CVD_SHOW_PRICE",
    "oi": "CVD_SHOW_OI",
    "spot_cvd": "CVD_SHOW_SPOT_CVD",
    "fut_cvd": "CVD_SHOW_FUT_CVD",
    "funding": "CVD_SHOW_FUNDING",
    "basis": "CVD_SHOW_BASIS",
}
_PANEL_CFG_ATTRS: dict[str, str] = {
    "CVD_SHOW_PRICE": "cvd_show_price",
    "CVD_SHOW_OI": "cvd_show_oi",
    "CVD_SHOW_SPOT_CVD": "cvd_show_spot_cvd",
    "CVD_SHOW_FUT_CVD": "cvd_show_fut_cvd",
    "CVD_SHOW_FUNDING": "cvd_show_funding",
    "CVD_SHOW_BASIS": "cvd_show_basis",
}


class CvdOiFlowPage(QWidget):
    """Компактный тулбар + синхронизированный многопанельный график."""

    refresh_requested = Signal()
    timeframe_changed = Signal(str)
    cvd_mode_changed = Signal(str)
    live_toggled = Signal(bool)
    visibility_changed = Signal(bool)
    defaults_reset = Signal(bool)  # True, если ТФ изменился
    toast_requested = Signal(str)
    state_saved = Signal()

    def __init__(
        self,
        params: DashboardParams,
        refresh_sec: int = 60,
        parent: QWidget | None = None,
        config: ConfigService | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._params = params
        self._bundle: DashboardBundle | None = None
        self._updating = False
        self._refresh_sec = int(refresh_sec)
        self._tf = params.timeframe
        self._page_visible = False
        self._panel_actions: dict[str, QAction] = {}
        self._panel_weights: dict[str, float] = self._default_panel_weights()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self._save_toolbar_state)

        self._funding_timer = QTimer(self)
        self._funding_timer.setInterval(1000)
        self._funding_timer.timeout.connect(self._on_funding_tick)

        self._build_ui()
        self.set_defaults(params, refresh_sec)

    # ==================== ПОСТРОЕНИЕ ====================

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

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Персистентное хранилище рисунков: только в приложении (config передан),
        # в тестах с config=None график остаётся полностью in-memory.
        self._drawing_storage: DrawingsRepository | None = (
            DrawingsRepository(DRAWINGS_PATH) if self._config is not None else None
        )
        self.chart = CvdOiFlowChart(drawing_storage=self._drawing_storage)
        self.chart.panel_weights_changed.connect(self._on_panel_weights_changed)
        root.addWidget(self._build_toolbar())
        self.chart.tool_mode_changed.connect(self._on_chart_tool_mode_changed)
        self.chart.drawings_changed.connect(self._update_clear_button)

        panel = QFrame()
        panel.setObjectName("OiChartPanel")
        panel_lay = QVBoxLayout(panel)
        panel_lay.setContentsMargins(0, 0, 0, 0)
        panel_lay.addWidget(self.chart)
        root.addWidget(panel, 1)

    def _make_display_combo(
        self, items: list[tuple[str, str]], handler=None
    ) -> QComboBox:
        """Компактный QComboBox, который не обрезает русские подписи."""
        combo = QComboBox()
        prepare_combo_box(combo)
        for text, data in items:
            combo.addItem(text, data)
        combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        combo.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        combo.setMinimumWidth(max(84, combo.sizeHint().width()))
        combo.currentIndexChanged.connect(handler or self._on_display_changed)
        return combo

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
            btn.clicked.connect(
                lambda _checked=False, value=tf: self._on_tf_clicked(value)
            )
            self._tf_buttons[tf] = btn
            row1.addWidget(btn)

        sep1 = QFrame()
        sep1.setObjectName("SidebarDivider")
        sep1.setFixedWidth(1)
        sep1.setFixedHeight(20)
        row1.addWidget(sep1)

        cvd_label = QLabel("CVD")
        cvd_label.setObjectName("OiToolbarLabel")
        row1.addWidget(cvd_label)
        self._cvd_anchor_combo = self._make_display_combo(
            [
                ("Окно", "window"),
                ("Видимое", "visible"),
                ("День UTC", "utc"),
                ("Неделя UTC", "week"),
            ],
            handler=self._on_cvd_mode_combo_changed,
        )
        self._cvd_anchor_combo.setToolTip(
            "Якорь CVD: Окно — от первого загруженного бара; Видимое — от первого "
            "бара видимой области; День/Неделя UTC — сброс в 00:00 UTC"
        )
        row1.addWidget(self._cvd_anchor_combo)

        sep2 = QFrame()
        sep2.setObjectName("SidebarDivider")
        sep2.setFixedWidth(1)
        sep2.setFixedHeight(20)
        row1.addWidget(sep2)

        price_label = QLabel("Цена")
        price_label.setObjectName("OiToolbarLabel")
        row1.addWidget(price_label)
        self._price_combo = self._make_display_combo(
            [("Свечи", "candles"), ("Линия", "line")]
        )
        row1.addWidget(self._price_combo)

        oi_label = QLabel("OI")
        oi_label.setObjectName("OiToolbarLabel")
        row1.addWidget(oi_label)
        self._oi_combo = self._make_display_combo(
            [("Линия", "line"), ("ΔOI", "delta"), ("Линия + ΔOI", "line_delta")]
        )
        row1.addWidget(self._oi_combo)

        self._panels_btn = QPushButton("Панели ▾")
        self._panels_btn.setObjectName("FilterChip")
        self._panels_btn.setMinimumHeight(26)
        self._panels_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._panels_menu = QMenu(self._panels_btn)
        for key in PANEL_ORDER:
            action = self._panels_menu.addAction(PANEL_TITLES.get(key, key))
            action.setCheckable(True)
            action.setChecked(True)
            action.toggled.connect(
                lambda checked, panel_key=key: self._on_panel_toggled(
                    panel_key, checked
                )
            )
            self._panel_actions[key] = action
        self._panels_btn.clicked.connect(self._show_panels_menu)
        repolish(self._panels_btn)
        row1.addWidget(self._panels_btn)

        self._layers_btn = QPushButton("Слои ▾")
        self._layers_btn.setObjectName("FilterChip")
        self._layers_btn.setMinimumHeight(26)
        self._layers_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._layers_menu = QMenu(self._layers_btn)
        self._bar_delta_action = self._layers_menu.addAction("Bar Delta (Δ бара)")
        self._bar_delta_action.setCheckable(True)
        self._bar_delta_action.setChecked(
            bool(DEFAULT_CONFIG["CVD_SHOW_BAR_DELTA"])
        )
        self._bar_delta_action.toggled.connect(self._on_display_changed)
        self._oi_exchanges_action = self._layers_menu.addAction("Биржи OI")
        self._oi_exchanges_action.setCheckable(True)
        self._oi_exchanges_action.setToolTip(
            "Показывать Binance/Bybit/OKX OI. В режиме линии кривые переводятся "
            "в % изменения; в USD-режиме — только биржи с нативным USD OI"
        )
        self._oi_exchanges_action.toggled.connect(self._on_display_changed)
        self._oi_unit_action = self._layers_menu.addAction("OI в USD ($)")
        self._oi_unit_action.setCheckable(True)
        self._oi_unit_action.setToolTip(
            "Единицы панели OI: базовая монета или нативный USD-ноционал "
            "(Binance + OKX; Bybit history USD не отдаёт)"
        )
        self._oi_unit_action.toggled.connect(self._on_display_changed)
        self._regime_action = self._layers_menu.addAction("Режим OI (лента)")
        self._regime_action.setCheckable(True)
        self._regime_action.setToolTip(
            "Строго причинная 5px лента режима потока рынка внизу панели Price "
            "(Long Build / Short Build / Short Cover / Long Flush)"
        )
        self._regime_action.toggled.connect(self._on_display_changed)
        self._absorption_action = self._layers_menu.addAction("Абсорбция")
        self._absorption_action.setCheckable(True)
        self._absorption_action.setToolTip(
            "Ромбы абсорбции на панели Price: тяжёлая агрессия при "
            "остановившемся теле свечи или rejection/trap-закрытии"
        )
        self._absorption_action.toggled.connect(self._on_display_changed)
        self._layers_btn.clicked.connect(self._show_layers_menu)
        repolish(self._layers_btn)
        row1.addWidget(self._layers_btn)


        row1.addStretch(1)

        # Статус-бейдж и Live вынесены в row2: row1 должен помещаться в 1000px.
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

        self._refresh_btn = QPushButton("↻")
        self._refresh_btn.setObjectName("SecondaryBtn")
        self._refresh_btn.setFixedHeight(28)
        self._refresh_btn.setMinimumWidth(30)
        self._refresh_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._refresh_btn.setToolTip(
            "Обновить данные полностью: Binance Futures/Spot, OI (Binance/Bybit/OKX) "
            "и funding.\nOKX отдаёт только последние ~1440 баров на период "
            "(15m — ~15 дней, 1h — ~60 дней): глубже истории у API нет."
        )
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)

        self._reset_btn = QPushButton("↺")
        self._reset_btn.setObjectName("SecondaryBtn")
        self._reset_btn.setFixedHeight(28)
        self._reset_btn.setMinimumWidth(30)
        self._reset_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._reset_btn.setToolTip(
            "Сбросить режимы, слои и панели CVD & OI Flow к значениям по умолчанию"
        )
        self._reset_btn.clicked.connect(self._reset_toolbar_defaults)

        row1.addWidget(self._refresh_btn)
        row1.addWidget(self._reset_btn)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)
        self._funding_lbl = QLabel("Funding: —")
        self._funding_lbl.setObjectName("OiAtrBadge")
        self._funding_lbl.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )
        row2.addWidget(self._funding_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        sep3 = QFrame()
        sep3.setObjectName("SidebarDivider")
        sep3.setFixedWidth(1)
        sep3.setFixedHeight(20)
        row2.addWidget(sep3)

        # Stage 4/5A: компактные чипы инструментов рисования.
        # Линейка потока рынка — СКМ-клик/драг, Shift+ЛКМ-драг или клавиша M
        # (отдельный чип убран для экономии ширины row2).
        self._tool_buttons: dict[str, QPushButton] = {}
        for mode, text, tip in (
            (TOOL_CURSOR, "Курсор", "Выбор и перетаскивание рисунков (Esc)"),
            (
                TOOL_HLINE,
                "Уровень",
                (
                    "Горизонтальный уровень на панели (H). Линейка: СКМ-клик/драг, "
                    "Shift+ЛКМ-драг или M"
                ),
            ),
            (TOOL_TREND, "Тренд", "Трендовая линия по двум точкам (T)"),
            (TOOL_VLINE, "Вертикаль", "Вертикальная линия на все панели (V)"),
        ):
            btn = self._make_chip(text, tip)
            btn.setProperty("active", mode == TOOL_CURSOR)
            repolish(btn)
            btn.clicked.connect(
                lambda _checked=False, value=mode: self._on_tool_clicked(value)
            )
            self._tool_buttons[mode] = btn
            row2.addWidget(btn)

        row2.addStretch(1)

        row2.addWidget(self._status_lbl)
        row2.addWidget(self._live_cb)

        self._undo_btn = QPushButton("↶")
        self._undo_btn.setObjectName("SecondaryBtn")
        self._undo_btn.setFixedHeight(26)
        self._undo_btn.setFixedWidth(32)
        self._undo_btn.setToolTip("Отменить последнее изменение рисунков (Ctrl+Z)")
        self._undo_btn.setEnabled(False)
        self._undo_btn.clicked.connect(self._on_undo_clicked)
        row2.addWidget(self._undo_btn)

        self._redo_btn = QPushButton("↷")
        self._redo_btn.setObjectName("SecondaryBtn")
        self._redo_btn.setFixedHeight(26)
        self._redo_btn.setFixedWidth(32)
        self._redo_btn.setToolTip("Повторить отменённое изменение (Ctrl+Y / Ctrl+Shift+Z)")
        self._redo_btn.setEnabled(False)
        self._redo_btn.clicked.connect(self._on_redo_clicked)
        row2.addWidget(self._redo_btn)

        self._clear_drawings_btn = QPushButton("Очистить")
        self._clear_drawings_btn.setObjectName("SecondaryBtn")
        self._clear_drawings_btn.setFixedHeight(26)
        self._clear_drawings_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._clear_drawings_btn.setToolTip(
            "Удалить все рисунки и линейку по текущему символу"
        )
        self._clear_drawings_btn.setEnabled(False)
        self._clear_drawings_btn.clicked.connect(self.chart.clear_drawings)
        row2.addWidget(self._clear_drawings_btn)
        outer.addLayout(row2)
        self._update_clear_button()
        return bar

    # ==================== СОСТОЯНИЕ / ПАРАМЕТРЫ ====================

    @property
    def current_timeframe(self) -> str:
        return self._tf

    @property
    def current_params(self) -> DashboardParams:
        return self._params

    @property
    def bundle(self) -> DashboardBundle | None:
        return self._bundle

    def _cfg_bool(self, attr: str, key: str) -> bool:
        settings = self._config.current if self._config is not None else None
        if settings is not None:
            return bool(getattr(settings, attr, DEFAULT_CONFIG[key]))
        return bool(DEFAULT_CONFIG[key])

    def _cfg_str(self, attr: str, key: str) -> str:
        settings = self._config.current if self._config is not None else None
        if settings is not None:
            return str(getattr(settings, attr, DEFAULT_CONFIG[key]))
        return str(DEFAULT_CONFIG[key])

    @staticmethod
    def _default_panel_weights() -> dict[str, float]:
        defaults = DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"]
        return {key: float(defaults[key]) for key in PANEL_ORDER}

    def _cfg_panel_weights(self) -> dict[str, float]:
        settings = self._config.current if self._config is not None else None
        if settings is not None:
            raw = getattr(settings, "cvd_panel_weights", None)
            if isinstance(raw, dict) and raw:
                defaults = DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"]
                return {
                    key: float(raw.get(key, defaults[key]))
                    for key in PANEL_ORDER
                }
        return self._default_panel_weights()

    def set_defaults(self, params: DashboardParams, refresh_sec: int) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._updating = True
        try:
            self._params = params
            self._refresh_sec = int(refresh_sec)
            self._set_timeframe_ui(params.timeframe)
            self._set_cvd_mode_ui(params.cvd_mode)
            price_mode = self._cfg_str("cvd_price_mode", "CVD_PRICE_MODE")
            oi_mode = self._cfg_str("cvd_oi_mode", "CVD_OI_MODE")
            self._set_combo_data(self._price_combo, price_mode)
            self._set_combo_data(self._oi_combo, oi_mode)
            with QSignalBlocker(self._oi_exchanges_action):
                self._oi_exchanges_action.setChecked(
                    self._cfg_bool(
                        "cvd_oi_show_exchanges", "CVD_OI_SHOW_EXCHANGES"
                    )
                )
            with QSignalBlocker(self._bar_delta_action):
                self._bar_delta_action.setChecked(
                    self._cfg_bool("cvd_show_bar_delta", "CVD_SHOW_BAR_DELTA")
                )
            with QSignalBlocker(self._oi_unit_action):
                self._oi_unit_action.setChecked(
                    self._cfg_str("cvd_oi_unit", "CVD_OI_UNIT").strip().lower()
                    == "usd"
                )
            with QSignalBlocker(self._regime_action):
                self._regime_action.setChecked(
                    self._cfg_bool("cvd_show_regime", "CVD_SHOW_REGIME")
                )
            with QSignalBlocker(self._absorption_action):
                self._absorption_action.setChecked(
                    self._cfg_bool("cvd_show_absorption", "CVD_SHOW_ABSORPTION")
                )
            self._panel_weights = self._cfg_panel_weights()
            for key, action in self._panel_actions.items():
                config_key = _PANEL_CONFIG_KEYS[key]
                with QSignalBlocker(action):
                    action.setChecked(
                        bool(
                            self._cfg_bool(
                                _PANEL_CFG_ATTRS[config_key],
                                config_key,
                            )
                        )
                    )
            self._apply_chart_display()
            self._update_live_availability()
            with QSignalBlocker(self._live_cb):
                self._live_cb.setChecked(
                    self._cfg_bool("cvd_live_enabled", "CVD_LIVE_ENABLED")
                    and self._refresh_sec > 0
                )
        finally:
            self._updating = False
        self._update_funding_badge()
        self._sync_funding_timer()


    @staticmethod
    def _set_combo_data(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        with QSignalBlocker(combo):
            combo.setCurrentIndex(max(index, 0))

    def _set_timeframe_ui(self, timeframe: str) -> None:
        tf = timeframe if timeframe in _TIMEFRAMES else "1h"
        self._tf = tf
        for key, btn in self._tf_buttons.items():
            btn.setProperty("active", key == tf)
            repolish(btn)

    def _set_cvd_mode_ui(self, mode: str) -> None:
        clean = mode if mode in _CVD_MODES else "window"
        self._set_combo_data(self._cvd_anchor_combo, clean)

    def _panel_visibility(self) -> dict[str, bool]:
        return {
            key: bool(action.isChecked())
            for key, action in self._panel_actions.items()
        }

    def _apply_chart_display(self) -> None:
        price_mode = str(self._price_combo.currentData() or "candles")
        oi_mode = str(self._oi_combo.currentData() or "line")
        self.chart.set_display_modes(
            price_mode=price_mode,
            oi_mode=oi_mode,
            oi_show_exchanges=self._oi_exchanges_action.isChecked(),
            oi_unit="usd" if self._oi_unit_action.isChecked() else "coin",
            show_bar_delta=self._bar_delta_action.isChecked(),
            show_regime=self._regime_action.isChecked(),
            show_absorption=self._absorption_action.isChecked(),
        )
        self.chart.set_panel_visibility(self._panel_visibility())
        self.chart.set_panel_weights(self._panel_weights)

    def _update_live_availability(self) -> None:
        enabled = self._refresh_sec > 0
        self._live_cb.setEnabled(enabled)
        if not enabled:
            with QSignalBlocker(self._live_cb):
                self._live_cb.setChecked(False)
            self._live_cb.setToolTip("Автообновление отключено (CVD_REFRESH_SEC = 0)")
        else:
            self._live_cb.setToolTip(
                f"Автообновление каждые {self._refresh_sec} сек (пауза вне вкладки)"
            )

    def is_live_checked(self) -> bool:
        return self._live_cb.isChecked()

    def set_live_checked(self, checked: bool) -> None:
        with QSignalBlocker(self._live_cb):
            self._live_cb.setChecked(bool(checked))

    def _show_panels_menu(self) -> None:
        self._panels_menu.exec(
            self._panels_btn.mapToGlobal(self._panels_btn.rect().bottomLeft())
        )

    def _show_layers_menu(self) -> None:
        self._layers_menu.exec(
            self._layers_btn.mapToGlobal(self._layers_btn.rect().bottomLeft())
        )

    def _on_tf_clicked(self, timeframe: str) -> None:
        if timeframe == self._tf:
            return
        self._set_timeframe_ui(timeframe)
        self._params = replace(self._params, timeframe=timeframe)
        self._save_toolbar_state()
        self.timeframe_changed.emit(timeframe)

    def _on_cvd_mode_combo_changed(self, _value: object = None) -> None:
        mode = str(self._cvd_anchor_combo.currentData() or "window")
        if mode not in _CVD_MODES:
            mode = "window"
        if mode == self._params.cvd_mode:
            return
        self._params = replace(self._params, cvd_mode=mode)
        self._save_toolbar_state()
        self.cvd_mode_changed.emit(mode)

    def _on_display_changed(self, _value: object = None) -> None:
        self._apply_chart_display()
        if self._updating:
            return
        self._save_timer.start()

    def _on_panel_toggled(self, key: str, checked: bool) -> None:
        if not checked:
            active = [
                panel
                for panel, action in self._panel_actions.items()
                if action.isChecked()
            ]
            if not active:
                action = self._panel_actions.get(key)
                if action is not None:
                    with QSignalBlocker(action):
                        action.setChecked(True)
                self.toast_requested.emit(
                    "Хотя бы одна панель должна оставаться видимой"
                )
                return
        self._apply_chart_display()
        if self._updating:
            return
        self._save_timer.start()

    def _on_live_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        self._save_toolbar_state()
        self.live_toggled.emit(bool(checked))

    def _on_panel_weights_changed(self, weights: object) -> None:
        if not isinstance(weights, dict):
            return
        self._panel_weights = {
            key: float(weights.get(key, DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"][key]))
            for key in PANEL_ORDER
        }
        if self._updating:
            return
        self._save_timer.start()


    # ==================== STAGE 4: ИНСТРУМЕНТЫ РИСОВАНИЯ ====================

    def _on_tool_clicked(self, mode: str) -> None:
        # Клик по уже активному инструменту возвращает «Курсор».
        if mode != TOOL_CURSOR and mode == self.chart.tool_mode:
            mode = TOOL_CURSOR
        self.chart.set_tool_mode(mode)
        self._sync_tool_buttons(self.chart.tool_mode)

    def _on_chart_tool_mode_changed(self, mode: str) -> None:
        self._sync_tool_buttons(mode)

    def _sync_tool_buttons(self, mode: str) -> None:
        for key, btn in self._tool_buttons.items():
            active = key == mode
            if bool(btn.property("active")) != active:
                btn.setProperty("active", active)
                repolish(btn)

    def _on_undo_clicked(self) -> None:
        self.chart.undo_drawings()

    def _on_redo_clicked(self) -> None:
        self.chart.redo_drawings()

    def _update_clear_button(self) -> None:
        btn = getattr(self, "_clear_drawings_btn", None)
        if btn is None:
            return
        count = self.chart.drawing_count
        btn.setEnabled(count > 0 or self.chart.has_measure)
        btn.setText(f"Очистить · {count}" if count > 0 else "Очистить")
        undo_btn = getattr(self, "_undo_btn", None)
        if undo_btn is not None:
            undo_btn.setEnabled(self.chart.can_undo)
        redo_btn = getattr(self, "_redo_btn", None)
        if redo_btn is not None:
            redo_btn.setEnabled(self.chart.can_redo)

    def _toolbar_state_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "CVD_DEFAULT_TIMEFRAME": self._tf,
            "CVD_CVD_MODE": self._params.cvd_mode,
            "CVD_PRICE_MODE": str(self._price_combo.currentData() or "candles"),
            "CVD_OI_MODE": str(self._oi_combo.currentData() or "line"),
            "CVD_OI_UNIT": "usd" if self._oi_unit_action.isChecked() else "coin",
            "CVD_OI_SHOW_EXCHANGES": self._oi_exchanges_action.isChecked(),
            "CVD_SHOW_BAR_DELTA": self._bar_delta_action.isChecked(),
            "CVD_SHOW_REGIME": self._regime_action.isChecked(),
            "CVD_SHOW_ABSORPTION": self._absorption_action.isChecked(),
            "CVD_LIVE_ENABLED": self._live_cb.isChecked(),
        }
        for key, action in self._panel_actions.items():
            payload[_PANEL_CONFIG_KEYS[key]] = bool(action.isChecked())
        payload["CVD_PANEL_WEIGHTS"] = {
            key: round(float(self._panel_weights.get(key, 0.0)), 4)
            for key in PANEL_ORDER
        }
        return payload

    def _save_toolbar_state(self) -> None:
        if self._config is None:
            return
        try:
            self._config.patch_raw(self._toolbar_state_payload())
            self.state_saved.emit()
        except Exception:
            log.warning("Не удалось сохранить состояние тулбара CVD & OI Flow", exc_info=True)

    def _reset_toolbar_defaults(self) -> None:
        self._save_timer.stop()
        old_tf = self._tf
        default_tf = str(DEFAULT_CONFIG["CVD_DEFAULT_TIMEFRAME"])
        default_mode = str(DEFAULT_CONFIG["CVD_CVD_MODE"])
        self._updating = True
        try:
            self._set_timeframe_ui(default_tf)
            self._set_cvd_mode_ui(default_mode)
            self._params = replace(
                self._params, timeframe=default_tf, cvd_mode=default_mode
            )
            self._set_combo_data(
                self._price_combo, str(DEFAULT_CONFIG["CVD_PRICE_MODE"])
            )
            self._set_combo_data(
                self._oi_combo, str(DEFAULT_CONFIG["CVD_OI_MODE"])
            )
            with QSignalBlocker(self._oi_exchanges_action):
                self._oi_exchanges_action.setChecked(
                    bool(DEFAULT_CONFIG["CVD_OI_SHOW_EXCHANGES"])
                )
            with QSignalBlocker(self._bar_delta_action):
                self._bar_delta_action.setChecked(
                    bool(DEFAULT_CONFIG["CVD_SHOW_BAR_DELTA"])
                )
            with QSignalBlocker(self._oi_unit_action):
                self._oi_unit_action.setChecked(
                    str(DEFAULT_CONFIG["CVD_OI_UNIT"]).strip().lower() == "usd"
                )
            with QSignalBlocker(self._regime_action):
                self._regime_action.setChecked(
                    bool(DEFAULT_CONFIG["CVD_SHOW_REGIME"])
                )
            with QSignalBlocker(self._absorption_action):
                self._absorption_action.setChecked(
                    bool(DEFAULT_CONFIG["CVD_SHOW_ABSORPTION"])
                )
            for key, action in self._panel_actions.items():
                with QSignalBlocker(action):
                    action.setChecked(
                        bool(DEFAULT_CONFIG[_PANEL_CONFIG_KEYS[key]])
                    )
            self._panel_weights = self._default_panel_weights()
            self._apply_chart_display()
            self.chart.reset_view(reset_scales=True)
            # Возврат к курсору; пользовательские рисунки не стираем.
            self.chart.set_tool_mode(TOOL_CURSOR)
            self._sync_tool_buttons(TOOL_CURSOR)
            self._update_live_availability()
            with QSignalBlocker(self._live_cb):
                self._live_cb.setChecked(
                    bool(DEFAULT_CONFIG["CVD_LIVE_ENABLED"])
                    and self._refresh_sec > 0
                )
        finally:
            self._updating = False
        self._save_toolbar_state()
        self.defaults_reset.emit(old_tf != default_tf)
        self.toast_requested.emit("Параметры CVD & OI Flow сброшены к дефолтам")


    # ==================== ДАННЫЕ И СТАТУС ====================

    def apply_bundle(self, bundle: DashboardBundle) -> None:
        old_key = (
            (self._bundle.symbol, self._bundle.timeframe)
            if self._bundle is not None
            else None
        )
        new_key = (bundle.symbol, bundle.timeframe)
        self._bundle = bundle
        self._params = bundle.params
        self.chart.set_bundle(
            bundle, reset_view=old_key != new_key or old_key is None
        )
        self._update_funding_badge()
        self._sync_funding_timer()
        self._set_status(
            f"{bundle.sources_label} · {bundle.updated_at}",
            "warn" if bundle.warnings else "ok",
            warnings=bundle.warnings,
        )
        self._refresh_btn.setEnabled(True)

    def set_loading(self, stage: str = "Загрузка...") -> None:
        self._set_status(stage, "loading")
        self._refresh_btn.setEnabled(False)

    def set_error(self, message: str) -> None:
        self._set_status(f"Ошибка: {message}", "error", warnings=[message])
        self._refresh_btn.setEnabled(True)

    def set_status_text(
        self, text: str, state: str = "ok", warnings: list[str] | None = None
    ) -> None:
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

    # ==================== FUNDING BADGE / TIMER ====================

    def _update_funding_badge(self) -> None:
        bundle = self._bundle
        if bundle is None:
            self._funding_lbl.setText("Funding: —")
            self._funding_lbl.setToolTip(
                "Данные funding появятся после загрузки\n"
                "CVD в USDT (quote) · Funding по реальным fundingTime"
            )
            return
        parts: list[str] = []
        if bundle.live_funding_rate_pct is not None:
            parts.append(f"Funding: {fmt_rate(bundle.live_funding_rate_pct)}")
        else:
            parts.append("Funding: —")
        next_ts = bundle.next_funding_time_ms
        if next_ts:
            remaining = int(next_ts) - int(time.time() * 1000)
            if remaining > 0:
                parts.append(f"до выплаты {fmt_countdown(remaining)}")
            else:
                parts.append("выплата сейчас")
        self._funding_lbl.setText(" · ".join(parts))
        tip_lines = [
            "Текущая ставка и время следующей выплаты Binance Futures",
            "CVD в USDT (quote) · Funding по реальным fundingTime",
        ]
        if next_ts:
            tip_lines.append(f"Следующая выплата: {format_utc_time(next_ts)}")
        self._funding_lbl.setToolTip("\n".join(tip_lines))

    def _sync_funding_timer(self) -> None:
        if (
            self._page_visible
            and self._bundle is not None
            and self._bundle.next_funding_time_ms
        ):
            if not self._funding_timer.isActive():
                self._funding_timer.start()
        else:
            self._funding_timer.stop()

    def _on_funding_tick(self) -> None:
        if not self._page_visible:
            self._funding_timer.stop()
            return
        self._update_funding_badge()

    def set_page_visible(self, visible: bool) -> None:
        self._page_visible = bool(visible)
        self._sync_funding_timer()

    def stop_timers(self) -> None:
        self._funding_timer.stop()
        self._save_timer.stop()

    # ==================== ВИДИМОСТЬ ====================

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.set_page_visible(True)
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.set_page_visible(False)
        self.visibility_changed.emit(False)
        if self._save_timer.isActive():
            self._save_timer.stop()
            self._save_toolbar_state()

