"""Форматирование значений для UI Altseason Detector (русные подписи)."""

from __future__ import annotations

import math
import time

from app.services.altseason.models import DerivativesHeat, Quadrant, Regime
from app.ui.theme import PALETTE

DASH = "—"

REGIME_COLORS: dict[Regime, str] = {
    Regime.ALTSEASON: PALETTE["ok"],
    Regime.EARLY_ROTATION: PALETTE["accent"],
    Regime.DEFENSIVE_ROTATION: PALETTE["warn"],
    Regime.BTC_SEASON: PALETTE["spot"],
    Regime.RISK_OFF_DUMP: PALETTE["err"],
    Regime.NEUTRAL_CHOP: PALETTE["text_secondary"],
}

HEAT_COLORS: dict[DerivativesHeat, str] = {
    DerivativesHeat.HEALTHY_SPOT: PALETTE["ok"],
    DerivativesHeat.ELEVATED_LEVERAGE: PALETTE["warn"],
    DerivativesHeat.OVERHEATED_SQUEEZE_RISK: PALETTE["err"],
}

QUADRANT_COLORS: dict[Quadrant, str] = {
    Quadrant.LEADER: PALETTE["ok"],
    Quadrant.STRENGTHENING: PALETTE["accent"],
    Quadrant.WEAKENING: PALETTE["warn"],
    Quadrant.LAGGARD: PALETTE["err"],
}


def _finite(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def fmt_score(value: object) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    return f"{number:.0f}"


def fmt_score_detailed(value: object) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    return f"{number:.0f}/100"


def fmt_pct(value: object, digits: int = 1, signed: bool = True) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.{digits}f}%"


def fmt_number(value: object, digits: int = 1) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    return f"{number:.{digits}f}"


def fmt_ratio(value: object) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    return f"{number:.2f}x"


def fmt_usd_compact(value: object) -> str:
    number = _finite(value)
    if number is None:
        return DASH
    sign = "-" if number < 0 else ""
    amount = abs(number)
    if amount >= 1e12:
        return f"{sign}${amount / 1e12:.2f}T"
    if amount >= 1e9:
        return f"{sign}${amount / 1e9:.2f}B"
    if amount >= 1e6:
        return f"{sign}${amount / 1e6:.2f}M"
    if amount >= 1e3:
        return f"{sign}${amount / 1e3:.2f}K"
    return f"{sign}${amount:.0f}"


def fmt_date_ms(ts_ms: object) -> str:
    number = _finite(ts_ms)
    if number is None:
        return DASH
    return time.strftime("%d.%m.%Y", time.gmtime(number / 1000))


def fmt_date_short_ms(ts_ms: object) -> str:
    number = _finite(ts_ms)
    if number is None:
        return DASH
    return time.strftime("%d.%m", time.gmtime(number / 1000))


def fmt_bool_flag(value: bool | None) -> str:
    if value is None:
        return DASH
    return "Да" if value else "Нет"
