"""Страница инструмента Альтсезон: тулбар, KPI, график и таблица ротации."""

from __future__ import annotations

import logging
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.core.config import ConfigService
from app.services.altseason.models import (
    QUADRANT_LABELS,
    AltseasonBundle,
    AltseasonParams,
    CoinRotationRow,
    Quadrant,
)
from app.tools.altseason.chart_widget import AltseasonChart
from app.tools.altseason.format import (
    DASH,
    HEAT_COLORS,
    QUADRANT_COLORS,
    REGIME_COLORS,
    fmt_bool_flag,
    fmt_number,
    fmt_pct,
    fmt_ratio,
    fmt_score_detailed,
    fmt_usd_compact,
)
from app.tools.altseason.legend import (
    KPI_TOOLTIPS,
    TABLE_HEADER_TOOLTIPS,
    TOOLBAR_TOOLTIPS,
    AltseasonLegendDialog,
)
from app.ui.theme import PALETTE
from app.ui.widgets import prepare_combo_box, repolish

log = logging.getLogger(__name__)

SAVE_DEBOUNCE_MS = 300

_UNIVERSE_ITEMS: tuple[tuple[str, int], ...] = (
    ("30", 30),
    ("50", 50),
    ("75", 75),
    ("100", 100),
)
_WINDOW_ITEMS: tuple[tuple[str, int], ...] = (
    ("90Д", 90),
    ("180Д", 180),
    ("365Д", 365),
)
_BASIS_ITEMS: tuple[tuple[str, str], ...] = (
    ("Спот", "spot"),
    ("Фьючерсы", "fut"),
    ("Оба", "both"),
)
_QUADRANT_FILTERS: tuple[tuple[str, Quadrant | None], ...] = (
    ("Все", None),
    ("Лидер", Quadrant.LEADER),
    ("Набирает силу", Quadrant.STRENGTHENING),
    ("Слабеет", Quadrant.WEAKENING),
    ("Аутсайдер", Quadrant.LAGGARD),
)

COL_SYMBOL = 0
COL_TIER = 1
COL_RET_7D = 2
COL_RET_30D = 3
COL_RET_90D = 4
COL_RET_7D_BTC = 5
COL_RET_30D_BTC = 6
COL_RET_90D_BTC = 7
COL_SMA20 = 8
COL_SMA50 = 9
COL_VOLUME = 10
COL_VOL_ACCEL = 11
COL_FUNDING = 12
COL_QUADRANT = 13

# Минимальные ширины колонок: заголовки не должны обрезаться (проверено
# на 1366x768 и 1920x1080); значение — логические пиксели.
_COLUMN_MIN_WIDTHS: dict[int, int] = {
    COL_SYMBOL: 104,
    COL_TIER: 62,
    COL_RET_7D: 84,
    COL_RET_30D: 88,
    COL_RET_90D: 88,
    COL_RET_7D_BTC: 86,
    COL_RET_30D_BTC: 92,
    COL_RET_90D_BTC: 92,
    COL_SMA20: 76,
    COL_SMA50: 76,
    COL_VOLUME: 106,
    COL_VOL_ACCEL: 94,
    COL_FUNDING: 118,
    COL_QUADRANT: 132,
}


class _NumericItem(QTableWidgetItem):
    """Ячейка с числовой сортировкой; None уходит в конец."""

    def __init__(self, text: str, sort_value: float | None) -> None:
        super().__init__(text)
        self._sort_value = sort_value

    def __lt__(self, other: QTableWidgetItem) -> bool:
        left = self._sort_value
        right = getattr(other, "_sort_value", None)
        if left is None and right is None:
            return self.text() < other.text()
        if left is None:
            return False
        if right is None:
            return True
        return left < right


