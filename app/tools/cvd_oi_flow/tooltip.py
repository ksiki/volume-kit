"""Формирование HTML-тултипа CVD & OI Flow (без Qt).

Текст и разметка 1:1 повторяют прежний ``CvdOiFlowChart._tooltip_html``,
но данные берутся из колоночного ``ChartData``.
"""

from __future__ import annotations

import math

from app.services.cvd_oi_flow.models import DashboardBundle
from app.tools.cvd_oi_flow.chart_data import ChartData
from app.tools.cvd_oi_flow.labels import (
    EXCHANGE_SHORT,
    fmt_oi,
    fmt_rate,
    fmt_usd,
    format_datetime,
)


def fmt_num(value: float | None, digits: int = 2, signed: bool = True) -> str:
    if value is None or not math.isfinite(float(value)):
        return "—"
    number = float(value)
    pattern = f"{{:+.{digits}f}}" if signed else f"{{:,.{digits}f}}"
    text = pattern.format(number)
    if signed and abs(number) >= 1000:
        sign = "+" if number >= 0 else "-"
        text = sign + f"{abs(number):,.{digits}f}"
    return text


def _opt(value) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def build_tooltip_html(
    data: ChartData, bundle: DashboardBundle, index: int
) -> str:
    base = bundle.base_asset if bundle is not None else ""
    tz = bundle.params.tz_offset_hours if bundle is not None else 0
    tf = bundle.timeframe if bundle is not None else ""
    ts = int(data.times_ms[index])
    header = (
        f'<b style="color:#F8FAFC;">'
        f"{format_datetime(ts, tz)}</b> "
        f'<span style="color:#94A3B8;">{tf}</span>'
    )
    if data.is_live(index):
        progress = max(0, min(100, round(data.live_progress * 100.0)))
        header += f' <span style="color:#FBBF24;">LIVE {progress}%</span>'
    rows = [header]
    open_v = data.open[index]
    high_v = data.high[index]
    low_v = data.low[index]
    close_v = data.close[index]
    rows.append(
        "O: "
        + fmt_num(open_v, 4, signed=False)
        + " · H: "
        + fmt_num(high_v, 4, signed=False)
        + " · L: "
        + fmt_num(low_v, 4, signed=False)
        + " · C: "
        + fmt_num(close_v, 4, signed=False)
    )
    rows.append(
        f'<span style="color:#94A3B8;">Объём: '
        f"{fmt_usd(data.quote_volume[index], signed=False)}</span>"
    )
    rows.append(
        f"Futures delta: <b>{fmt_usd(data.fut_delta[index])}</b>"
    )
    spot_delta = data.spot_delta[index]
    if math.isfinite(float(spot_delta)):
        rows.append(f"Spot delta: <b>{fmt_usd(float(spot_delta))}</b>")
    else:
        rows.append('<span style="color:#94A3B8;">Spot: недоступен</span>')
    rows.append(
        f"Futures CVD: <b>{fmt_usd(_opt(data.fut_cvd[index]))}</b> · "
        f"Spot CVD: <b>{fmt_usd(_opt(data.spot_cvd[index]))}</b>"
    )
    oi_value = data.oi_total[index]
    if math.isfinite(float(oi_value)):
        rows.append(f"OI: <b>{fmt_oi(float(oi_value))} {base}</b>".strip())
        parts: list[str] = []
        for ex, arr in data.oi_by_exchange.items():
            value = arr[index]
            if not math.isfinite(float(value)):
                continue
            short = EXCHANGE_SHORT.get(ex, ex)
            parts.append(f"{short} {fmt_oi(float(value))}")
        if parts:
            rows.append(
                f'<span style="color:#94A3B8;">{" · ".join(parts)}</span>'
            )
    else:
        boundary = bundle.oi_available_from_ms if bundle is not None else None
        if boundary is not None and ts < boundary:
            rows.append(
                '<span style="color:#94A3B8;">OI: нет истории (>30д)</span>'
            )
        else:
            rows.append('<span style="color:#94A3B8;">OI: —</span>')
    funding = data.funding_rate_asof(ts)
    rows.append(
        f'<span style="color:#94A3B8;">Фандинг: '
        f"{fmt_rate(funding) if funding is not None else '—'}</span>"
    )
    return "<br>".join(rows)
