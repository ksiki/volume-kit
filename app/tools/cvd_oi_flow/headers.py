"""Инлайн-заголовки панелей CVD & OI Flow: readout'ы и раскладка токенов (без Qt)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.labels import (
    EXCHANGE_COLORS,
    EXCHANGE_SHORT,
    FUNDING_NEGATIVE,
    FUNDING_POSITIVE,
    FUT_CVD_COLOR,
    OI_AGGREGATE_COLOR,
    PANEL_TITLES,
    SPOT_CVD_COLOR,
    fmt_countdown,
    fmt_oi,
    fmt_pct,
    fmt_price_readout,
    fmt_rate,
    fmt_usd,
    format_utc_time,
)
from app.ui.theme import PALETTE

_MUTED = PALETTE["text_muted"]
_OK = PALETTE["ok"]
_ERR = PALETTE["err"]


@dataclass(frozen=True)
class HeaderToken:
    text: str
    color: str


@dataclass(frozen=True)
class PanelHeader:
    title: str
    tokens: tuple[HeaderToken, ...]


def _finite(value: Any) -> bool:
    if value is None:
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _sign_color(value: float) -> str:
    return _OK if value >= 0 else _ERR


def oi_pct_bases(
    data: ChartData, bundle: DashboardBundle, first: int, last: int
) -> list[tuple[str, str | None, str, float, float, np.ndarray]]:
    """Общие базы % изменения OI от первого валидного бара окна [first, last].

    Возвращает список ``(label, exchange, color, width, base, full_pct)``;
    используется и отрисовкой кривых (``draw_oi_pct_lines``), и заголовком OI,
    чтобы значения readout'а совпадали с графиком.
    """
    active = list(bundle.oi_active_exchanges) if bundle is not None else []
    definitions: list[tuple[str, str | None, str, float]] = [
        ("Aggregate", None, OI_AGGREGATE_COLOR, 2.0)
    ]
    for ex in active:
        definitions.append(
            (
                EXCHANGE_SHORT.get(ex, ex),
                ex,
                EXCHANGE_COLORS.get(ex, _MUTED),
                1.25,
            )
        )
    result: list[tuple[str, str | None, str, float, float, np.ndarray]] = []
    for label, exchange, color, width in definitions:
        source = data.oi_series(exchange)
        window = source[first:last + 1]
        if window.size == 0:
            continue
        positive = np.isfinite(window) & (window > 0.0)
        if not positive.any():
            continue
        base = float(window[int(np.argmax(positive))])
        if base <= 0.0:
            continue
        full = np.full(data.n, np.nan, dtype=np.float64)
        finite_mask = np.isfinite(source)
        full[finite_mask] = (source[finite_mask] / base - 1.0) * 100.0
        result.append((label, exchange, color, width, base, full))
    return result


def layout_header_tokens(
    title_width: float,
    tokens: list[tuple[str, float]],
    available: float,
    *,
    title_gap: float = 12.0,
    gap: float = 10.0,
) -> tuple[int, float]:
    """Сколько токенов с начала влезает после заголовка и сколько px осталось.

    Возвращает ``(count, remaining)``: ``remaining`` — ширина, доступная под
    elide следующего (не влезшего целиком) токена.
    """
    cursor = max(0.0, float(title_width)) + title_gap
    count = 0
    for index, (_text, width) in enumerate(tokens):
        need = float(width) if index == 0 else gap + float(width)
        if cursor + need > available:
            break
        cursor += need
        count += 1
    remaining = max(0.0, available - cursor - (gap if count else 0.0))
    return count, remaining


def _fallback_header(title: str, message: str = "—") -> PanelHeader:
    return PanelHeader(title, (HeaderToken(message, _MUTED),))


def _price_header(data: ChartData, index: int) -> PanelHeader:
    open_v = float(data.open[index])
    high_v = float(data.high[index])
    low_v = float(data.low[index])
    close_v = float(data.close[index])
    tokens: list[HeaderToken] = [
        HeaderToken(f"O {fmt_price_readout(open_v)}", PALETTE["text_secondary"]),
        HeaderToken(f"H {fmt_price_readout(high_v)}", PALETTE["text_secondary"]),
        HeaderToken(f"L {fmt_price_readout(low_v)}", PALETTE["text_secondary"]),
        HeaderToken(f"C {fmt_price_readout(close_v)}", PALETTE["text"]),
    ]
    if _finite(open_v) and open_v > 0.0 and _finite(close_v):
        change = (close_v - open_v) / open_v * 100.0
        tokens.append(HeaderToken(fmt_pct(change, 2), _sign_color(change)))
    quote_volume = data.quote_volume[index]
    if _finite(quote_volume):
        tokens.append(
            HeaderToken(f"Vol {fmt_usd(quote_volume, signed=False)}", _MUTED)
        )
    if data.is_live(index):
        progress = max(0, min(100, round(data.live_progress * 100.0)))
        tokens.append(HeaderToken(f"LIVE {progress}%", PALETTE["warn"]))
    return PanelHeader(PANEL_TITLES["price"], tuple(tokens))


def _oi_missing_token(
    data: ChartData, bundle: DashboardBundle | None, index: int
) -> str:
    boundary = bundle.oi_available_from_ms if bundle is not None else None
    if (
        boundary is not None
        and 0 <= index < data.n
        and int(data.times_ms[index]) < int(boundary)
    ):
        return "нет истории (>30д)"
    return "—"


def _oi_header(
    data: ChartData,
    bundle: DashboardBundle,
    index: int,
    first: int,
    last: int,
    oi_mode: str,
    oi_show_exchanges: bool,
) -> PanelHeader:
    base = (bundle.base_asset or "").strip()
    active = list(bundle.oi_active_exchanges) if bundle is not None else []
    delta_value = data.oi_delta[index]
    total_value = data.oi_total[index]

    if oi_mode == "delta":
        title = "OI Δ"
        if not _finite(delta_value):
            return _fallback_header(title, _oi_missing_token(data, bundle, index))
        value = float(delta_value)
        tokens: list[HeaderToken] = [
            HeaderToken(
                f"Aggregate {fmt_oi(value, signed=True)} {base}".strip(),
                OI_AGGREGATE_COLOR,
            )
        ]
        if index > 0:
            prev = data.oi_total[index - 1]
            if _finite(prev) and float(prev) > 0.0:
                pct = value / float(prev) * 100.0
                tokens.append(
                    HeaderToken(f"({fmt_pct(pct, 2)})", _sign_color(pct))
                )
        if oi_show_exchanges:
            for ex in active:
                arr = data.oi_by_exchange.get(ex)
                if arr is None or index <= 0 or index >= arr.size:
                    continue
                cur = arr[index]
                prev_ex = arr[index - 1]
                if not (_finite(cur) and _finite(prev_ex)):
                    continue
                ex_delta = float(cur) - float(prev_ex)
                tokens.append(
                    HeaderToken(
                        f"{EXCHANGE_SHORT.get(ex, ex)} "
                        f"{fmt_oi(ex_delta, signed=True)}",
                        EXCHANGE_COLORS.get(ex, _MUTED),
                    )
                )
        return PanelHeader(title, tuple(tokens))

    if oi_show_exchanges:
        title = "OI Δ%"
        series = oi_pct_bases(data, bundle, first, last)
        if not series:
            return _fallback_header(title, _oi_missing_token(data, bundle, index))
        tokens = []
        for label, _ex, color, _width, _base, full in series:
            if index < 0 or index >= full.size:
                continue
            value = full[index]
            if not _finite(value):
                continue
            tokens.append(
                HeaderToken(f"{label} {fmt_pct(float(value), 2)}", color)
            )
        if not tokens:
            return _fallback_header(title, _oi_missing_token(data, bundle, index))
        return PanelHeader(title, tuple(tokens))

    title = "OI"
    if not _finite(total_value):
        return _fallback_header(title, _oi_missing_token(data, bundle, index))
    value = float(total_value)
    tokens = [
        HeaderToken(
            f"Aggregate {fmt_oi(value, signed=False)} {base}".strip(),
            OI_AGGREGATE_COLOR,
        )
    ]
    if _finite(delta_value):
        delta = float(delta_value)
        delta_text = f"ΔOI {fmt_oi(delta, signed=True)}"
        if index > 0:
            prev = data.oi_total[index - 1]
            if _finite(prev) and float(prev) > 0.0:
                pct = delta / float(prev) * 100.0
                delta_text += f" ({fmt_pct(pct, 2)})"
        tokens.append(HeaderToken(delta_text, _sign_color(delta)))
    if oi_show_exchanges:
        for ex in active:
            arr = data.oi_by_exchange.get(ex)
            if arr is None or index >= arr.size:
                continue
            ex_value = arr[index]
            if not _finite(ex_value):
                continue
            tokens.append(
                HeaderToken(
                    f"{EXCHANGE_SHORT.get(ex, ex)} "
                    f"{fmt_oi(float(ex_value), signed=False)}",
                    EXCHANGE_COLORS.get(ex, _MUTED),
                )
            )
    return PanelHeader(title, tuple(tokens))


def _cvd_header(
    data: ChartData,
    bundle: DashboardBundle,
    key: str,
    index: int,
) -> PanelHeader:
    if key == "spot_cvd":
        title = PANEL_TITLES["spot_cvd"]
        cvd_value = data.spot_cvd[index]
        delta_value = data.spot_delta[index]
        cvd_color = SPOT_CVD_COLOR
    else:
        title = PANEL_TITLES["fut_cvd"]
        cvd_value = data.fut_cvd[index]
        delta_value = data.fut_delta[index]
        cvd_color = FUT_CVD_COLOR
    tokens: list[HeaderToken] = []
    if _finite(cvd_value):
        tokens.append(
            HeaderToken(fmt_usd(float(cvd_value), signed=True), cvd_color)
        )
    else:
        tokens.append(HeaderToken("CVD —", _MUTED))
    if _finite(delta_value):
        delta = float(delta_value)
        tokens.append(HeaderToken(f"Δ {fmt_usd(delta)}", _sign_color(delta)))
    elif key == "spot_cvd" and bundle is not None and not bundle.spot_available:
        tokens.append(HeaderToken("Спот недоступен", _MUTED))
    else:
        tokens.append(HeaderToken("Δ —", _MUTED))
    return PanelHeader(title, tuple(tokens))


def _funding_header(
    data: ChartData,
    bundle: DashboardBundle,
    index: int,
    now_ms: int | None,
) -> PanelHeader:
    ts = int(data.times_ms[index]) if 0 <= index < data.n else 0
    tokens: list[HeaderToken] = []
    asof = data.funding_rate_asof(ts)
    if asof is not None:
        tokens.append(
            HeaderToken(
                f"на бар {fmt_rate(asof)}",
                FUNDING_POSITIVE if asof >= 0 else FUNDING_NEGATIVE,
            )
        )
    else:
        tokens.append(HeaderToken("на бар —", _MUTED))
    live = bundle.live_funding_rate_pct if bundle is not None else None
    if live is not None:
        live_value = float(live)
        tokens.append(
            HeaderToken(
                f"Live {fmt_rate(live_value)}",
                FUNDING_POSITIVE if live_value >= 0 else FUNDING_NEGATIVE,
            )
        )
    next_ts = bundle.next_funding_time_ms if bundle is not None else None
    if next_ts:
        text = f"выплата {format_utc_time(int(next_ts))}"
        if now_ms is not None:
            remaining = int(next_ts) - int(now_ms)
            if remaining > 0:
                text += f" · {fmt_countdown(remaining)}"
            else:
                text += " · сейчас"
        tokens.append(HeaderToken(text, _MUTED))
    return PanelHeader(PANEL_TITLES["funding"], tuple(tokens))


def build_panel_header(
    data: ChartData,
    bundle: DashboardBundle,
    key: str,
    index: int,
    *,
    first: int | None = None,
    last: int | None = None,
    price_mode: str = "candles",
    oi_mode: str = "line",
    oi_show_exchanges: bool = False,
    now_ms: int | None = None,
) -> PanelHeader:
    """Собирает инлайн-заголовок панели для бара ``index``."""
    n = data.n
    if n <= 0:
        return _fallback_header(PANEL_TITLES.get(key, key))
    idx = max(0, min(int(index), n - 1))
    lo = max(0, int(first)) if first is not None else 0
    hi = min(n - 1, int(last)) if last is not None else n - 1
    if hi < lo:
        lo, hi = 0, n - 1
    if key == "price":
        return _price_header(data, idx)
    if key == "oi":
        return _oi_header(data, bundle, idx, lo, hi, oi_mode, oi_show_exchanges)
    if key in ("spot_cvd", "fut_cvd"):
        return _cvd_header(data, bundle, key, idx)
    if key == "funding":
        return _funding_header(data, bundle, idx, now_ms)
    return _fallback_header(PANEL_TITLES.get(key, key))
