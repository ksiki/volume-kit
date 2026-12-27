"""HTML-тултип свечи и мульти-бар зоны + числовые форматтеры графика."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from app.services.oi_regime.models import (
    SPOT_STATUS_DIV,
    SPOT_STATUS_PASSIVE,
    SPOT_STATUS_SYNC,
    MultiBarZone,
)
from app.tools.oi_regime.labels import (
    multi_zone_subtype_description,
    multi_zone_subtype_title,
    multi_zone_title,
    regime_badge_text,
)
from app.ui.theme import PALETTE

_EXCHANGE_SHORT: dict[str, str] = {
    "binance": "Bin",
    "bybit": "Byb",
    "okx": "OKX",
}
_EXCHANGE_LONG: dict[str, str] = {
    "binance": "Binance",
    "bybit": "Bybit",
    "okx": "OKX",
}


def _fmt_atr_short(value: float | None) -> str:
    """Компактная цена ATR для тултипа свечи."""
    if value is None or not math.isfinite(value):
        return "—"
    if abs(value) >= 100:
        return f"${value:,.1f}"
    if abs(value) >= 1:
        return f"${value:,.2f}"
    return f"${value:.4f}"


def _fmt_num(value: float | None, digits: int = 2, signed: bool = True) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    pattern = f"{{:+.{digits}f}}" if signed else f"{{:,.{digits}f}}"
    text = pattern.format(value)
    if signed and abs(value) >= 1000:
        sign = "+" if value >= 0 else "-"
        text = sign + f"{abs(value):,.{digits}f}"
    return text


def _fmt_z(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value:+.2f}σ"


def _fmt_duration(ms: int) -> str:
    """Компактная человекочитаемая длительность для линейки измерений."""
    minutes = int(max(0, ms) // 60_000)
    if minutes >= 1440:
        return f"{minutes // 1440}д {minutes % 1440 // 60}ч"
    if minutes >= 60:
        return f"{minutes // 60}ч {minutes % 60}м"
    return f"{minutes}м"


def _plural_bars(count: int) -> str:
    """Склонение слова «свеча» для подсказок."""
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} свеча"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} свечи"
    return f"{count} свечей"


def zone_time_range(chart, zone: MultiBarZone) -> str:
    """Диапазон времени зоны по границам свечей."""
    tz = chart._params.tz_offset_hours if chart._params is not None else 0
    start = datetime.fromtimestamp(zone.start_time_ms / 1000.0, tz=timezone.utc) + timedelta(
        hours=tz
    )
    end = datetime.fromtimestamp(
        (zone.end_time_ms + 1) / 1000.0, tz=timezone.utc
    ) + timedelta(hours=tz)
    if start.date() == end.date():
        return f"{start:%H:%M}–{end:%H:%M}"
    return f"{start:%d.%m %H:%M}–{end:%d.%m %H:%M}"


def multi_zone_tooltip_html(chart, zone: MultiBarZone) -> str:
    """Понятный структурированный блок многобарной зоны для тултипа."""
    base = chart._bundle.base_asset if chart._bundle is not None else ""
    base_suffix = f" {base}" if base else ""
    title = multi_zone_title(zone.regime_key)
    span = zone_time_range(chart, zone)
    header = (
        f'<span style="color:{zone.color};"><b>Мульти-бар '
        f"({_plural_bars(zone.bar_count)} · {span}): {title}</b></span>"
    )
    pct_part = (
        f" ({zone.sum_delta_oi_pct:+.2f}%)"
        if zone.sum_delta_oi_pct is not None
        else ""
    )
    body = (
        f'<span style="color:#CBD5E1;">ΣΔOI: '
        f"<b>{_fmt_num(zone.sum_delta_oi)}{base_suffix}</b>{pct_part} "
        f"(Z {_fmt_z(zone.peak_z_doi)}) · ΣΔ: "
        f"<b>{_fmt_num(zone.sum_fut_delta)}{base_suffix}</b> "
        f"(Z {_fmt_z(zone.peak_z_delta)})</span>"
    )
    subtype_line = ""
    if zone.subtype:
        sub_title = multi_zone_subtype_title(zone.subtype)
        sub_desc = multi_zone_subtype_description(zone.subtype)
        subtype_line = (
            f'<br><span style="color:#CBD5E1;">Подтип: <b>{sub_title}</b>'
            + (f" — {sub_desc}" if sub_desc else "")
            + "</span>"
        )
    return header + "<br>" + body + subtype_line


def tooltip_html(chart, bar) -> str:
    """Подробный HTML-тултип свечи (всегда доступен в crosshair/hover)."""
    params = chart._params
    base = chart._bundle.base_asset if chart._bundle is not None else ""
    regime_color = bar.color or PALETTE["text_muted"]
    regime = bar.regime_label or "Обычная свеча"
    live = ""
    if bar.is_live:
        progress = max(0, min(100, int(round(bar.live_progress * 100.0))))
        live = f' <span style="color:#FBBF24;">LIVE {progress}%</span>'
    est = (
        ' <span style="color:#FBBF24;">(старт OI оценочный)</span>'
        if bar.live_start_estimated
        else ""
    )
    tf_label = params.timeframe if params else ""
    depth_label = f" · график {len(chart._bars)} бар" if chart._bars else ""
    rows = [
        f'<b style="color:#F8FAFC;">{chart._format_datetime(bar.open_time_ms)}</b>'
        f' <span style="color:#94A3B8;">{tf_label}{depth_label}</span>{live}{est}',
    ]
    badge = regime_badge_text(bar.regime_key, bar.regime_label, bar.is_absorption)
    if badge:
        rows.append(
            f'<span style="color:{regime_color};"><b>{badge}</b> '
            f'<span style="color:#94A3B8;">{regime}</span></span>'
        )
    else:
        rows.append(f'<span style="color:#94A3B8;">{regime}</span>')
    base_suffix = f" {base}" if base else ""
    if bar.delta_oi_total is not None:
        pct_part = (
            f' · <b>{bar.delta_oi_pct:+.2f}%</b>'
            if bar.delta_oi_pct is not None
            else ""
        )
        led_part = ""
        if (
            bar.is_single_exchange_led
            and bar.dominant_exchange
            and bar.dominant_share is not None
        ):
            label = _EXCHANGE_LONG.get(bar.dominant_exchange, bar.dominant_exchange)
            led_part = (
                f' <span style="color:#F472B6;">'
                f"({label} {bar.dominant_share * 100.0:.0f}%)</span>"
            )
        z_scale_tag = (
            ' <span style="color:#FBBF24;">(абс. ΔOI)</span>'
            if bar.z_doi_source == "abs"
            else ""
        )
        rows.append(
            f'ΔOI: <b>{_fmt_num(bar.delta_oi_total)}{base_suffix}</b>{pct_part} '
            f'<span style="color:#94A3B8;">({_fmt_z(bar.z_doi)})</span>'
            f"{z_scale_tag}{led_part}"
        )
        rows.extend(_exchange_rows(bar, base_suffix))
    else:
        rows.append('<span style="color:#94A3B8;">ΔOI: нет данных</span>')
    rows.extend(_volatility_rows(bar, base_suffix))
    rows.extend(_spot_and_context_rows(chart, bar))
    return "<br>".join(rows)


def _exchange_rows(bar, base_suffix: str) -> list[str]:
    if len(bar.delta_oi_by_exchange) < 2:
        return []
    parts: list[str] = []
    for ex in ("binance", "bybit", "okx"):
        value = bar.delta_oi_by_exchange.get(ex)
        if value is None:
            continue
        parts.append(f"{_EXCHANGE_SHORT.get(ex, ex)} {_fmt_num(value)}")
    if not parts:
        return []
    return [f'<span style="color:#94A3B8;">{" · ".join(parts)}{base_suffix}</span>']


def _volatility_rows(bar, base_suffix: str) -> list[str]:
    rows: list[str] = []
    if bar.atr14 is not None:
        atr_pct = f" ({bar.atr14_pct:.2f}%)" if bar.atr14_pct is not None else ""
        volatility = f"ATR(14): {_fmt_atr_short(bar.atr14)}{atr_pct}"
        if bar.range_atr is not None:
            volatility += f" · Свеча: {bar.range_atr:.2f}× ATR"
        rows.append(f'<span style="color:#94A3B8;">{volatility}</span>')
    else:
        rows.append('<span style="color:#94A3B8;">ATR(14): —</span>')
    rows.append(
        f"Фьюч. дельта: <b>{_fmt_num(bar.fut_delta)}{base_suffix}</b> "
        f'<span style="color:#94A3B8;">({_fmt_z(bar.z_fut_delta)})</span>'
    )
    return rows


def _spot_and_context_rows(chart, bar) -> list[str]:
    base = chart._bundle.base_asset if chart._bundle is not None else ""
    base_suffix = f" {base}" if base else ""
    rows: list[str] = []
    if bar.spot_available:
        status_map = {
            SPOT_STATUS_SYNC: '<span style="color:#34D399;">✓ Подтверждение</span>',
            SPOT_STATUS_DIV: '<span style="color:#FBBF24;">⚡ Дивергенция</span>',
            SPOT_STATUS_PASSIVE: '<span style="color:#D97706;">○ Пассивный спот</span>',
        }
        status = status_map.get(
            bar.spot_status, '<span style="color:#94A3B8;">нейтрально</span>'
        )
        rows.append(
            f"Спот дельта: <b>{_fmt_num(bar.spot_delta)}{base_suffix}</b> "
            f'<span style="color:#94A3B8;">({_fmt_z(bar.z_spot_delta)})</span> {status}'
        )
    else:
        rows.append('<span style="color:#94A3B8;">Спот: недоступен</span>')
    if bar.is_absorption:
        kind_parts: list[str] = []
        if bar.is_standalone_absorption:
            kind_parts.append("без всплеска OI")
        if bar.absorption_kind == "two_bar":
            kind_parts.append("2 бара")
        elif bar.absorption_kind == "single":
            kind_parts.append("1 бар")
        suffix = f" ({', '.join(kind_parts)})" if kind_parts else ""
        rows.append(
            f'<span style="color:#FBBF24;">⚠ Поглощение{suffix}: '
            f'{bar.absorption_reason or "да"}</span>'
        )
    else:
        rows.append('<span style="color:#94A3B8;">Поглощение: нет</span>')
    if bar.basis_pct is not None or bar.funding_rate is not None:
        basis = f"{bar.basis_pct:+.3f}%" if bar.basis_pct is not None else "—"
        funding = f"{bar.funding_rate:+.4f}%" if bar.funding_rate is not None else "—"
        rows.append(
            f'<span style="color:#94A3B8;">Базис: {basis} · Фандинг: {funding}</span>'
        )
    zone = chart._hover_zone
    if zone is None:
        zone = chart._zone_for_index(chart._hover_index)
    if zone is not None:
        rows.append(multi_zone_tooltip_html(chart, zone))
    return rows


def _tooltip_cache_key(chart, index: int, zone: MultiBarZone | None) -> tuple:
    zone_key = (
        (zone.regime_key, zone.start_index, zone.end_index, zone.subtype)
        if zone is not None
        else None
    )
    return (
        int(index),
        getattr(chart, "_data_version", 0),
        zone_key,
        chart._show_multi_bar,
        chart._show_spot_z,
        chart._spot_track_available,
    )


def update_tooltip(chart) -> None:
    """Пересобирает и показывает HTML-тултип для текущего hover-бара.

    HTML не пересобирается, если индекс свечи и активная hover-зона не
    изменились с прошлого вызова (движение мыши внутри того же бара).
    """
    index = chart._hover_index
    if index is None or not (0 <= index < len(chart._bars)):
        chart._tooltip.hide()
        chart._tooltip_key = None
        return
    bar = chart._bars[index]
    zone = chart._hover_zone
    if zone is None:
        zone = chart._zone_for_index(index)
    key = _tooltip_cache_key(chart, index, zone)
    if key == getattr(chart, "_tooltip_key", None):
        position_tooltip(chart)
        if not chart._tooltip.isVisible():
            chart._tooltip.show()
            chart._tooltip.raise_()
        return
    chart._tooltip_key = key
    chart._tooltip_label.setMaximumWidth(max(220, min(340, chart.width() - 40)))
    chart._tooltip_label.setText(tooltip_html(chart, bar))
    chart._tooltip.adjustSize()
    position_tooltip(chart)
    chart._tooltip.show()
    chart._tooltip.raise_()


def position_tooltip(chart) -> None:
    """Держит тултип рядом с курсором, не выходя за пределы виджета."""
    pos = chart._hover_pos
    if pos is None or not chart._tooltip.isVisible():
        return
    x = int(pos.x() + 14)
    y = int(pos.y() + 14)
    x = max(4, min(x, chart.width() - chart._tooltip.width() - 4))
    y = max(4, min(y, chart.height() - chart._tooltip.height() - 4))
    chart._tooltip.move(x, y)
