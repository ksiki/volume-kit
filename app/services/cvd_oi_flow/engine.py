"""Расчёт CVD & OI Flow: CVD в USDT, агрегат OI и funding-события (без Qt)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from app.services.cvd_oi_flow.models import (
    DashboardBar,
    DashboardBundle,
    DashboardParams,
    DashboardRaw,
    FundingEvent,
)
from app.services.market_data.api_utils import (
    EXCHANGE_LABELS,
    base_asset,
    normalize_snapshots,
)

_DAY_MS = 86_400_000


def _delta_usd_series(frame: pd.DataFrame) -> pd.Series:
    """Дельта бара в USDT: 2 * taker_buy_quote - quote_volume."""
    if frame is None or frame.empty:
        return pd.Series(dtype=float)
    close = pd.to_numeric(frame.get("close"), errors="coerce").astype(float)
    volume = pd.to_numeric(frame.get("volume"), errors="coerce").astype(float)
    quote_volume = pd.to_numeric(
        frame.get("quote_volume", close * volume), errors="coerce"
    ).astype(float)
    taker_buy = pd.to_numeric(frame.get("taker_buy"), errors="coerce").astype(float)
    taker_buy_quote = pd.to_numeric(
        frame.get("taker_buy_quote", close * taker_buy), errors="coerce"
    ).astype(float)
    return (2.0 * taker_buy_quote - quote_volume).astype(float)


def _cumulative_cvd(
    delta: pd.Series, mode: str
) -> tuple[pd.Series, pd.Series]:
    """Считает CVD заново по всему переданному ряду.

    ``window`` — cumsum от первого загруженного бара; ``utc`` — сброс в 00:00 UTC
    с флагом разрыва на первом баре каждого UTC-дня.
    """
    values = pd.to_numeric(delta, errors="coerce").astype(float)
    if values.empty:
        return values.copy(), pd.Series(dtype=bool)
    if str(mode).lower() == "utc":
        ts = values.index.to_numpy(dtype=np.int64)
        days = (ts // _DAY_MS).astype(np.int64)
        cum = values.groupby(days).cumsum()
        day_series = pd.Series(days, index=values.index)
        break_before = ~day_series.duplicated()
        return cum.astype(float), break_before.astype(bool)
    cum = values.cumsum()
    return cum.astype(float), pd.Series(False, index=values.index, dtype=bool)


def _safe_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _select_master_bars(
    fut: pd.DataFrame, step_ms: int, now_ms_value: int, visible_bars: int
) -> tuple[pd.DataFrame, int | None]:
    """Закрытые бары для отображения плюс текущий открытый бар (если есть)."""
    closed = fut.loc[fut.index + step_ms <= now_ms_value].tail(max(1, visible_bars))
    live_open = (now_ms_value // step_ms) * step_ms
    live = fut.loc[[live_open]] if live_open in fut.index else None
    if live is not None and int(live.index[0]) in set(int(i) for i in closed.index):
        live = None
    master = closed if live is None else pd.concat([closed, live]).sort_index()
    master = master[~master.index.duplicated(keep="last")]
    return master, (int(live.index[0]) if live is not None else None)

def _prepare_oi(
    raw: DashboardRaw, master_index: pd.Index, live_open: int | None
) -> tuple[dict[str, pd.Series], pd.Series, int | None]:
    """Выравнивает OI по биржам и строит честный агрегат.

    Левее первого значения Binance агрегат остаётся NaN: не подменяем его суммой
    Bybit/OKX, чтобы не возникало ложной ступеньки на границе 30 дней.
    """
    aligned_by_exchange: dict[str, pd.Series] = {}
    for ex, series in raw.oi_by_exchange.items():
        normalized = normalize_snapshots(series, raw.step_ms)
        aligned = normalized.reindex(master_index)
        live_value = raw.live_oi_by_exchange.get(ex)
        if live_open is not None and live_value is not None and live_open in aligned.index:
            aligned.loc[live_open] = float(live_value)
        aligned_by_exchange[ex] = aligned.astype(float)

    binance = aligned_by_exchange.get("binance")
    oi_available_from: int | None = None
    if binance is not None:
        valid = binance.dropna()
        if not valid.empty:
            oi_available_from = int(valid.index[0])

    totals: list[float | None] = []
    for ts in master_index:
        bin_value = _safe_float(binance.get(ts)) if binance is not None else None
        if bin_value is None:
            totals.append(None)
            continue
        values = [
            value
            for value in (
                _safe_float(series.get(ts)) for series in aligned_by_exchange.values()
            )
            if value is not None
        ]
        totals.append(float(sum(values)) if values else None)
    total_series = pd.Series(totals, index=master_index, dtype=float)
    return aligned_by_exchange, total_series, oi_available_from


def _funding_events(series: pd.Series | None) -> list[FundingEvent]:
    if series is None or series.empty:
        return []
    events: list[FundingEvent] = []
    for ts, value in series.sort_index().items():
        rate = _safe_float(value)
        if rate is None:
            continue
        events.append(FundingEvent(int(ts), rate))
    return events



def build_dashboard_bundle(
    raw: DashboardRaw,
    params: DashboardParams,
    now_ms_value: int | None = None,
) -> DashboardBundle:
    """Полный пересчёт панелей из сырого снимка (всегда заново, без инкрементов)."""
    now = int(raw.fetched_at_ms if now_ms_value is None else now_ms_value)
    step_ms = int(raw.step_ms)
    fut = raw.fut_klines
    if fut is None or fut.empty:
        raise ValueError("Нет свечей Binance Futures для CVD & OI Flow")
    fut = fut[~fut.index.duplicated(keep="last")].sort_index()

    master, live_open = _select_master_bars(fut, step_ms, now, params.visible_bars)
    if master.empty:
        raise ValueError("После фильтрации не осталось баров для CVD & OI Flow")
    master_index = pd.Index(master.index.to_numpy(dtype=np.int64))

    # CVD всегда пересчитывается по всему загруженному массиву raw.
    fut_delta_full = _delta_usd_series(fut)
    fut_cvd_full, fut_break_full = _cumulative_cvd(
        fut_delta_full, str(params.cvd_mode)
    )
    fut_cvd = fut_cvd_full.reindex(master_index)
    fut_break = fut_break_full.reindex(master_index, fill_value=False).astype(bool)

    spot = raw.spot_klines
    spot_available = bool(raw.spot_available and spot is not None and not spot.empty)
    if spot_available:
        spot = spot[~spot.index.duplicated(keep="last")].sort_index()
        spot_delta_full = _delta_usd_series(spot)
        spot_cvd_full, spot_break_full = _cumulative_cvd(
            spot_delta_full, str(params.cvd_mode)
        )
        spot_delta = spot_delta_full.reindex(master_index)
        spot_cvd = spot_cvd_full.reindex(master_index)
        spot_break = spot_break_full.reindex(
            master_index, fill_value=False
        ).astype(bool)
        spot_cvd_available = bool(spot_cvd.notna().any())
    else:
        spot_delta = pd.Series(np.nan, index=master_index, dtype=float)
        spot_cvd = pd.Series(np.nan, index=master_index, dtype=float)
        spot_break = pd.Series(False, index=master_index, dtype=bool)
        spot_cvd_available = False

    oi_aligned, oi_total_series, oi_available_from = _prepare_oi(
        raw, master_index, live_open
    )
    oi_active = [
        ex for ex, series in oi_aligned.items() if not series.dropna().empty
    ]
    oi_available = bool(oi_total_series.notna().any())

    funding_events = _funding_events(raw.funding_series)
    premium = raw.premium


    bars: list[DashboardBar] = []
    for ts in master_index:
        row = fut.loc[ts]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[-1]
        open_price = _safe_float(row.get("open")) or 0.0
        high = _safe_float(row.get("high")) or open_price
        low = _safe_float(row.get("low")) or open_price
        close = _safe_float(row.get("close")) or open_price
        volume = _safe_float(row.get("volume")) or 0.0
        quote_volume = _safe_float(row.get("quote_volume"))
        if quote_volume is None:
            quote_volume = close * volume
        taker_buy = _safe_float(row.get("taker_buy")) or 0.0
        taker_buy_quote = _safe_float(row.get("taker_buy_quote"))
        if taker_buy_quote is None:
            taker_buy_quote = close * taker_buy
        is_live = live_open is not None and int(ts) == live_open
        progress = (
            max(0.0, min(1.0, (now - int(ts)) / max(1, step_ms)))
            if is_live
            else 1.0
        )
        oi_by_exchange = {
            ex: _safe_float(series.get(ts)) for ex, series in oi_aligned.items()
        }
        bars.append(
            DashboardBar(
                open_time_ms=int(ts),
                close_time_ms=int(ts) + step_ms,
                open=open_price,
                high=high,
                low=low,
                close=close,
                volume=volume,
                quote_volume=quote_volume,
                taker_buy=taker_buy,
                taker_buy_quote=taker_buy_quote,
                fut_delta_usd=float(2.0 * taker_buy_quote - quote_volume),
                spot_delta_usd=_safe_float(spot_delta.get(ts)),
                fut_cvd_usd=_safe_float(fut_cvd.get(ts)),
                spot_cvd_usd=_safe_float(spot_cvd.get(ts)),
                fut_cvd_break_before=bool(fut_break.get(ts, False)),
                spot_cvd_break_before=bool(spot_break.get(ts, False)),
                oi_total=_safe_float(oi_total_series.get(ts)),
                oi_by_exchange=oi_by_exchange,
                is_live=is_live,
                live_progress=progress,
            )
        )

    tz = int(params.tz_offset_hours)
    display_time = datetime.fromtimestamp(now / 1000.0, tz=timezone.utc) + timedelta(
        hours=tz
    )
    secondary = [
        EXCHANGE_LABELS.get(ex, ex) for ex in oi_active if ex in ("bybit", "okx")
    ]
    sources_label = "Binance" + (" + " + " + ".join(secondary) if secondary else "")

    return DashboardBundle(
        symbol=raw.symbol,
        base_asset=base_asset(raw.symbol),
        timeframe=raw.timeframe,
        params=params,
        bars=bars,
        step_ms=step_ms,
        spot_available=spot_available,
        spot_symbol=raw.spot_symbol,
        spot_cvd_available=spot_cvd_available,
        oi_available=oi_available,
        oi_available_from_ms=oi_available_from,
        oi_active_exchanges=oi_active,
        oi_series_by_exchange=oi_aligned,
        oi_total_series=oi_total_series,
        funding_events=funding_events,
        funding_available=bool(funding_events),
        live_funding_rate_pct=(
            premium.last_funding_rate_pct if premium is not None else None
        ),
        next_funding_time_ms=(
            premium.next_funding_time_ms if premium is not None else None
        ),
        mark_price=premium.mark_price if premium is not None else None,
        index_price=premium.index_price if premium is not None else None,
        warnings=list(raw.warnings),
        updated_at=display_time.strftime("%H:%M:%S"),
        updated_at_ms=now,
        live_open_time_ms=live_open,
        sources_label=sources_label,
    )

