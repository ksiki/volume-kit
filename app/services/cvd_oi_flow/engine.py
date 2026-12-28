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
    if live is not None and int(live.index[0]) in {int(i) for i in closed.index}:
        live = None
    master = closed if live is None else pd.concat([closed, live]).sort_index()
    master = master[~master.index.duplicated(keep="last")]
    return master, (int(live.index[0]) if live is not None else None)

def _np_optional(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _numeric_column(frame: pd.DataFrame | None, name: str) -> np.ndarray:
    """Числовая колонка как float64-массив (NaN для отсутствующих значений)."""
    if frame is None:
        return np.empty(0, dtype=np.float64)
    if name not in frame.columns:
        return np.full(len(frame), np.nan, dtype=np.float64)
    return pd.to_numeric(frame[name], errors="coerce").to_numpy(
        dtype=np.float64, na_value=np.nan
    )


def _aligned_price_arrays(
    frame: pd.DataFrame, master_index: pd.Index
) -> tuple[np.ndarray, ...]:
    """Выравнивает OHLCV-колонки на master и подставляет fallback-значения.

    ВАЖНО: ``0.0`` — валидное значение и не считается пропуском (проверка через
    ``np.isfinite``, а не через truthiness).
    """
    aligned = frame.reindex(master_index)
    raw_open = _numeric_column(aligned, "open")
    open_arr = np.where(np.isfinite(raw_open), raw_open, 0.0)
    high_raw = _numeric_column(aligned, "high")
    high_arr = np.where(np.isfinite(high_raw), high_raw, open_arr)
    low_raw = _numeric_column(aligned, "low")
    low_arr = np.where(np.isfinite(low_raw), low_raw, open_arr)
    close_raw = _numeric_column(aligned, "close")
    close_arr = np.where(np.isfinite(close_raw), close_raw, open_arr)
    volume_raw = _numeric_column(aligned, "volume")
    volume_arr = np.where(np.isfinite(volume_raw), volume_raw, 0.0)
    quote_raw = _numeric_column(aligned, "quote_volume")
    quote_volume_arr = np.where(
        np.isfinite(quote_raw), quote_raw, close_arr * volume_arr
    )
    taker_raw = _numeric_column(aligned, "taker_buy")
    taker_buy_arr = np.where(np.isfinite(taker_raw), taker_raw, 0.0)
    taker_quote_raw = _numeric_column(aligned, "taker_buy_quote")
    taker_buy_quote_arr = np.where(
        np.isfinite(taker_quote_raw), taker_quote_raw, close_arr * taker_buy_arr
    )
    return (
        open_arr,
        high_arr,
        low_arr,
        close_arr,
        volume_arr,
        quote_volume_arr,
        taker_buy_arr,
        taker_buy_quote_arr,
    )


def _prepare_oi(
    raw: DashboardRaw, master_index: pd.Index, live_open: int | None
) -> tuple[
    dict[str, np.ndarray],
    dict[str, np.ndarray],
    pd.Series,
    pd.Series,
    int | None,
    np.ndarray,
]:
    """Векторно выравнивает OI (coin и USD) и строит честный агрегат.

    Агрегат маскируется конечностью Binance coin-OI: левее первого значения
    Binance остаётся NaN, чтобы не было ложной ступеньки на границе 30 дней.
    """
    master_ts = master_index.to_numpy(dtype=np.int64)
    n = len(master_ts)
    live_pos: int | None = None
    if live_open is not None and n > 0:
        pos = int(np.searchsorted(master_ts, int(live_open)))
        if pos < n and int(master_ts[pos]) == int(live_open):
            live_pos = pos

    def align_map(
        series_map: dict[str, pd.Series],
        live_map: dict[str, float | None],
    ) -> dict[str, np.ndarray]:
        aligned_out: dict[str, np.ndarray] = {}
        for ex, series in (series_map or {}).items():
            normalized = normalize_snapshots(series, raw.step_ms)
            if normalized.empty:
                arr = np.full(n, np.nan, dtype=np.float64)
            else:
                arr = np.array(
                    normalized.reindex(master_index).to_numpy(
                        dtype=np.float64, na_value=np.nan
                    ),
                    dtype=np.float64,
                    copy=True,
                )
            live_value = (live_map or {}).get(ex)
            if live_pos is not None and live_value is not None:
                value = _np_optional(live_value)
                if value is not None:
                    arr[live_pos] = value
            aligned_out[ex] = arr
        return aligned_out

    aligned_coin = align_map(raw.oi_by_exchange, raw.live_oi_by_exchange)
    aligned_usd = align_map(raw.oi_usd_by_exchange, raw.live_oi_usd_by_exchange)

    binance = aligned_coin.get("binance")
    oi_available_from: int | None = None
    if binance is not None:
        finite_idx = np.flatnonzero(np.isfinite(binance))
        if finite_idx.size:
            oi_available_from = int(master_ts[int(finite_idx[0])])
    bin_mask = (
        np.isfinite(binance) if binance is not None else np.zeros(n, dtype=bool)
    )

    totals = np.full(n, np.nan, dtype=np.float64)
    if aligned_coin:
        stack = np.vstack(list(aligned_coin.values()))
        sums = np.where(np.isfinite(stack), stack, 0.0).sum(axis=0)
        totals = np.where(bin_mask, sums, np.nan)

    usd_totals = np.full(n, np.nan, dtype=np.float64)
    if aligned_usd:
        stack_usd = np.vstack(list(aligned_usd.values()))
        sums_usd = np.where(np.isfinite(stack_usd), stack_usd, 0.0).sum(axis=0)
        has_any_usd = np.isfinite(stack_usd).any(axis=0)
        usd_totals = np.where(bin_mask & has_any_usd, sums_usd, np.nan)

    oi_delta = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        with np.errstate(invalid="ignore"):
            oi_delta[1:] = totals[1:] - totals[:-1]

    total_series = pd.Series(totals, index=master_index, dtype=float)
    usd_total_series = pd.Series(usd_totals, index=master_index, dtype=float)
    return (
        aligned_coin,
        aligned_usd,
        total_series,
        usd_total_series,
        oi_available_from,
        oi_delta,
    )


def _funding_arrays(series: pd.Series | None) -> tuple[np.ndarray, np.ndarray]:
    """Отсортированные массивы (funding_times_ms, funding_rates_pct)."""
    if series is None or len(series) == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    clean = pd.to_numeric(series, errors="coerce")
    finite_mask = np.isfinite(clean.to_numpy(dtype=np.float64, na_value=np.nan))
    clean = clean[finite_mask].sort_index()
    if clean.empty:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    return (
        clean.index.to_numpy(dtype=np.int64),
        clean.to_numpy(dtype=np.float64),
    )


def _funding_events(series: pd.Series | None) -> list[FundingEvent]:
    """Совместимый список событий funding (для UI/тестов)."""
    times, rates = _funding_arrays(series)
    return [FundingEvent(int(t), float(r)) for t, r in zip(times, rates)]



def build_dashboard_bundle(
    raw: DashboardRaw,
    params: DashboardParams,
    now_ms_value: int | None = None,
    *,
    include_bars: bool = True,
) -> DashboardBundle:
    """Векторный пересчёт панелей из сырого снимка (всегда заново)."""
    now = int(raw.fetched_at_ms if now_ms_value is None else now_ms_value)
    step_ms = int(raw.step_ms)
    fut = raw.fut_klines
    if fut is None or fut.empty:
        raise ValueError("Нет свечей Binance Futures для CVD & OI Flow")
    fut = fut[~fut.index.duplicated(keep="last")].sort_index()
    anchor_open_ms = int(fut.index[0])

    history_bars = max(1, int(getattr(params, "history_bars", params.visible_bars)))
    master, live_open = _select_master_bars(fut, step_ms, now, history_bars)
    if master.empty:
        raise ValueError("После фильтрации не осталось баров для CVD & OI Flow")
    master_index = pd.Index(master.index.to_numpy(dtype=np.int64))
    times_ms = master_index.to_numpy(dtype=np.int64)
    n = len(times_ms)

    # CVD считается по всему загруженному массиву raw (якорь = первый бар).
    fut_delta_full = _delta_usd_series(fut)
    fut_cvd_full, fut_break_full = _cumulative_cvd(
        fut_delta_full, str(params.cvd_mode)
    )
    fut_cvd_arr = fut_cvd_full.reindex(master_index).to_numpy(
        dtype=np.float64, na_value=np.nan
    )
    fut_break_arr = fut_break_full.reindex(
        master_index, fill_value=False
    ).to_numpy(dtype=bool)

    (
        open_arr,
        high_arr,
        low_arr,
        close_arr,
        volume_arr,
        quote_volume_arr,
        taker_buy_arr,
        taker_buy_quote_arr,
    ) = _aligned_price_arrays(fut, master_index)
    fut_delta_master = 2.0 * taker_buy_quote_arr - quote_volume_arr

    spot = raw.spot_klines
    spot_available = bool(raw.spot_available and spot is not None and not spot.empty)
    if spot_available:
        spot = spot[~spot.index.duplicated(keep="last")].sort_index()
        spot_delta_full = _delta_usd_series(spot)
        spot_cvd_full, spot_break_full = _cumulative_cvd(
            spot_delta_full, str(params.cvd_mode)
        )
        spot_delta_arr = spot_delta_full.reindex(master_index).to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        spot_cvd_arr = spot_cvd_full.reindex(master_index).to_numpy(
            dtype=np.float64, na_value=np.nan
        )
        spot_break_arr = spot_break_full.reindex(
            master_index, fill_value=False
        ).to_numpy(dtype=bool)
        spot_cvd_available = bool(np.isfinite(spot_cvd_arr).any())
    else:
        spot_delta_arr = np.full(n, np.nan, dtype=np.float64)
        spot_cvd_arr = np.full(n, np.nan, dtype=np.float64)
        spot_break_arr = np.zeros(n, dtype=bool)
        spot_cvd_available = False

    (
        oi_aligned,
        oi_usd_aligned,
        oi_total_series,
        oi_usd_total_series,
        oi_available_from,
        oi_delta_arr,
    ) = _prepare_oi(raw, master_index, live_open)
    oi_active = [ex for ex, arr in oi_aligned.items() if np.isfinite(arr).any()]
    oi_usd_active = [
        ex for ex, arr in oi_usd_aligned.items() if np.isfinite(arr).any()
    ]
    oi_available = bool(oi_total_series.notna().any())

    funding_times_ms, funding_rates_pct = _funding_arrays(raw.funding_series)
    funding_events = [
        FundingEvent(int(t), float(r))
        for t, r in zip(funding_times_ms, funding_rates_pct)
    ]
    premium = raw.premium


    premium_basis_pct = None
    if (
        raw.premium_klines is not None
        and not raw.premium_klines.empty
        and "basis_pct" in raw.premium_klines.columns
    ):
        premium_basis_pct = (
            pd.to_numeric(raw.premium_klines["basis_pct"], errors="coerce")
            .reindex(master_index)
            .to_numpy(dtype=np.float64, na_value=np.nan)
        )

    oi_total_arr = oi_total_series.to_numpy(dtype=np.float64, na_value=np.nan)
    oi_usd_total_arr = oi_usd_total_series.to_numpy(
        dtype=np.float64, na_value=np.nan
    )
    live_pos: int | None = None
    if live_open is not None:
        pos = int(np.searchsorted(times_ms, int(live_open)))
        if pos < n and int(times_ms[pos]) == int(live_open):
            live_pos = pos
    oi_ex_names = list(oi_aligned.keys())

    bars: list[DashboardBar] = []
    if include_bars:
        for i in range(n):
            ts = int(times_ms[i])
            is_live = live_pos is not None and i == live_pos
            progress = (
                max(0.0, min(1.0, (now - ts) / max(1, step_ms)))
                if is_live
                else 1.0
            )
            bars.append(
                DashboardBar(
                    open_time_ms=ts,
                    close_time_ms=ts + step_ms,
                    open=float(open_arr[i]),
                    high=float(high_arr[i]),
                    low=float(low_arr[i]),
                    close=float(close_arr[i]),
                    volume=float(volume_arr[i]),
                    quote_volume=float(quote_volume_arr[i]),
                    taker_buy=float(taker_buy_arr[i]),
                    taker_buy_quote=float(taker_buy_quote_arr[i]),
                    fut_delta_usd=float(fut_delta_master[i]),
                    spot_delta_usd=_np_optional(spot_delta_arr[i]),
                    fut_cvd_usd=_np_optional(fut_cvd_arr[i]),
                    spot_cvd_usd=_np_optional(spot_cvd_arr[i]),
                    fut_cvd_break_before=bool(fut_break_arr[i]),
                    spot_cvd_break_before=bool(spot_break_arr[i]),
                    oi_total=_np_optional(oi_total_arr[i]),
                    oi_by_exchange={
                        ex: _np_optional(oi_aligned[ex][i])
                        for ex in oi_ex_names
                    },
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
        bar_count=n,
        step_ms=step_ms,
        spot_available=spot_available,
        spot_symbol=raw.spot_symbol,
        spot_cvd_available=spot_cvd_available,
        oi_available=oi_available,
        oi_available_from_ms=oi_available_from,
        oi_active_exchanges=oi_active,
        oi_series_by_exchange={
            ex: pd.Series(arr, index=master_index, dtype=float)
            for ex, arr in oi_aligned.items()
        },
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
        times_ms=times_ms,
        open_arr=open_arr,
        high_arr=high_arr,
        low_arr=low_arr,
        close_arr=close_arr,
        volume_arr=volume_arr,
        quote_volume_arr=quote_volume_arr,
        fut_delta_usd=fut_delta_master,
        spot_delta_usd=spot_delta_arr,
        fut_cvd_usd=fut_cvd_arr,
        spot_cvd_usd=spot_cvd_arr,
        fut_cvd_breaks=fut_break_arr,
        spot_cvd_breaks=spot_break_arr,
        oi_total=oi_total_arr,
        oi_delta=oi_delta_arr,
        oi_usd_total=oi_usd_total_arr,
        oi_by_exchange=dict(oi_aligned),
        oi_usd_by_exchange=dict(oi_usd_aligned),
        oi_usd_active_exchanges=oi_usd_active,
        funding_times_ms=funding_times_ms,
        funding_rates_pct=funding_rates_pct,
        anchor_open_ms=anchor_open_ms,
        premium_basis_pct=premium_basis_pct,
    )

