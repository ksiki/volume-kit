"""Расчёт CVD & OI Flow: CVD в USDT, агрегат OI и funding-события (без Qt)."""

from __future__ import annotations

import math
from dataclasses import dataclass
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
    EXCHANGE_ORDER,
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

    * ``window`` — cumsum от первого загруженного бара;
    * ``visible`` — то же, что window (ре-якорь делается при отрисовке, без
      пересчёта движка и без сети);
    * ``utc`` — сброс в 00:00 UTC с флагом разрыва на первом баре суток;
    * ``week`` — сброс в понедельник 00:00 UTC с флагом разрыва на первом
      баре недели.
    """
    values = pd.to_numeric(delta, errors="coerce").astype(float)
    if values.empty:
        return values.copy(), pd.Series(dtype=bool)
    mode_clean = str(mode).lower()
    if mode_clean in ("utc", "week"):
        ts = values.index.to_numpy(dtype=np.int64)
        days = (ts // _DAY_MS).astype(np.int64)
        if mode_clean == "week":
            # 1970-01-01 — четверг: +3 сдвигает начало недели на понедельник.
            groups = (days + 3) // 7
        else:
            groups = days
        cum = values.groupby(groups).cumsum()
        group_series = pd.Series(groups, index=values.index)
        break_before = ~group_series.duplicated()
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


def _ordered_map(arrays: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Детерминированный порядок бирж: Binance → Bybit → OKX → прочие."""
    ordered = {ex: arrays[ex] for ex in EXCHANGE_ORDER if ex in arrays}
    for ex, arr in arrays.items():
        if ex not in ordered:
            ordered[ex] = arr
    return ordered


def _coverage_count(arrays: list[np.ndarray], n: int) -> np.ndarray:
    """Число конечных бирж на каждый бар (uint8)."""
    count = np.zeros(n, dtype=np.uint8)
    for arr in arrays:
        count += np.isfinite(arr).astype(np.uint8)
    return count


def _pairwise_delta(arrays: list[np.ndarray], mask: np.ndarray) -> np.ndarray:
    """Точная пошаговая ΔOI без ступенек смены состава бирж.

    Для бара ``i`` суммируются только ``(ex[i] - ex[i-1])`` по биржам,
    конечным на ОБОИХ барах. Биржа, впервые появившаяся на баре ``i``,
    исключается из дельты этого бара — уровень не даёт ложного скачка.
    Результат маскируется ``mask`` (доступность Binance).
    """
    n = int(mask.size)
    delta = np.zeros(n, dtype=np.float64)
    valid = np.zeros(n, dtype=bool)
    if n > 1:
        for arr in arrays:
            both = np.isfinite(arr[1:]) & np.isfinite(arr[:-1])
            if both.any():
                diff = arr[1:] - arr[:-1]
                delta[1:] += np.where(both, diff, 0.0)
                valid[1:] |= both
    out = np.full(n, np.nan, dtype=np.float64)
    ok = valid & mask
    out[ok] = delta[ok]
    return out


def _chain_segment(
    raw_sum: np.ndarray,
    delta: np.ndarray,
    coverage: np.ndarray,
    start: int,
    end: int,
    out: np.ndarray,
) -> None:
    """Сшивка сегмента от самого полного правого бара (двунаправленная).

    Якорь — правый индекс с максимальным покрытием сегмента: на полном
    трейлинговом покрытии ``out == raw_sum`` бит-в-бит; при временной потере
    биржи на последнем (live) баре якорь остаётся на предыдущем баре.
    """
    seg_cov = coverage[start : end + 1]
    max_cov = int(seg_cov.max()) if seg_cov.size else 0
    matches = np.flatnonzero(seg_cov == max_cov)
    anchor = start + int(matches[-1]) if matches.size else end
    out[anchor] = raw_sum[anchor]
    for i in range(anchor - 1, start - 1, -1):
        if np.isfinite(delta[i + 1]) and np.isfinite(out[i + 1]):
            out[i] = out[i + 1] - delta[i + 1]
        else:
            out[i] = raw_sum[i]
    for i in range(anchor + 1, end + 1):
        if np.isfinite(delta[i]) and np.isfinite(out[i - 1]):
            out[i] = out[i - 1] + delta[i]
        else:
            out[i] = raw_sum[i]


def _chain_aggregate(
    raw_sum: np.ndarray,
    delta: np.ndarray,
    coverage: np.ndarray,
    mask: np.ndarray,
) -> np.ndarray:
    """Непрерывный агрегат OI: ``raw_sum`` на якоре, сшивка по ΔOI в сегментах."""
    n = int(raw_sum.size)
    out = np.full(n, np.nan, dtype=np.float64)
    valid = np.isfinite(raw_sum) & mask
    i = 0
    while i < n:
        if not valid[i]:
            i += 1
            continue
        start = i
        while i < n and valid[i]:
            i += 1
        _chain_segment(raw_sum, delta, coverage, start, i - 1, out)
    return out


def _partial_before_ms(
    coverage: np.ndarray,
    total: np.ndarray,
    times_ms: np.ndarray,
    expected: int,
) -> int | None:
    """Первый бар трейлингового полного покрытия (None — если история полная)."""
    n = int(coverage.size)
    if expected <= 1 or n == 0:
        return None
    full = (coverage == expected) & np.isfinite(total)
    k = n - 1
    while k >= 0 and full[k]:
        k -= 1
    first_full = k + 1
    if first_full >= n or first_full <= 0:
        return None
    if not np.any(coverage[:first_full] < expected):
        return None
    return int(times_ms[first_full])


