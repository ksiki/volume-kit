"""Колоночное (NumPy) представление данных графика CVD & OI Flow (без Qt)."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from app.services.cvd_oi_flow.analytics import classify_regime, detect_absorption
from app.services.cvd_oi_flow.models import DashboardBundle


def _opt(value) -> float:
    return np.nan if value is None else float(value)


def _pairwise_delta_map(
    series_map: dict[str, np.ndarray], n: int, mask: np.ndarray
) -> np.ndarray:
    """Пошаговая ΔOI по биржам, конечным на обоих барах (зеркало engine)."""
    delta = np.zeros(n, dtype=np.float64)
    valid = np.zeros(n, dtype=bool)
    if n > 1:
        for arr in series_map.values():
            a = np.asarray(arr, dtype=np.float64)
            if a.size != n:
                continue
            both = np.isfinite(a[1:]) & np.isfinite(a[:-1])
            if both.any():
                diff = a[1:] - a[:-1]
                delta[1:] += np.where(both, diff, 0.0)
                valid[1:] |= both
    out = np.full(n, np.nan, dtype=np.float64)
    ok = valid & mask
    out[ok] = delta[ok]
    return out


def _coverage_from_exchanges(
    series_map: dict[str, np.ndarray], n: int
) -> np.ndarray:
    count = np.zeros(n, dtype=np.uint8)
    for arr in series_map.values():
        a = np.asarray(arr, dtype=np.float64)
        if a.size == n:
            count += np.isfinite(a).astype(np.uint8)
    return count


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
    oi_total_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    oi_delta_usd: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    oi_usd_by_exchange: dict[str, np.ndarray] = field(default_factory=dict)
    oi_coverage_count: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.uint8)
    )
    oi_partial_before_ms: int | None = None
    oi_exchange_from_ms: dict[str, int] = field(default_factory=dict)
    premium_basis: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.float64)
    )
    basis_available: bool = False
    # Ленивый кэш аналитики Stage 5B (считается при первом обращении).
    _regime_cache: np.ndarray | None = field(
        default=None, repr=False, compare=False
    )
    _absorption_cache: tuple | None = field(
        default=None, repr=False, compare=False
    )

    def regime_codes(self) -> np.ndarray:
        """Причинные коды режима потока рынка (ленивый кэш на ChartData)."""
        if self._regime_cache is None:
            self._regime_cache = classify_regime(self.close, self.oi_delta)
        return self._regime_cache

    def absorption(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Маркеры абсорбции ``(flags, side, strength)`` (ленивый кэш)."""
        if self._absorption_cache is None:
            self._absorption_cache = detect_absorption(
                self.open, self.high, self.low, self.close, self.fut_delta
            )
        return self._absorption_cache

    def is_live(self, index: int) -> bool:
        return self.live_index is not None and index == self.live_index

    def oi_series(
        self, exchange: str | None, unit: str = "coin"
    ) -> np.ndarray:
        usd = str(unit).lower() == "usd"
        if exchange is None:
            if usd:
                return self._usd_array(self.oi_total_usd)
            return self.oi_total
        source = self.oi_usd_by_exchange if usd else self.oi_by_exchange
        arr = source.get(exchange)
        if arr is None:
            return np.full(self.n, np.nan, dtype=np.float64)
        return arr

    def oi_total_for(self, unit: str = "coin") -> np.ndarray:
        if str(unit).lower() == "usd":
            return self._usd_array(self.oi_total_usd)
        return self.oi_total

    def oi_delta_for(self, unit: str = "coin") -> np.ndarray:
        if str(unit).lower() == "usd":
            return self._usd_array(self.oi_delta_usd)
        return self.oi_delta

    def _usd_array(self, arr: np.ndarray) -> np.ndarray:
        a = np.asarray(arr, dtype=np.float64)
        if a.size == self.n:
            return a
        out = np.full(self.n, np.nan, dtype=np.float64)
        m = min(self.n, a.size)
        if m:
            out[:m] = a[:m]
        return out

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
        oi_by_exchange = {
            ex: _float_array(arr, n)
            for ex, arr in (bundle.oi_by_exchange or {}).items()
        }
        raw_delta = np.asarray(bundle.oi_delta, dtype=np.float64)
        if raw_delta.size == n:
            oi_delta = raw_delta
        elif oi_by_exchange:
            oi_delta = _pairwise_delta_map(
                oi_by_exchange, n, np.isfinite(oi_total)
            )
        else:
            oi_delta = _oi_delta_from_total(oi_total)

        oi_total_usd = _float_array(bundle.oi_usd_total, n)
        oi_usd_by_exchange = {
            ex: _float_array(arr, n)
            for ex, arr in (bundle.oi_usd_by_exchange or {}).items()
        }
        raw_delta_usd = np.asarray(bundle.oi_delta_usd, dtype=np.float64)
        if raw_delta_usd.size == n:
            oi_delta_usd = raw_delta_usd
        elif oi_usd_by_exchange:
            oi_delta_usd = _pairwise_delta_map(
                oi_usd_by_exchange, n, np.isfinite(oi_total_usd)
            )
        else:
            oi_delta_usd = _oi_delta_from_total(oi_total_usd)
        coverage = np.asarray(bundle.oi_coverage_count, dtype=np.uint8)
        if coverage.size != n:
            coverage = (
                _coverage_from_exchanges(oi_by_exchange, n)
                if oi_by_exchange
                else np.zeros(n, dtype=np.uint8)
            )
        funding_times, funding_rates = cls._funding_arrays(bundle)
        live_index, live_progress = cls._live_state(bundle, times)
        raw_basis = bundle.premium_basis_pct
        if raw_basis is None:
            premium_basis = np.full(n, np.nan, dtype=np.float64)
        else:
            premium_basis = _float_array(raw_basis, n)
        basis_available = bool(
            bundle.basis_available and np.isfinite(premium_basis).any()
        )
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
            oi_total_usd=oi_total_usd,
            oi_delta_usd=oi_delta_usd,
            oi_usd_by_exchange=oi_usd_by_exchange,
            oi_coverage_count=coverage,
            oi_partial_before_ms=bundle.oi_partial_before_ms,
            oi_exchange_from_ms=dict(bundle.oi_exchange_from_ms or {}),
            premium_basis=premium_basis,
            basis_available=basis_available,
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
        if oi_by_exchange:
            legacy_delta = _pairwise_delta_map(
                oi_by_exchange, n, np.isfinite(oi_total)
            )
        else:
            legacy_delta = _oi_delta_from_total(oi_total)
        nan_usd = np.full(n, np.nan, dtype=np.float64)
        coverage = (
            _coverage_from_exchanges(oi_by_exchange, n)
            if oi_by_exchange
            else np.zeros(n, dtype=np.uint8)
        )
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
            oi_delta=legacy_delta,
            oi_by_exchange=oi_by_exchange,
            funding_times=funding_times,
            funding_rates=funding_rates,
            step_ms=step_ms,
            updated_at_ms=int(bundle.updated_at_ms),
            live_index=live_index,
            oi_total_usd=nan_usd.copy(),
            oi_delta_usd=nan_usd,
            oi_usd_by_exchange={},
            oi_coverage_count=coverage,
            live_progress=live_progress,
        )
