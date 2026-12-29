"""Подписи, цвета и форматтеры панелей CVD & OI Flow."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from app.ui.theme import PALETTE

PANEL_ORDER: tuple[str, ...] = (
    "price",
    "oi",
    "spot_cvd",
    "fut_cvd",
    "funding",
    "basis",
)
PANEL_TITLES: dict[str, str] = {
    "price": "Price",
    "oi": "OI",
    "spot_cvd": "Spot CVD",
    "fut_cvd": "Futures CVD",
    "funding": "Funding Rate",
    "basis": "Basis / Premium",
}
# Пропорции 5 старых панелей сохранены при скрытом "basis":
# 0.288/0.9 = 0.32, 0.153/0.9 = 0.17, 0.180/0.9 = 0.20, 0.099/0.9 = 0.11.
PANEL_WEIGHTS: dict[str, float] = {
    "price": 0.288,
    "oi": 0.153,
    "spot_cvd": 0.180,
    "fut_cvd": 0.180,
    "funding": 0.099,
    "basis": 0.100,
}
MIN_PANEL_HEIGHT = 56.0

EXCHANGE_SHORT: dict[str, str] = {
    "binance": "Bin",
    "bybit": "Byb",
    "okx": "OKX",
}
EXCHANGE_COLORS: dict[str, str] = {
    "binance": PALETTE["fut"],
    "bybit": "#7C3AED",
    "okx": "#0D9488",
}
OI_AGGREGATE_COLOR = PALETTE["accent"]
SPOT_CVD_COLOR = PALETTE["spot"]
FUT_CVD_COLOR = PALETTE["fut"]
FUNDING_POSITIVE = PALETTE["ok"]
FUNDING_NEGATIVE = PALETTE["err"]
BASIS_LINE_COLOR = PALETTE["accent"]
BASIS_POSITIVE = PALETTE["ok"]
BASIS_NEGATIVE = PALETTE["err"]
# Цвета строго причинной ленты режима потока рынка (Stage 5B).
REGIME_COLORS: dict[int, str] = {
    1: PALETTE["ok"],  # Long Build
    2: PALETTE["warn"],  # Short Build
    3: "#2DD4BF",  # Short Cover (soft teal/cyan)
    4: PALETTE["err"],  # Long Flush
}
REGIME_LABELS: dict[int, str] = {
    1: "Long Build",
    2: "Short Build",
    3: "Short Cover",
    4: "Long Flush",
}
ABSORPTION_SELL_COLOR = PALETTE["ok"]
ABSORPTION_BUY_COLOR = PALETTE["err"]


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(float(value))


def fmt_signed(value: float, digits: int) -> str:
    if not math.isfinite(value):
        return "—"
    return f"{value:+.{digits}f}"


def fmt_usd(value: float | None, *, signed: bool = True) -> str:
    """Компактный формат долларов: +$14.2M, -$850K, $0."""
    if not _finite(value):
        return "—"
    number = float(value)
    sign = ""
    if signed:
        sign = "+" if number > 0 else ("-" if number < 0 else "")
    absolute = abs(number)
    if absolute >= 1_000_000_000:
        body = f"${absolute / 1_000_000_000:.1f}B"
    elif absolute >= 1_000_000:
        body = f"${absolute / 1_000_000:.1f}M"
    elif absolute >= 1_000:
        body = (
            f"${absolute / 1_000:.0f}K"
            if absolute >= 100_000
            else f"${absolute / 1_000:.1f}K"
        )
    else:
        body = f"${absolute:.0f}"
    return f"{sign}{body}"


def fmt_price_readout(value: float | None) -> str:
    """Формат цены для инлайн-заголовка: 120,456.78 / 1.234 / 0.01234."""
    if not _finite(value):
        return "—"
    number = float(value)
    absolute = abs(number)
    if absolute >= 100.0:
        return f"{number:,.2f}"
    if absolute >= 1.0:
        return f"{number:,.3f}"
    return f"{number:,.5f}"


def fmt_oi(value: float | None, *, signed: bool = False) -> str:
    """Компактный формат объёма OI в базовой монете (200K, 1.2M)."""
    if not _finite(value):
        return "—"
    number = float(value)
    sign = ""
    if signed:
        sign = "+" if number > 0 else ("-" if number < 0 else "")
    absolute = abs(number)
    if absolute >= 1_000_000_000:
        body = f"{absolute / 1_000_000_000:.1f}B"
    elif absolute >= 1_000_000:
        body = f"{absolute / 1_000_000:.1f}M"
    elif absolute >= 1_000:
        body = (
            f"{absolute / 1_000:.0f}K"
            if absolute >= 100_000
            else f"{absolute / 1_000:.1f}K"
        )
    else:
        body = f"{absolute:.1f}" if absolute < 10 else f"{absolute:.0f}"
    return f"{sign}{body}"


def fmt_pct(value: float | None, digits: int = 2, *, signed: bool = True) -> str:
    if not _finite(value):
        return "—"
    number = float(value)
    if signed:
        return f"{number:+.{digits}f}%"
    return f"{number:.{digits}f}%"


def fmt_rate(value: float | None) -> str:
    return fmt_pct(value, 4, signed=True)


def fmt_countdown(ms: int) -> str:
    """Обратный отсчёт до следующей выплаты: 2ч 15м 03с."""
    total_sec = max(0, int(ms) // 1000)
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    seconds = total_sec % 60
    if hours > 0:
        return f"{hours}ч {minutes:02d}м {seconds:02d}с"
    if minutes > 0:
        return f"{minutes}м {seconds:02d}с"
    return f"{seconds}с"


def format_time(ts_ms: int, tz_offset_hours: int, span_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC) + timedelta(
        hours=tz_offset_hours
    )
    if span_ms > 24 * 3600 * 1000:
        return dt.strftime("%d.%m %H:%M")
    return dt.strftime("%H:%M")


def format_anchor(ts_ms: int, tz_offset_hours: int) -> str:
    """Компактная метка якоря CVD: DD.MM HH:MM."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC) + timedelta(
        hours=tz_offset_hours
    )
    return dt.strftime("%d.%m %H:%M")


def format_datetime(ts_ms: int, tz_offset_hours: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC) + timedelta(
        hours=tz_offset_hours
    )
    return dt.strftime("%d.%m.%Y %H:%M")


def format_utc_time(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
    return dt.strftime("%H:%M UTC")