@dataclass
class _OiAggregate:
    """Результат агрегации OI (coin + нативный USD)."""

    aligned_coin: dict[str, np.ndarray]
    aligned_usd: dict[str, np.ndarray]
    total: np.ndarray
    total_usd: np.ndarray
    delta: np.ndarray
    delta_usd: np.ndarray
    available_from: int | None
    coverage_count: np.ndarray
    partial_before_ms: int | None
    exchange_from_ms: dict[str, int]


def _prepare_oi(
    raw: DashboardRaw, master_index: pd.Index, live_open: int | None
) -> _OiAggregate:
    """Выравнивает OI (coin и USD) и строит честный непрерывный агрегат.

    * ``delta`` — точная pairwise-дельта без ступенек смены состава бирж;
    * ``total`` — raw-сумма на якоре (правый бар максимального покрытия) и
      сшивка в обе стороны по ``delta``;
    * USD-агрегат — только по нативным USD-биржам (Bybit history не имеет USD
      и не синтезируется из close);
    * левее первого значения Binance агрегат остаётся NaN.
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

    aligned_coin = _ordered_map(
        align_map(raw.oi_by_exchange, raw.live_oi_by_exchange)
    )
    aligned_usd = _ordered_map(
        align_map(raw.oi_usd_by_exchange, raw.live_oi_usd_by_exchange)
    )

    binance = aligned_coin.get("binance")
    oi_available_from: int | None = None
    if binance is not None:
        finite_idx = np.flatnonzero(np.isfinite(binance))
        if finite_idx.size:
            oi_available_from = int(master_ts[int(finite_idx[0])])
    bin_mask = (
        np.isfinite(binance) if binance is not None else np.zeros(n, dtype=bool)
    )

    coin_arrays = list(aligned_coin.values())
    coverage = _coverage_count(coin_arrays, n)
    sums = np.zeros(n, dtype=np.float64)
    for arr in coin_arrays:
        sums += np.where(np.isfinite(arr), arr, 0.0)
    raw_sum = np.where(bin_mask, sums, np.nan)
    delta = _pairwise_delta(coin_arrays, bin_mask)
    total = _chain_aggregate(raw_sum, delta, coverage, bin_mask)

    binance_usd = aligned_usd.get("binance")
    bin_usd_mask = (
        np.isfinite(binance_usd)
        if binance_usd is not None
        else np.zeros(n, dtype=bool)
    )
    usd_arrays = list(aligned_usd.values())
    usd_coverage = _coverage_count(usd_arrays, n)
    sums_usd = np.zeros(n, dtype=np.float64)
    for arr in usd_arrays:
        sums_usd += np.where(np.isfinite(arr), arr, 0.0)
    raw_sum_usd = np.where(bin_usd_mask, sums_usd, np.nan)
    delta_usd = _pairwise_delta(usd_arrays, bin_usd_mask)
    total_usd = _chain_aggregate(
        raw_sum_usd, delta_usd, usd_coverage, bin_usd_mask
    )

    active_coin = [ex for ex, arr in aligned_coin.items() if np.isfinite(arr).any()]
    exchange_from_ms: dict[str, int] = {}
    for ex in active_coin:
        finite_idx = np.flatnonzero(np.isfinite(aligned_coin[ex]))
        if finite_idx.size:
            exchange_from_ms[ex] = int(master_ts[int(finite_idx[0])])
    partial_before = _partial_before_ms(
        coverage, total, master_ts, len(active_coin)
    )
    return _OiAggregate(
        aligned_coin=aligned_coin,
        aligned_usd=aligned_usd,
        total=total,
        total_usd=total_usd,
        delta=delta,
        delta_usd=delta_usd,
        available_from=oi_available_from,
        coverage_count=coverage,
        partial_before_ms=partial_before,
        exchange_from_ms=exchange_from_ms,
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

    oi_agg = _prepare_oi(raw, master_index, live_open)
    oi_aligned = oi_agg.aligned_coin
    oi_usd_aligned = oi_agg.aligned_usd
    oi_total_series = pd.Series(oi_agg.total, index=master_index, dtype=float)
    oi_usd_total_series = pd.Series(
        oi_agg.total_usd, index=master_index, dtype=float
    )
    oi_available_from = oi_agg.available_from
    oi_delta_arr = oi_agg.delta
    oi_delta_usd_arr = oi_agg.delta_usd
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
    basis_available = bool(
        premium_basis_pct is not None
        and premium_basis_pct.size > 0
        and np.isfinite(premium_basis_pct).any()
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
        oi_delta_usd=oi_delta_usd_arr,
        oi_by_exchange=dict(oi_aligned),
        oi_usd_by_exchange=dict(oi_usd_aligned),
        oi_usd_active_exchanges=oi_usd_active,
        oi_coverage_count=oi_agg.coverage_count,
        oi_partial_before_ms=oi_agg.partial_before_ms,
        oi_exchange_from_ms=dict(oi_agg.exchange_from_ms),
        funding_times_ms=funding_times_ms,
        funding_rates_pct=funding_rates_pct,
        anchor_open_ms=anchor_open_ms,
        premium_basis_pct=premium_basis_pct,
        basis_available=basis_available,
    )

