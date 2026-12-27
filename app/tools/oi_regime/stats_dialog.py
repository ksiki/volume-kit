"""Диалог статистики сетапов OI & Delta Regime (вкладки + экспорт CSV).

Диалог вынесен из ``page.py``: шапка с тикером/ТФ/объёмом OI-архива и
активными фильтрами, вкладки «Режимы», «Зона Ловушки», «М-бар +», «Подтипы»
и экспорт детальной таблицы всех сетапов с исходами в CSV (UTF-8-sig).

Колонки: ``N`` (подсветка/⚠ при N < 25), ``MFE 3б / MAE 6б / Close 12б`` по
горизонтам ``OI_OUTCOME_HORIZONS`` (горизонт указан в барах) и для сетапов
``WR 1.5R``, ``Exp 1.5R``, ``WR 2.0R``, ``Exp 2.0R``.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.core.paths import OUTPUT_DIR
from app.services.oi_regime.models import (
    ArchiveCoverage,
    RegimeBundle,
    SetupEntry,
    SetupStatRow,
    SetupStats,
)

_DEFAULT_HORIZONS = (3, 6, 12)
_WARN_COLOR = "#F59E0B"

# Вкладки: (заголовок, секции строк SetupStats)
_TAB_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Режимы", ("regime", "absorption")),
    ("Зона Ловушки", ("trap_formation", "trap_retest")),
    ("М-бар +", ("multi_bar",)),
    ("Подтипы", ("multi_subtype",)),
)

CSV_FIELDS: tuple[str, ...] = (
    "symbol",
    "tf",
    "direction",
    "kind",
    "subtype",
    "label",
    "anchor_time_ms",
    "anchor_time_utc",
    "entry_price",
    "atr14",
    "absorption_kind",
    "zone_low",
    "zone_high",
    "line_price",
    "merged_count",
    "horizon",
    "mfe_pct",
    "mae_pct",
    "close_pct",
    "rr15_outcome",
    "rr15_r",
    "rr20_outcome",
    "rr20_r",
)


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}%"


def _fmt_rr(value: float | None, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.2f}{suffix}"


def _fmt_date(ts_ms: int | None) -> str:
    if ts_ms is None:
        return "—"
    return datetime.fromtimestamp(max(0, int(ts_ms)) / 1000.0, tz=timezone.utc).strftime(
        "%d.%m.%Y"
    )


def _fmt_dt_utc(ts_ms: int | None) -> str:
    if ts_ms is None:
        return ""
    return datetime.fromtimestamp(max(0, int(ts_ms)) / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def export_entries_csv(
    path: Path | str,
    entries: list[SetupEntry],
    *,
    symbol: str = "",
    timeframe: str = "",
) -> Path:
    """Пишет детальную таблицу сетапов и исходов в CSV (UTF-8-sig для Excel)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        for entry in entries:
            base = {
                "symbol": symbol,
                "tf": timeframe,
                "direction": entry.direction,
                "kind": entry.kind,
                "subtype": entry.subtype or "",
                "label": entry.label,
                "anchor_time_ms": entry.anchor_time_ms,
                "anchor_time_utc": _fmt_dt_utc(entry.anchor_time_ms),
                "entry_price": entry.entry_price,
                "atr14": entry.atr14,
                "absorption_kind": entry.absorption_kind or "",
                "zone_low": "" if entry.zone_low is None else entry.zone_low,
                "zone_high": "" if entry.zone_high is None else entry.zone_high,
                "line_price": "" if entry.line_price is None else entry.line_price,
                "merged_count": int(entry.merged_count),
                "rr15_outcome": entry.rr15_outcome or "",
                "rr15_r": entry.rr15_r,
                "rr20_outcome": entry.rr20_outcome or "",
                "rr20_r": entry.rr20_r,
            }
            if not entry.outcomes:
                row = dict(base)
                row.update(
                    {"horizon": "", "mfe_pct": "", "mae_pct": "", "close_pct": ""}
                )
                writer.writerow(row)
                continue
            for horizon, tri in sorted(entry.outcomes.items()):
                row = dict(base)
                row.update(
                    {
                        "horizon": horizon,
                        "mfe_pct": "" if tri[0] is None else tri[0],
                        "mae_pct": "" if tri[1] is None else tri[1],
                        "close_pct": "" if tri[2] is None else tri[2],
                    }
                )
                writer.writerow(row)
    return target


