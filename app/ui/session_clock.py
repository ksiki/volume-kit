"""Компактные часы торговых сессий, UTC и локального времени для топбара."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt, QTime, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.ui.widgets import repolish

_WEEKDAYS_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


@dataclass(frozen=True)
class SessionSpec:
    """Описание торговой сессии: локальные часы и IANA-таймзона."""

    key: str
    label: str
    title: str
    tz: ZoneInfo
    open_time: dt_time
    close_time: dt_time


# Часы работы бирж в их локальном времени. Сезонный перевод часов
# учитывается автоматически средствами zoneinfo.
SESSIONS: tuple[SessionSpec, ...] = (
    SessionSpec(
        "tokyo",
        "ТОКИО",
        "Азия · Токийская биржа (TSE)",
        ZoneInfo("Asia/Tokyo"),
        dt_time(9, 0),
        dt_time(15, 0),
    ),
    SessionSpec(
        "london",
        "ЛОНДОН",
        "Лондонская биржа (LSE)",
        ZoneInfo("Europe/London"),
        dt_time(8, 0),
        dt_time(16, 30),
    ),
    SessionSpec(
        "new_york",
        "НЬЮ-ЙОРК",
        "Нью-Йорк · NYSE / Nasdaq",
        ZoneInfo("America/New_York"),
        dt_time(9, 30),
        dt_time(16, 0),
    ),
)


@dataclass(frozen=True)
class SessionState:
    """Текущее состояние сессии и ближайшая граница для отсчёта."""

    active: bool
    seconds_left: int
    target_local: datetime


def _seconds_left(now_utc: datetime, target_local: datetime) -> int:
    delta = target_local.astimezone(timezone.utc) - now_utc
    return max(0, int(delta.total_seconds()))


def session_state(spec: SessionSpec, now_utc: datetime) -> SessionState:
    """Определяет, идёт ли сессия, и время до её закрытия или открытия.

    Границы строятся в локальной таймзоне биржи, поэтому переход на летнее
    время и обратно обрабатывается автоматически.
    """
    now_local = now_utc.astimezone(spec.tz)
    for offset in range(8):
        day = now_local.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        open_dt = datetime.combine(day, spec.open_time, spec.tz)
        close_dt = datetime.combine(day, spec.close_time, spec.tz)
        if now_local < open_dt:
            return SessionState(False, _seconds_left(now_utc, open_dt), open_dt)
        if now_local < close_dt:
            return SessionState(True, _seconds_left(now_utc, close_dt), close_dt)

    # Страховка: на практике сюда не попадаем.
    fallback = datetime.combine(
        now_local.date() + timedelta(days=7), spec.open_time, spec.tz
    )
    return SessionState(False, _seconds_left(now_utc, fallback), fallback)


def _fmt_hhmm(seconds: int) -> str:
    total = max(0, seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}"


def _fmt_range(spec: SessionSpec) -> str:
    return f"{spec.open_time:%H:%M}–{spec.close_time:%H:%M}"


class _SessionChip(QFrame):
    """Пилюля одной сессии: индикатор, имя и обратный отсчёт."""

    def __init__(self, spec: SessionSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._spec = spec
        self._active: bool | None = None

        self.setObjectName("SessionChip")
        self.setProperty("active", False)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 2, 7, 2)
        lay.setSpacing(6)

        self._dot = QFrame(self)
        self._dot.setObjectName("SessionDot")
        self._dot.setProperty("active", False)
        self._dot.setFixedSize(6, 6)
        self._dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)

        self._name_lbl = QLabel(spec.label, self)
        self._name_lbl.setObjectName("SessionName")
        self._name_lbl.setProperty("active", False)
        self._name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._timer_lbl = QLabel("00:00", self)
        self._timer_lbl.setObjectName("SessionCountdown")
        self._timer_lbl.setProperty("active", False)
        self._timer_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        text_col.addWidget(self._name_lbl)
        text_col.addWidget(self._timer_lbl)

        lay.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(text_col)

    def apply(self, state: SessionState) -> None:
        text = _fmt_hhmm(state.seconds_left)
        if self._timer_lbl.text() != text:
            self._timer_lbl.setText(text)

        if state.active != self._active:
            self._active = state.active
            for widget in (self, self._dot, self._name_lbl, self._timer_lbl):
                widget.setProperty("active", state.active)
                repolish(widget)

        tooltip = self._tooltip(state)
        if tooltip != self.toolTip():
            self.setToolTip(tooltip)

    def _tooltip(self, state: SessionState) -> str:
        spec = self._spec
        target = state.target_local
        when = f"{_WEEKDAYS_RU[target.weekday()]} {target:%d.%m %H:%M}"
        if state.active:
            status = f"Сессия открыта до {target:%H:%M} ({when})"
        else:
            status = f"Сессия закрыта, откроется {when}"
        return (
            f"{spec.title}\n"
            f"Часы работы: {_fmt_range(spec)} по местному времени\n"
            f"{status}\n"
            f"Осталось: {_fmt_hhmm(state.seconds_left)}"
        )


class SessionClockStrip(QWidget):
    """Двухстрочный блок: три сессии, затем UTC и локальное время ПК."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClockStrip")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(2)

        sessions_row = QHBoxLayout()
        sessions_row.setContentsMargins(0, 0, 0, 0)
        sessions_row.setSpacing(4)

        self._chips: list[tuple[SessionSpec, _SessionChip]] = []
        for spec in SESSIONS:
            chip = _SessionChip(spec, self)
            self._chips.append((spec, chip))
            sessions_row.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)

        clocks_row = QHBoxLayout()
        clocks_row.setContentsMargins(0, 0, 0, 0)
        clocks_row.setSpacing(10)

        self._utc_val_lbl = QLabel("--:--:--", self)
        self._utc_val_lbl.setObjectName("ClockValue")
        self._utc_val_lbl.setToolTip("Всемирное координированное время (UTC)")

        self._local_val_lbl = QLabel("--:--:--", self)
        self._local_val_lbl.setObjectName("ClockValue")
        self._local_val_lbl.setToolTip("Локальное время ПК (системные часы Windows)")

        clocks_row.addWidget(self._make_tag("UTC", self._utc_val_lbl))
        clocks_row.addWidget(self._make_tag("ПК", self._local_val_lbl))
        clocks_row.addStretch(1)

        root.addLayout(sessions_row)
        root.addLayout(clocks_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.timeout.connect(self._tick)

        self._tick()

    def _make_tag(self, text: str, value: QLabel) -> QWidget:
        holder = QWidget(self)
        lay = QHBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        tag = QLabel(text, holder)
        tag.setObjectName("ClockTag")
        tag.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        lay.addWidget(tag, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(value, 0, Qt.AlignmentFlag.AlignVCenter)
        holder.setToolTip(value.toolTip())
        return holder

    def _tick(self) -> None:
        now_utc = datetime.now(timezone.utc)
        for spec, chip in self._chips:
            chip.apply(session_state(spec, now_utc))

        utc_text = now_utc.strftime("%H:%M:%S")
        if self._utc_val_lbl.text() != utc_text:
            self._utc_val_lbl.setText(utc_text)

        local_text = QTime.currentTime().toString("HH:mm:ss")
        if self._local_val_lbl.text() != local_text:
            self._local_val_lbl.setText(local_text)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._tick()
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        super().hideEvent(event)

