"""Колоночное (NumPy) представление данных графика CVD & OI Flow (без Qt)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from app.services.cvd_oi_flow.models import DashboardBundle


def _opt(value) -> float:
    return np.nan if value is None else float(value)


def _float_array(values, n: int) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == n:
        return arr
    out = np.full(n, np.nan, dtype=np.float64)
    m = min(n, arr.size)
    if m:
        out[:m] = arr[:m]
    return out


def _bool_array(values, n: int) -> np.ndarray:
    arr = np.asarray(values, dtype=bool)
    if arr.size == n:
        return arr
    out = np.zeros(n, dtype=bool)
    m = min(n, arr.size)
    if m:
        out[:m] = arr[:m]
    return out


def _oi_delta_from_total(oi_total: np.ndarray) -> np.ndarray:
    n = oi_total.size
    delta = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        with np.errstate(invalid="ignore"):
            delta[1:] = oi_total[1:] - oi_total[:-1]
    return delta


@dataclass
class ChartData:
    n: int
    times_ms: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    quote_volume: np.ndarray
    fut_delta: np.ndarray
    spot_delta: np.ndarray
    fut_cvd: np.ndarray
    spot_cvd: np.ndarray
    fut_breaks: np.ndarray
    spot_breaks: np.ndarray
    oi_total: np.ndarray
    oi_delta: np.ndarray
    oi_by_exchange: dict[str, np.ndarray]
    funding_times: np.ndarray
    funding_rates: np.ndarray
    step_ms: int
    updated_at_ms: int
    live_index: int | None = None
    live_progress: float = 1.0

    def is_live(self, index: int) -> bool:
        return self.live_index is not None and index == self.live_index

    def oi_series(self, exchange: str | None) -> np.ndarray:
        if exchange is None:
            return self.oi_total
        arr = self.oi_by_exchange.get(exchange)
        if arr is None:
            return np.full(self.n, np.nan, dtype=np.float64)
        return arr

    def funding_rate_asof(self, ts_ms: int) -> float | None:
        if self.funding_times.size == 0:
            return None
        idx = (
            int(np.searchsorted(self.funding_times, int(ts_ms), side="right"))
            - 1
        )
        if idx < 0 or idx >= self.funding_rates.size:
            return None
        return float(self.funding_rates[idx])

    @classmethod
    def from_bundle(cls, bundle: DashboardBundle) -> ChartData:
        times = np.asarray(bundle.times_ms, dtype=np.int64)
        if times.size > 0:
            return cls._from_arrays(bundle, times)
        bars = list(bundle.bars)
        return cls._from_bars(bundle, bars)

    @classmethod
    def _funding_arrays(
        cls, bundle: DashboardBundle
    ) -> tuple[np.ndarray, np.ndarray]:
        times = np.asarray(bundle.funding_times_ms, dtype=np.int64)
        rates = np.asarray(bundle.funding_rates_pct, dtype=np.float64)
        if times.size == 0 and bundle.funding_events:
            times = np.array(
                [int(e.funding_time_ms) for e in bundle.funding_events],
                dtype=np.int64,
            )
            rates = np.array(
                [float(e.rate_pct) for e in bundle.funding_events],
                dtype=np.float64,
            )
        if times.size and rates.size != times.size:
            rates = _float_array(rates, int(times.size))
        return times, rates

    @classmethod
    def _live_state(
        cls, bundle: DashboardBundle, times: np.ndarray
    ) -> tuple[int | None, float]:
        n = int(times.size)
        live_open = bundle.live_open_time_ms
        if live_open is None or n <= 0 or int(times[-1]) != int(live_open):
            return None, 1.0
        step = max(1, int(bundle.step_ms))
        progressed = (int(bundle.updated_at_ms) - int(live_open)) / step
        return n - 1, max(0.0, min(1.0, float(progressed)))

    @classmethod
    def _from_arrays(
        cls, bundle: DashboardBundle, times: np.ndarray
    ) -> ChartData:
        n = int(times.size)
        oi_total = _float_array(bundle.oi_total, n)
        oi_delta = np.asarray(bundle.oi_delta, dtype=np.float64)
        if oi_delta.size != n:
            oi_delta = _oi_delta_from_total(oi_total)
        oi_by_exchange = {
            ex: _float_array(arr, n)
            for ex, arr in (bundle.oi_by_exchange or {}).items()
        }
        funding_times, funding_rates = cls._funding_arrays(bundle)
        live_index, live_progress = cls._live_state(bundle, times)
        return cls(
            n=n,
            times_ms=times,
            open=_float_array(bundle.open_arr, n),
            high=_float_array(bundle.high_arr, n),
            low=_float_array(bundle.low_arr, n),
            close=_float_array(bundle.close_arr, n),
            volume=_float_array(bundle.volume_arr, n),
            quote_volume=_float_array(bundle.quote_volume_arr, n),
            fut_delta=_float_array(bundle.fut_delta_usd, n),
            spot_delta=_float_array(bundle.spot_delta_usd, n),
            fut_cvd=_float_array(bundle.fut_cvd_usd, n),
            spot_cvd=_float_array(bundle.spot_cvd_usd, n),
            fut_breaks=_bool_array(bundle.fut_cvd_breaks, n),
            spot_breaks=_bool_array(bundle.spot_cvd_breaks, n),
            oi_total=oi_total,
            oi_delta=oi_delta,
            oi_by_exchange=oi_by_exchange,
            funding_times=funding_times,
            funding_rates=funding_rates,
            step_ms=int(bundle.step_ms),
            updated_at_ms=int(bundle.updated_at_ms),
            live_index=live_index,
            live_progress=live_progress,
        )

    @classmethod
    def _from_bars(cls, bundle: DashboardBundle, bars: list) -> ChartData:
        n = len(bars)
        funding_times, funding_rates = cls._funding_arrays(bundle)
        step_ms = int(bundle.step_ms)
        if n == 0:
            empty_i = np.empty(0, dtype=np.int64)
            empty_f = np.empty(0, dtype=np.float64)
            return cls(
                n=0,
                times_ms=empty_i,
                open=empty_f,
                high=empty_f.copy(),
                low=empty_f.copy(),
                close=empty_f.copy(),
                volume=empty_f.copy(),
                quote_volume=empty_f.copy(),
                fut_delta=empty_f.copy(),
                spot_delta=empty_f.copy(),
                fut_cvd=empty_f.copy(),
                spot_cvd=empty_f.copy(),
                fut_breaks=np.empty(0, dtype=bool),
                spot_breaks=np.empty(0, dtype=bool),
                oi_total=empty_f.copy(),
                oi_delta=empty_f.copy(),
                oi_by_exchange={},
                funding_times=funding_times,
                funding_rates=funding_rates,
                step_ms=step_ms,
                updated_at_ms=int(bundle.updated_at_ms),
            )
        times = np.array([int(b.open_time_ms) for b in bars], dtype=np.int64)
        oi_total = np.array([_opt(b.oi_total) for b in bars], dtype=np.float64)
        ex_keys: list[str] = []
        for bar in bars:
            for ex in bar.oi_by_exchange:
                if ex not in ex_keys:
                    ex_keys.append(ex)
        oi_by_exchange = {
            ex: np.array(
                [_opt(b.oi_by_exchange.get(ex)) for b in bars],
                dtype=np.float64,
            )
            for ex in ex_keys
        }
        last = bars[-1]
        live_index = n - 1 if last.is_live else None
        live_progress = float(last.live_progress) if last.is_live else 1.0
        return cls(
            n=n,
            times_ms=times,
            open=np.array([float(b.open) for b in bars], dtype=np.float64),
            high=np.array([float(b.high) for b in bars], dtype=np.float64),
            low=np.array([float(b.low) for b in bars], dtype=np.float64),
            close=np.array([float(b.close) for b in bars], dtype=np.float64),
            volume=np.array([float(b.volume) for b in bars], dtype=np.float64),
            quote_volume=np.array(
                [float(b.quote_volume) for b in bars], dtype=np.float64
            ),
            fut_delta=np.array(
                [float(b.fut_delta_usd) for b in bars], dtype=np.float64
            ),
            spot_delta=np.array(
                [_opt(b.spot_delta_usd) for b in bars], dtype=np.float64
            ),
            fut_cvd=np.array(
                [_opt(b.fut_cvd_usd) for b in bars], dtype=np.float64
            ),
            spot_cvd=np.array(
                [_opt(b.spot_cvd_usd) for b in bars], dtype=np.float64
            ),
            fut_breaks=np.array(
                [bool(b.fut_cvd_break_before) for b in bars], dtype=bool
            ),
            spot_breaks=np.array(
                [bool(b.spot_cvd_break_before) for b in bars], dtype=bool
            ),
            oi_total=oi_total,
            oi_delta=_oi_delta_from_total(oi_total),
            oi_by_exchange=oi_by_exchange,
            funding_times=funding_times,
            funding_rates=funding_rates,
            step_ms=step_ms,
            updated_at_ms=int(bundle.updated_at_ms),
            live_index=live_index,
            live_progress=live_progress,
        )