class OutcomeStatsDialog(QDialog):
    """Немодальное окно статистики сетапов: 4 вкладки + экспорт CSV."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        output_dir: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Статистика сетапов · OI & Delta Regime")
        self.setModal(False)
        self.resize(1180, 620)
        self.setMinimumSize(820, 460)
        self._output_dir = Path(output_dir) if output_dir is not None else OUTPUT_DIR
        self._stats: SetupStats | None = None
        self._horizons: tuple[int, ...] = _DEFAULT_HORIZONS
        self._symbol = ""
        self._timeframe = ""
        self._coverage: ArchiveCoverage | None = None
        self._filters_text = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        self._title_lbl = QLabel("Статистика сетапов · OI & Delta Regime")
        self._title_lbl.setObjectName("PageTitle")
        root.addWidget(self._title_lbl)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)
        self._archive_lbl = QLabel("OI-архив: нет данных")
        self._archive_lbl.setObjectName("OiToolbarLabel")
        self._filters_lbl = QLabel("Фильтры/пресет: нет")
        self._filters_lbl.setObjectName("OiToolbarLabel")
        header_row.addWidget(self._archive_lbl)
        header_row.addStretch(1)
        header_row.addWidget(self._filters_lbl)
        root.addLayout(header_row)

        self._hint = QLabel(
            "MFE/MAE/Close — медианы по закрытым барам строго с OI (MFE ≥ 0, MAE ≤ 0); "
            "заголовок 3б/6б/12б — горизонт в барах. "
            "WR = Hit TP% (доля TP среди всех оценённых сделок), Exp = Expectancy (R) = "
            "p_tp·RR − p_sl·1 + p_open·mean_open_r (1R = ATR14); на одной свече SL приоритетнее TP. "
            "⚠ — мало данных (N < 25)."
        )
        self._hint.setObjectName("SettingsHint")
        self._hint.setWordWrap(True)
        root.addWidget(self._hint)

        self.tabs = QTabWidget()
        self._tables: dict[str, QTableWidget] = {}
        for title, _sections in _TAB_SECTIONS:
            table = self._make_table()
            self._tables[title] = table
            self.tabs.addTab(table, title)
        root.addWidget(self.tabs, 1)

        footer = QHBoxLayout()
        self._export_lbl = QLabel("")
        self._export_lbl.setObjectName("SettingsHint")
        footer.addWidget(self._export_lbl)
        footer.addStretch(1)
        self._export_btn = QPushButton("Экспорт CSV")
        self._export_btn.setObjectName("SecondaryBtn")
        self._export_btn.setToolTip(
            "Сохранить детальную таблицу всех сетапов и их исходов (UTF-8-sig, Excel)"
        )
        self._export_btn.clicked.connect(self._on_export_clicked)
        self._close_btn = QPushButton("Закрыть")
        self._close_btn.setObjectName("SecondaryBtn")
        self._close_btn.clicked.connect(self.close)
        footer.addWidget(self._export_btn)
        footer.addWidget(self._close_btn)
        root.addLayout(footer)

        self._configure_headers(self._horizons)

    @staticmethod
    def _make_table() -> QTableWidget:
        table = QTableWidget(0, 2)
        table.setObjectName("StatsTable")
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        return table

    # -------------------- ГОЛОВКА / КОЛОНКИ --------------------

    def _configure_headers(self, horizons: tuple[int, ...]) -> None:
        clean = tuple(sorted({int(h) for h in horizons if int(h) > 0})) or _DEFAULT_HORIZONS
        self._horizons = clean
        headers = ["Сетап", "N"]
        for horizon in clean:
            headers.extend(
                [f"MFE {horizon}б", f"MAE {horizon}б", f"Close {horizon}б"]
            )
        headers.extend(["WR 1.5R", "Exp 1.5R", "WR 2.0R", "Exp 2.0R"])
        for table in self._tables.values():
            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            self._apply_tooltips(table)

    def _apply_tooltips(self, table: QTableWidget) -> None:
        tips: dict[int, str] = {
            0: "Сетап / группа (направление оценки)",
            1: "Количество сетапов N; ⚠ — недостаточная выборка (N < 25)",
        }
        col = 2
        for horizon in self._horizons:
            tips[col] = f"Медиана MFE% через {horizon} закрытых баров (всегда ≥ 0)"
            tips[col + 1] = f"Медиана MAE% через {horizon} закрытых баров (всегда ≤ 0)"
            tips[col + 2] = f"Медиана Close% через {horizon} закрытых баров"
            col += 3
        tips[col] = "WR 1.5R = Hit TP%: доля TP среди всех оценённых сделок (n)"
        tips[col + 1] = "Exp 1.5R = p_tp·1.5 − p_sl·1.0 + p_open·mean_open_r"
        tips[col + 2] = "WR 2.0R = Hit TP%: доля TP среди всех оценённых сделок (n)"
        tips[col + 3] = "Exp 2.0R = p_tp·2.0 − p_sl·1.0 + p_open·mean_open_r"
        for index, tip in tips.items():
            item = table.horizontalHeaderItem(index)
            if item is not None:
                item.setToolTip(tip)

    # -------------------- ДАННЫЕ --------------------

    def set_bundle(self, bundle: RegimeBundle | None, filters_text: str = "") -> None:
        """Заполняет диалог данными из свежего RegimeBundle."""
        if bundle is None:
            self.set_stats(None, filters_text=filters_text)
            return
        self.set_stats(
            bundle.setup_stats,
            bundle.params.outcome_horizons,
            symbol=bundle.symbol,
            timeframe=bundle.timeframe,
            coverage=bundle.archive_coverage,
            filters_text=filters_text,
        )

    def set_stats(
        self,
        stats: SetupStats | None,
        horizons: tuple[int, ...] | None = None,
        *,
        symbol: str = "",
        timeframe: str = "",
        coverage: ArchiveCoverage | None = None,
        filters_text: str = "",
    ) -> None:
        """Обновляет таблицы всех вкладок и шапку диалога."""
        if horizons:
            clean = tuple(int(h) for h in horizons if int(h) > 0)
            if clean:
                self._configure_headers(clean)
        self._stats = stats
        self._symbol = str(symbol or self._symbol or "").strip().upper()
        self._timeframe = str(timeframe or self._timeframe or "").strip().lower()
        self._coverage = coverage
        self._filters_text = str(filters_text or "")
        self._update_header()
        self._fill_tables()
        self._export_lbl.setText("")

    def _update_header(self) -> None:
        parts = [p for p in (self._symbol, self._timeframe) if p]
        title = " · ".join(parts) if parts else "—"
        self._title_lbl.setText(f"Статистика сетапов · OI & Delta Regime · {title}")
        cov = self._coverage
        stats = self._stats
        if cov is not None and cov.first_oi_ts_ms is not None:
            self._archive_lbl.setText(
                f"OI-архив с {_fmt_date(cov.first_oi_ts_ms)} · {cov.oi_bars} бар(ов) с OI"
            )
            self._archive_lbl.setToolTip(
                f"Последний OI-бар: {_fmt_date(cov.last_oi_ts_ms)} · "
                f"закрытых баров в архиве: {cov.total_bars}"
            )
        elif stats is not None and stats.first_oi_ts_ms is not None:
            self._archive_lbl.setText(
                f"OI-архив с {_fmt_date(stats.first_oi_ts_ms)} · {stats.oi_bars} бар(ов) с OI"
            )
            self._archive_lbl.setToolTip(
                f"Последний OI-бар: {_fmt_date(stats.last_oi_ts_ms)} · "
                f"закрытых баров в выборке: {stats.generated_bars}"
            )
        else:
            self._archive_lbl.setText("OI-архив: нет баров с OI")
            self._archive_lbl.setToolTip(
                "Статистика появится после накопления закрытых баров с OI в SQLite-архиве"
            )
        self._filters_lbl.setText(
            "Фильтры (график+статистика)/пресет: " + (self._filters_text or "нет")
        )

    def _fill_tables(self) -> None:
        for table in self._tables.values():
            table.setRowCount(0)
        stats = self._stats
        if stats is None:
            return
        for title, sections in _TAB_SECTIONS:
            table = self._tables[title]
            for row in stats.rows_for(sections):
                self._append_row(table, row)

    def _append_row(self, table: QTableWidget, row: SetupStatRow) -> None:
        position = table.rowCount()
        table.insertRow(position)
        label_item = QTableWidgetItem(row.label)
        label_item.setToolTip(f"Направление оценки: {row.side} · N={row.count}")
        table.setItem(position, 0, label_item)
        n_text = f"{row.count} ⚠" if row.low_sample else str(row.count)
        n_item = QTableWidgetItem(n_text)
        n_item.setTextAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        if row.low_sample:
            n_item.setForeground(QBrush(QColor(_WARN_COLOR)))
            n_item.setToolTip("Мало данных: N < 25 — выводы ненадёжны")
        table.setItem(position, 1, n_item)
        column = 2
        by_horizon = {item.horizon: item for item in row.horizons}
        for horizon in self._horizons:
            item = by_horizon.get(horizon)
            if item is None or item.n == 0:
                values = ("—", "—", "—")
            else:
                values = (
                    _fmt_pct(item.mfe_pct),
                    _fmt_pct(item.mae_pct),
                    _fmt_pct(item.close_pct),
                )
            for value in values:
                cell = QTableWidgetItem(value)
                cell.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                table.setItem(position, column, cell)
                column += 1
        rr_by = {round(float(metric.rr), 1): metric for metric in row.rr}
        for target in (1.5, 2.0):
            metric = rr_by.get(target)
            if metric is not None and metric.n > 0:
                wr_text = _fmt_pct(metric.hit_tp_pct)
                exp_text = _fmt_rr(metric.expectancy_r, "R")
                wr_tip = (
                    f"Hit TP%: {metric.tp} TP из {metric.n} оценённых "
                    f"(SL={metric.sl}, open={metric.open})"
                )
                exp_tip = (
                    f"Expectancy (R): p_tp·{target:.1f} − p_sl·1.0 + "
                    f"p_open·mean_open_r (n={metric.n})"
                )
            else:
                wr_text = "—"
                exp_text = "—"
                wr_tip = "Нет оценённых сделок (нужен ATR(14) и полный горизонт)"
                exp_tip = wr_tip
            for text_value, tip in ((wr_text, wr_tip), (exp_text, exp_tip)):
                cell = QTableWidgetItem(text_value)
                cell.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                cell.setToolTip(tip)
                table.setItem(position, column, cell)
                column += 1

    # -------------------- ЭКСПОРТ CSV --------------------

    def _default_export_name(self) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        symbol = self._symbol or "symbol"
        timeframe = self._timeframe or "tf"
        return f"oi_regime_setups_{symbol}_{timeframe}_{stamp}.csv"

    def export_csv(self, path: Path | str | None = None) -> Path | None:
        """Экспортирует детальную таблицу всех сетапов и исходов в CSV (UTF-8-sig)."""
        if self._stats is None or not self._stats.entries:
            self._export_lbl.setText("Нет сетапов для экспорта")
            return None
        if path is None:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            selected, _filter = QFileDialog.getSaveFileName(
                self,
                "Экспорт сетапов в CSV",
                str(self._output_dir / self._default_export_name()),
                "CSV файлы (*.csv)",
            )
            if not selected:
                return None
            path = selected
        target = Path(path)
        if not target.suffix:
            target = target.with_suffix(".csv")
        result = export_entries_csv(
            target,
            self._stats.entries,
            symbol=self._symbol,
            timeframe=self._timeframe,
        )
        self._export_lbl.setText(
            f"Сохранено: {result.name} · сетапов: {len(self._stats.entries)}"
        )
        return result

    def _on_export_clicked(self) -> None:
        self.export_csv(None)