class AltseasonPage(QWidget):
    """Тулбар + 5 KPI-карточек + график + таблица ротации монет."""

    refresh_requested = Signal()
    params_changed = Signal(object)
    toast_requested = Signal(str)
    symbol_requested = Signal(str)
    switch_tool_requested = Signal(str)
    visibility_changed = Signal(bool)

    def __init__(
        self,
        params: AltseasonParams,
        config: ConfigService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._params = params
        self._bundle: AltseasonBundle | None = None
        self._rows: list[CoinRotationRow] = []
        self._visible_rows: list[CoinRotationRow] = []
        self._rows_by_symbol: dict[str, CoinRotationRow] = {}
        self._updating = False
        self._page_visible = False
        self._quadrant_filter: Quadrant | None = None
        self._user_sorted = False
        self._legend_dialog: AltseasonLegendDialog | None = None
        self._kpi_cards: dict[str, QFrame] = {}

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self._save_state)

        self._build_ui()
        self.set_defaults(params)

    # ==================== ПОСТРОЕНИЕ ====================

    def _make_combo(self, items: tuple[tuple[str, object], ...]) -> QComboBox:
        combo = QComboBox()
        prepare_combo_box(combo)
        for text, data in items:
            combo.addItem(text, data)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        combo.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        combo.setMinimumWidth(max(64, combo.sizeHint().width()))
        return combo

    def _make_chip(self, text: str, tooltip: str = "") -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("FilterChip")
        btn.setProperty("active", False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.setMinimumHeight(24)
        btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        repolish(btn)
        return btn

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_toolbar())
        root.addWidget(self._build_kpi_row())

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_chart_card())
        splitter.addWidget(self._build_table_card())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([480, 300])
        root.addWidget(splitter, 1)

    def _build_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("OiToolbar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(6)

        lbl_universe = QLabel("Универсум")
        lbl_universe.setObjectName("OiToolbarLabel")
        lbl_universe.setToolTip(TOOLBAR_TOOLTIPS["universe"])
        layout.addWidget(lbl_universe)
        self._universe_combo = self._make_combo(_UNIVERSE_ITEMS)
        self._universe_combo.setToolTip(TOOLBAR_TOOLTIPS["universe"])
        self._universe_combo.currentIndexChanged.connect(self._on_combo_changed)
        layout.addWidget(self._universe_combo)

        sep1 = QFrame()
        sep1.setObjectName("SidebarDivider")
        sep1.setFixedWidth(1)
        sep1.setFixedHeight(20)
        layout.addWidget(sep1)

        lbl_window = QLabel("Окно")
        lbl_window.setObjectName("OiToolbarLabel")
        lbl_window.setToolTip(TOOLBAR_TOOLTIPS["window"])
        layout.addWidget(lbl_window)
        self._window_combo = self._make_combo(_WINDOW_ITEMS)
        self._window_combo.setToolTip(TOOLBAR_TOOLTIPS["window"])
        self._window_combo.currentIndexChanged.connect(self._on_combo_changed)
        layout.addWidget(self._window_combo)

        sep2 = QFrame()
        sep2.setObjectName("SidebarDivider")
        sep2.setFixedWidth(1)
        sep2.setFixedHeight(20)
        layout.addWidget(sep2)

        lbl_basis = QLabel("Объём")
        lbl_basis.setObjectName("OiToolbarLabel")
        lbl_basis.setToolTip(TOOLBAR_TOOLTIPS["basis"])
        layout.addWidget(lbl_basis)
        self._basis_combo = self._make_combo(_BASIS_ITEMS)
        self._basis_combo.setToolTip(TOOLBAR_TOOLTIPS["basis"])
        self._basis_combo.currentIndexChanged.connect(self._on_combo_changed)
        layout.addWidget(self._basis_combo)

        layout.addStretch(1)

        self._status_lbl = QLabel("Готово к загрузке")
        self._status_lbl.setObjectName("OiStatusBadge")
        self._status_lbl.setProperty("state", "ok")
        self._status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        repolish(self._status_lbl)
        layout.addWidget(self._status_lbl)

        self._refresh_btn = QPushButton("↻ Обновить")
        self._refresh_btn.setObjectName("SecondaryBtn")
        self._refresh_btn.setFixedHeight(28)
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.setToolTip(
            "Полное обновление: Binance Spot/Futures, деривативы, макро"
        )
        self._refresh_btn.clicked.connect(self._on_refresh_clicked)
        layout.addWidget(self._refresh_btn)

        self._legend_btn = QPushButton("? Легенда")
        self._legend_btn.setObjectName("SecondaryBtn")
        self._legend_btn.setFixedHeight(28)
        self._legend_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._legend_btn.setToolTip(
            "Открыть шпаргалку по всем метрикам и графикам"
        )
        self._legend_btn.clicked.connect(self._open_legend)
        layout.addWidget(self._legend_btn)
        return bar

    def _on_refresh_clicked(self) -> None:
        # Ручной запуск всегда обновляет деривативы (игнорирует 5-мин TTL).
        self.refresh_requested.emit()

    # ==================== ЛЕГЕНДА ====================

    def _open_legend(self) -> None:
        """Открывает одну переиспользуемую легенду (или поднимает открытую)."""
        dialog = self._legend_dialog
        if dialog is None:
            dialog = AltseasonLegendDialog(self)
            self._legend_dialog = dialog
        dialog.show()
        dialog.setWindowState(
            (dialog.windowState() & ~Qt.WindowState.WindowMinimized)
            | Qt.WindowState.WindowActive
        )
        dialog.raise_()
        dialog.activateWindow()

    def _close_legend(self) -> None:
        dialog = self._legend_dialog
        if dialog is not None and dialog.isVisible():
            dialog.close()

    # ==================== KPI-КАРТОЧКИ ====================

    def _make_kpi_card(
        self, title: str, tooltip_key: str
    ) -> tuple[QFrame, QVBoxLayout, QLabel]:
        card = QFrame()
        card.setObjectName("Card")
        card.setMinimumHeight(86)
        tooltip = KPI_TOOLTIPS.get(tooltip_key, "")
        card.setToolTip(tooltip)
        self._kpi_cards[tooltip_key] = card
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 7, 12, 7)
        lay.setSpacing(2)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("OiToolbarLabel")
        title_lbl.setToolTip(tooltip)
        value_lbl = QLabel(DASH)
        # Стиль — только через APP_STYLESHEET по objectName: локальный
        # setStyleSheet("color: ...") унаследовался бы дочерним QTipLabel
        # (Qt6 создаёт его с parent = виджет под курсором) и перекрыл бы
        # светлый цвет текста в QToolTip.
        value_lbl.setObjectName("AltKpiValue")
        value_lbl.setTextFormat(Qt.TextFormat.RichText)
        value_lbl.setWordWrap(True)
        value_lbl.setToolTip(tooltip)
        lay.addWidget(title_lbl)
        lay.addWidget(value_lbl)
        lay.addStretch(1)
        return card, lay, value_lbl

    def _build_kpi_row(self) -> QWidget:
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(16, 8, 16, 4)
        row.setSpacing(8)

        score_card, score_lay, self._kpi_score = self._make_kpi_card(
            "ALTSEASON SCORE", "score"
        )
        self._kpi_regime = QLabel("—")
        self._kpi_regime.setTextFormat(Qt.TextFormat.RichText)
        self._kpi_regime.setToolTip(KPI_TOOLTIPS["score"])
        score_lay.insertWidget(1, self._kpi_regime)
        row.addWidget(score_card, 1)

        card, _, self._kpi_breadth = self._make_kpi_card(
            "ШИРОТА РЫНКА", "breadth"
        )
        row.addWidget(card, 1)
        card, _, self._kpi_volume = self._make_kpi_card(
            "РОТАЦИЯ ОБЪЁМА", "volume"
        )
        row.addWidget(card, 1)
        card, _, self._kpi_macro = self._make_kpi_card(
            "МАКРО И ЛИКВИДНОСТЬ", "macro"
        )
        row.addWidget(card, 1)
        card, _, self._kpi_deriv = self._make_kpi_card("ДЕРИВАТИВЫ", "deriv")
        row.addWidget(card, 1)
        return container

    # ==================== ГРАФИК + РАЗБИВКА ====================

    def _build_chart_card(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("OiChartPanel")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.chart = AltseasonChart()
        lay.addWidget(self.chart, 1)
        self._breakdown_lbl = QLabel("")
        self._breakdown_lbl.setObjectName("FooterHint")
        self._breakdown_lbl.setWordWrap(True)
        self._breakdown_lbl.setContentsMargins(12, 2, 12, 6)
        self._breakdown_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._breakdown_lbl.hide()
        lay.addWidget(self._breakdown_lbl)
        return panel

    # ==================== ТАБЛИЦА РОТАЦИИ ====================

    def _build_table_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)

        header_row = QHBoxLayout()
        header_row.setSpacing(6)
        title = QLabel("Ротация монет")
        title.setObjectName("AltCardTitle")
        header_row.addWidget(title)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Поиск по тикеру...")
        self._search_edit.setMaximumWidth(180)
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._apply_filters)
        header_row.addWidget(self._search_edit)

        self._filter_buttons: dict[Quadrant | None, QPushButton] = {}
        for text, quadrant in _QUADRANT_FILTERS:
            chip = self._make_chip(text, "Фильтр по квадранту ротации")
            chip.clicked.connect(
                lambda _checked=False, q=quadrant: self._set_quadrant_filter(q)
            )
            self._filter_buttons[quadrant] = chip
            header_row.addWidget(chip)
        self._sync_filter_buttons()
        header_row.addStretch(1)
        lay.addLayout(header_row)

        self._table = QTableWidget(0, 14)
        self._table.setHorizontalHeaderLabels(
            [
                "Тикер",
                "Tier",
                "7D USD",
                "30D USD",
                "90D USD",
                "7D/BTC",
                "30D/BTC",
                "90D/BTC",
                ">SMA20",
                ">SMA50",
                "Объём 7D",
                "VolAccel",
                "Funding APR",
                "Квадрант",
            ]
        )
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setSortingEnabled(False)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._show_context_menu)
        self._table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        header = self._table.horizontalHeader()
        # Последняя колонка (Квадрант) тянется на остаток ширины: справа не
        # остаётся пустого поля, при этом заголовки метрик не обрезаются
        # благодаря минимальным ширинам в _fit_columns().
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(58)
        header.setDefaultSectionSize(88)
        header.setSortIndicator(COL_RET_30D_BTC, Qt.SortOrder.DescendingOrder)
        header.sectionClicked.connect(self._on_header_clicked)
        self._table.setColumnWidth(COL_SYMBOL, 104)
        for column, min_width in _COLUMN_MIN_WIDTHS.items():
            self._table.setColumnWidth(column, min_width)
        self._apply_header_tooltips()
        lay.addWidget(self._table, 1)
        return card

    def _apply_header_tooltips(self) -> None:
        """Подсказки к заголовкам таблицы (вызывается и после обновлений)."""
        table = self._table
        for column in range(table.columnCount()):
            item = table.horizontalHeaderItem(column)
            if item is None:
                continue
            tooltip = TABLE_HEADER_TOOLTIPS.get(item.text(), "")
            if item.toolTip() != tooltip:
                item.setToolTip(tooltip)

    def _on_header_clicked(self, _column: int) -> None:
        # Пользователь явно выбрал сортировку — сохраняем её между обновлениями.
        self._user_sorted = True

    # ==================== ПАРАМЕТРЫ / СОХРАНЕНИЕ ====================

    @property
    def current_params(self) -> AltseasonParams:
        return self._params

    def set_defaults(self, params: AltseasonParams) -> None:
        self._updating = True
        try:
            self._params = params
            self._set_combo_data(self._universe_combo, int(params.universe_size))
            self._set_combo_data(self._window_combo, int(params.window_days))
            self._set_combo_data(self._basis_combo, str(params.volume_basis))
        finally:
            self._updating = False

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index >= 0:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(index)

    def _on_combo_changed(self, _index: int = 0) -> None:
        if self._updating:
            return
        params = replace(
            self._params,
            universe_size=int(self._universe_combo.currentData() or 50),
            window_days=int(self._window_combo.currentData() or 180),
            volume_basis=str(self._basis_combo.currentData() or "both"),
        )
        if params == self._params:
            return
        self._params = params
        self._save_timer.start()
        self.params_changed.emit(params)

    def _save_state(self) -> None:
        if self._config is None:
            return
        try:
            self._config.patch_raw(
                {
                    "ALTSEASON_UNIVERSE_SIZE": int(self._params.universe_size),
                    "ALTSEASON_WINDOW_DAYS": int(self._params.window_days),
                    "ALTSEASON_VOLUME_BASIS": str(self._params.volume_basis),
                }
            )
        except Exception:
            log.warning("Не удалось сохранить состояние Альтсезона", exc_info=True)

    # ==================== ДАННЫЕ / KPI ====================

    def apply_bundle(self, bundle: AltseasonBundle) -> None:
        self._bundle = bundle
        self._rows = list(bundle.rows)
        self.chart.set_bundle(bundle)
        self._update_kpis(bundle)
        self._update_breakdown(bundle)
        self._refresh_table()
        state = "warn" if bundle.warnings else "ok"
        self._set_status(
            f"{bundle.sources_label} · {bundle.updated_at}",
            state,
            warnings=bundle.warnings,
        )
        self._refresh_btn.setEnabled(True)

    def _update_kpis(self, bundle: AltseasonBundle) -> None:
        muted = PALETTE["text_secondary"]
        self._kpi_score.setText(
            f"<span style='font-size:20px; font-weight:800; color:{PALETTE['text']}'>"
            f"{fmt_score_detailed(bundle.composite_score)}</span>"
        )
        regime_color = REGIME_COLORS.get(bundle.regime, PALETTE["text_secondary"])
        self._kpi_regime.setText(
            f"<span style='color:{regime_color}; font-weight:700'>"
            f"{bundle.regime_label}</span>"
        )
        self._kpi_breadth.setText(
            f"ASI 90D: <b>{self._score(bundle.asi_90d)}</b> · "
            f"ASI 30D: <b>{self._score(bundle.asi_30d)}</b><br>"
            f"<span style='color:{muted}'>SMA20: "
            f"{fmt_pct(bundle.pct_above_sma20, 0, False)} · SMA50: "
            f"{fmt_pct(bundle.pct_above_sma50, 0, False)}</span>"
        )
        self._kpi_volume.setText(
            f"Spot: <b>{fmt_number(bundle.btc_vol_share_spot_7d)}%</b> · "
            f"Fut: <b>{fmt_number(bundle.btc_vol_share_fut_7d)}%</b><br>"
            f"<span style='color:{muted}'>Alt Z: "
            f"{fmt_number(bundle.alt_vol_share_zscore_60d, 2)} · S/F: "
            f"{fmt_ratio(bundle.spot_vs_fut_vol_ratio)}</span>"
        )
        macro_lines: list[str] = []
        if bundle.macro_available.get("coingecko"):
            macro_lines.append(
                f"BTC.D: <b>{fmt_number(bundle.btc_dominance)}%</b> · "
                f"ex-st: <b>{fmt_number(bundle.btc_dominance_ex_stables)}%</b>"
            )
        else:
            macro_lines.append(f"<span style='color:{muted}'>BTC.D: н/д</span>")
        if bundle.macro_available.get("defillama"):
            macro_lines.append(
                f"<span style='color:{muted}'>Stablecoins 30D: "
                f"{fmt_pct(bundle.stablecoin_inflow_30d_pct)}</span>"
            )
        else:
            macro_lines.append(
                f"<span style='color:{muted}'>Stablecoins: н/д</span>"
            )
        self._kpi_macro.setText("<br>".join(macro_lines))
        heat_color = (
            HEAT_COLORS.get(bundle.derivatives_heat, PALETTE["text_secondary"])
            if bundle.derivatives_heat is not None
            else PALETTE["text_secondary"]
        )
        oi_share_text = (
            f"{bundle.alt_oi_share * 100:.0f}%"
            if bundle.alt_oi_share is not None
            else DASH
        )
        self._kpi_deriv.setText(
            f"Spread: <b>{fmt_pct(bundle.alt_funding_spread_apr)}</b> APR · "
            f"OI Share: <b>{oi_share_text}</b><br>"
            f"<span style='color:{heat_color}; font-weight:700'>"
            f"{bundle.heat_label}</span>"
        )

    @staticmethod
    def _score(value: float | None) -> str:
        return DASH if value is None else f"{value:.0f}"

    def _update_breakdown(self, bundle: AltseasonBundle) -> None:
        if not bundle.sub_scores and not bundle.warnings:
            self._breakdown_lbl.hide()
            return
        labels = {
            "breadth": "Широта",
            "rs": "Отн. сила",
            "volume": "Объём",
            "macro_deriv": "Макро/Дерив.",
        }
        parts: list[str] = []
        for key, title in labels.items():
            value = bundle.sub_scores.get(key)
            weight = bundle.weights.get(key)
            if value is None:
                parts.append(f"{title}: {DASH}")
                continue
            weight_txt = f" (вес {weight * 100:.0f}%)" if weight is not None else ""
            parts.append(f"{title}: <b>{value:.0f}</b>{weight_txt}")
        text = " · ".join(parts)
        if bundle.warnings:
            shown = "; ".join(bundle.warnings[:4])
            text += f"<br><span style='color:{PALETTE['warn']}'>⚠ {shown}</span>"
        self._breakdown_lbl.setText(text)
        self._breakdown_lbl.show()

    # ==================== ТАБЛИЦА ====================

    def _set_quadrant_filter(self, quadrant: Quadrant | None) -> None:
        self._quadrant_filter = quadrant
        self._sync_filter_buttons()
        self._refresh_table()

    def _sync_filter_buttons(self) -> None:
        for quadrant, btn in self._filter_buttons.items():
            btn.setProperty("active", quadrant == self._quadrant_filter)
            repolish(btn)

    def _apply_filters(self, *_args: object) -> None:
        self._refresh_table()

    def _refresh_table(self) -> None:
        query = self._search_edit.text().strip().upper()
        rows: list[CoinRotationRow] = []
        for row in self._rows:
            if (
                self._quadrant_filter is not None
                and row.quadrant != self._quadrant_filter
            ):
                continue
            if (
                query
                and query not in row.base_asset.upper()
                and query not in row.symbol.upper()
            ):
                continue
            rows.append(row)
        self._visible_rows = rows
        self._rows_by_symbol = {row.symbol: row for row in rows}
        table = self._table
        header = table.horizontalHeader()
        self._apply_header_tooltips()
        if self._user_sorted:
            sort_column = header.sortIndicatorSection()
            sort_order = header.sortIndicatorOrder()
        else:
            # Дефолтный порядок строк = 30D/BTC desc: индикатор должен совпадать
            sort_column = COL_RET_30D_BTC
            sort_order = Qt.SortOrder.DescendingOrder
        table.setSortingEnabled(False)
        table.setRowCount(0)
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            self._fill_table_row(index, row)
        table.setSortingEnabled(True)
        table.sortItems(sort_column, sort_order)
        header.setSortIndicator(sort_column, sort_order)
        self._fit_columns()

    def _fit_columns(self) -> None:
        """Ширины колонок по содержимому с учётом минимальных ширин заголовков."""
        table = self._table
        table.resizeColumnsToContents()
        for column, min_width in _COLUMN_MIN_WIDTHS.items():
            if table.columnWidth(column) < min_width:
                table.setColumnWidth(column, min_width)

    @staticmethod
    def _num_item(
        text: str, value: float | None, color: str | None = None
    ) -> _NumericItem:
        item = _NumericItem(text, value)
        if color is not None:
            item.setForeground(QBrush(QColor(color)))
        return item

    @staticmethod
    def _pct_color(value: float | None) -> str | None:
        if value is None:
            return None
        if value > 0:
            return PALETTE["ok"]
        if value < 0:
            return PALETTE["err"]
        return None

    def _fill_table_row(self, index: int, row: CoinRotationRow) -> None:
        table = self._table
        symbol_item = _NumericItem(row.base_asset, None)
        symbol_item.setData(Qt.ItemDataRole.UserRole, row.symbol)
        font = symbol_item.font()
        font.setBold(True)
        symbol_item.setFont(font)
        table.setItem(index, COL_SYMBOL, symbol_item)
        table.setItem(
            index, COL_TIER, QTableWidgetItem("Major" if row.tier == "major" else "Mid")
        )
        for column, value in (
            (COL_RET_7D, row.ret_7d_usd),
            (COL_RET_30D, row.ret_30d_usd),
            (COL_RET_90D, row.ret_90d_usd),
            (COL_RET_7D_BTC, row.ret_7d_btc),
            (COL_RET_30D_BTC, row.ret_30d_btc),
            (COL_RET_90D_BTC, row.ret_90d_btc),
        ):
            table.setItem(
                index,
                column,
                self._num_item(fmt_pct(value), value, self._pct_color(value)),
            )
        table.setItem(
            index,
            COL_SMA20,
            self._num_item(
                fmt_bool_flag(row.above_sma20),
                None if row.above_sma20 is None else float(row.above_sma20),
            ),
        )
        table.setItem(
            index,
            COL_SMA50,
            self._num_item(
                fmt_bool_flag(row.above_sma50),
                None if row.above_sma50 is None else float(row.above_sma50),
            ),
        )
        table.setItem(
            index,
            COL_VOLUME,
            self._num_item(fmt_usd_compact(row.volume_7d_usd), row.volume_7d_usd),
        )
        table.setItem(
            index,
            COL_VOL_ACCEL,
            self._num_item(fmt_ratio(row.volume_accel), row.volume_accel),
        )
        table.setItem(
            index,
            COL_FUNDING,
            self._num_item(
                fmt_pct(row.funding_apr_pct, signed=False),
                row.funding_apr_pct,
            ),
        )
        quadrant_item = self._num_item(
            QUADRANT_LABELS.get(row.quadrant, row.quadrant.value),
            None,
            QUADRANT_COLORS.get(row.quadrant),
        )
        table.setItem(index, COL_QUADRANT, quadrant_item)

    # ==================== ВЗАИМОДЕЙСТВИЕ ====================

    def _row_for_table_row(self, table_row: int) -> CoinRotationRow | None:
        """CoinRotationRow для строки таблицы (устойчиво к сортировке)."""
        item = self._table.item(table_row, COL_SYMBOL)
        if item is None:
            return None
        symbol = str(item.data(Qt.ItemDataRole.UserRole) or "")
        return self._rows_by_symbol.get(symbol)

    def _on_cell_double_clicked(self, row_index: int, _column: int) -> None:
        row = self._row_for_table_row(row_index)
        if row is not None:
            self.symbol_requested.emit(row.symbol)

    def _show_context_menu(self, pos) -> None:
        item = self._table.itemAt(pos)
        if item is None:
            return
        row = self._row_for_table_row(item.row())
        if row is None:
            return
        menu = QMenu(self._table)
        action_symbol = menu.addAction(f"Сделать текущим тикером ({row.symbol})")
        action_flow = menu.addAction("Открыть в CVD & OI Flow")
        chosen = menu.exec(self._table.viewport().mapToGlobal(pos))
        if chosen == action_symbol:
            self.symbol_requested.emit(row.symbol)
        elif chosen == action_flow:
            self.symbol_requested.emit(row.symbol)
            self.switch_tool_requested.emit("cvd_oi_flow")

    # ==================== СТАТУС / ЖИЗНЕННЫЙ ЦИКЛ ====================

    def set_loading(self, stage: str = "Загрузка...") -> None:
        self._set_status(stage, "loading")
        self._refresh_btn.setEnabled(False)

    def set_error(self, message: str) -> None:
        self._set_status(f"Ошибка: {message}", "error", warnings=[message])
        self._refresh_btn.setEnabled(True)

    def set_status_text(
        self, text: str, state: str = "ok", warnings: list[str] | None = None
    ) -> None:
        self._set_status(text, state, warnings)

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

    def set_page_visible(self, visible: bool) -> None:
        self._page_visible = bool(visible)

    def stop_timers(self) -> None:
        self._save_timer.stop()
        # Закрываем немодальную легенду, чтобы не оставалось «сиротских» окон.
        self._close_legend()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._page_visible = True
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.set_page_visible(False)
        self.visibility_changed.emit(False)
