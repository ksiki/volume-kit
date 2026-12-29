"""Тесты data-слоя CVD & OI Flow (Stage 1): кэш, синк, движок, багфиксы."""

from __future__ import annotations

import math
import sqlite3
import time
import warnings
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.services.cvd_oi_flow import fetcher as fetcher_module
from app.services.cvd_oi_flow.engine import build_dashboard_bundle
from app.services.cvd_oi_flow.fetcher import DashboardFetcher
from app.services.cvd_oi_flow.models import (
    DashboardBundle,
    DashboardFetchCancelled,
    DashboardParams,
    DashboardRaw,
)
from app.services.cvd_oi_flow.store import (
    SCHEMA_VERSION,
    CvdOiStore,
)
from app.services.market_data.api_client import MarketDataClient
from app.services.market_data.api_models import (
    ExchangeInfoLite,
    LiveOIValue,
    OIHistoryResult,
    PremiumIndex,
    SpotKlinesResult,
)
from app.services.market_data.api_service import MarketDataService
from app.services.market_data.api_utils import normalize_snapshots

DAY_MS = 24 * 3600 * 1000
STEP = 3_600_000
NOW = (1_700_000_000_000 // STEP) * STEP + STEP // 2
LIVE_OPEN = (NOW // STEP) * STEP

OFFSET_DAY = 86_400_000


class FakeService:
    """Фейковый MarketDataService: отдаёт заданные ряды и пишет журнал вызовов."""

    def __init__(
        self,
        *,
        fut: pd.DataFrame | None = None,
        spot: pd.DataFrame | None = None,
        oi: dict[str, pd.Series] | None = None,
        oi_usd: dict[str, pd.Series] | None = None,
        funding: pd.Series | None = None,
        live_oi: dict[str, LiveOIValue | None] | None = None,
        premium: PremiumIndex | None = None,
        spot_symbol: str | None = "BTCUSDT",
    ) -> None:
        self.fut = fut if fut is not None else pd.DataFrame()
        self.spot = spot if spot is not None else pd.DataFrame()
        self.oi = oi or {}
        self.oi_usd = oi_usd or {}
        self.funding = funding if funding is not None else pd.Series(dtype=float)
        self.live_oi = live_oi or {}
        self.premium = premium or PremiumIndex(
            mark_price=100.0,
            index_price=99.9,
            last_funding_rate_pct=0.01,
            next_funding_time_ms=NOW + STEP,
        )
        self.spot_symbol = spot_symbol
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, Exception] = {}
        self.oi_floor_ms: dict[str, int] = {}
        self.on_call = None  # Callable[[str, dict], None] | None

    def _record(self, name: str, **kw: object) -> None:
        self.calls.append((name, kw))
        if self.on_call is not None:
            self.on_call(name, kw)
        exc = self.fail.get(name)
        if exc is not None:
            raise exc

    def calls_of(self, name: str) -> list[dict]:
        return [kw for call_name, kw in self.calls if call_name == name]

    def resolve_spot_symbol(self, symbol: str, *, cancel_check=None) -> str | None:
        self._record("resolve_spot_symbol", symbol=symbol)
        return self.spot_symbol

    def get_klines_window(
        self,
        market: str,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        *,
        limit_per_page: int = 1000,
        max_pages: int = 12,
        cancel_check=None,
    ) -> pd.DataFrame:
        self._record(
            "get_klines_window",
            market=market,
            symbol=symbol,
            interval=interval,
            start_ms=int(start_ms),
            end_ms=int(end_ms),
            limit_per_page=int(limit_per_page),
            max_pages=int(max_pages),
        )
        source = self.fut if market == "futures" else self.spot
        if source is None or source.empty:
            return pd.DataFrame()
        result = source.loc[
            (source.index >= int(start_ms)) & (source.index <= int(end_ms))
        ]
        page_cap = limit_per_page * max_pages
        return result.tail(page_cap)

    def get_klines_latest(
        self,
        market: str,
        symbol: str,
        interval: str,
        limit: int,
        *,
        cancel_check=None,
    ) -> pd.DataFrame:
        self._record(
            "get_klines_latest",
            market=market,
            symbol=symbol,
            interval=interval,
            limit=int(limit),
        )
        source = self.fut if market == "futures" else self.spot
        if source is None or source.empty:
            return pd.DataFrame()
        return source.tail(int(limit))

    def get_funding_history(
        self, symbol: str, start_ms: int, end_ms: int, *, cancel_check=None
    ) -> pd.Series:
        self._record(
            "get_funding_history",
            symbol=symbol,
            start_ms=int(start_ms),
            end_ms=int(end_ms),
        )
        source = self.funding
        if source is None or source.empty:
            return pd.Series(dtype=float)
        return source.loc[(source.index >= int(start_ms)) & (source.index <= int(end_ms))]

    def get_premium_index(self, symbol: str, *, cancel_check=None) -> PremiumIndex:
        self._record("get_premium_index", symbol=symbol)
        return self.premium

    def get_oi_history(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        need_points: int,
        desired_start: int,
        now_ms_value: int,
        *,
        okx_inst_id: str | None = None,
        end_ms: int | None = None,
        max_pages: int | None = None,
        cancel_check=None,
    ) -> OIHistoryResult:
        self._record(
            "get_oi_history",
            exchange=exchange,
            symbol=symbol,
            interval=interval,
            need_points=int(need_points),
            desired_start=int(desired_start),
            now_ms_value=int(now_ms_value),
            okx_inst_id=okx_inst_id,
            end_ms=end_ms,
            max_pages=max_pages,
        )
        if cancel_check is not None and cancel_check():
            raise DashboardFetchCancelled("cancelled in get_oi_history")
        source = self.oi.get(exchange)
        if source is None or source.empty:
            return OIHistoryResult(
                series=pd.Series(dtype=float), available=False
            )
        floor = self.oi_floor_ms.get(exchange)
        if floor is not None:
            source = source.loc[source.index >= int(floor)]
        limit = 500 if exchange == "binance" else (200 if exchange == "bybit" else 100)
        if end_ms is not None:
            window = source.loc[source.index <= int(end_ms)]
            max_pts = (
                int(max_pages) * limit
                if max_pages is not None
                else int(need_points) + 5
            )
            window = window.tail(min(int(need_points) + 5, max_pts))
        else:
            window = source.loc[source.index >= int(desired_start)]
            if max_pages is not None:
                window = window.tail(
                    min(int(need_points) + 5, int(max_pages) * limit)
                )
            else:
                window = window.tail(int(need_points) + 5)
        usd_source = self.oi_usd.get(exchange)
        usd = None
        if (
            usd_source is not None
            and not usd_source.empty
            and not window.empty
        ):
            usd = usd_source.reindex(window.index)
            if usd.notna().sum() == 0:
                usd = None
        return OIHistoryResult(
            series=window,
            available=not window.empty,
            usd_series=usd,
            exhausted=bool(
                not window.empty
                and int(window.index[0]) == int(source.index[0])
            ),
        )

    def get_oi_latest_full(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        limit: int = 5,
        *,
        okx_inst_id: str | None = None,
        cancel_check=None,
    ) -> OIHistoryResult:
        self._record(
            "get_oi_latest_full",
            exchange=exchange,
            symbol=symbol,
            interval=interval,
            limit=int(limit),
        )
        source = self.oi.get(exchange)
        if source is None or source.empty:
            return OIHistoryResult(series=pd.Series(dtype=float), available=False)
        window = source.tail(int(limit))
        usd_source = self.oi_usd.get(exchange)
        usd = None
        if usd_source is not None and not usd_source.empty:
            usd = usd_source.reindex(window.index)
            if usd.notna().sum() == 0:
                usd = None
        return OIHistoryResult(
            series=window, available=True, usd_series=usd
        )

    def get_live_oi(
        self,
        exchange: str,
        symbol: str,
        *,
        okx_inst_id: str | None = None,
        cancel_check=None,
    ) -> LiveOIValue | None:
        self._record(
            "get_live_oi", exchange=exchange, symbol=symbol, okx_inst_id=okx_inst_id
        )
        return self.live_oi.get(exchange)


def build_kline_frame(
    opens: np.ndarray | list[int],
    *,
    start_price: float = 100.0,
    zero_rows: tuple[int, ...] = (),
) -> pd.DataFrame:
    opens_arr = np.asarray(opens, dtype=np.int64)
    n = len(opens_arr)
    k = np.arange(n, dtype=np.float64)
    close = start_price + k * 0.5
    open_ = close - 0.2
    high = close + 1.0
    low = open_ - 1.0
    volume = np.full(n, 10.0)
    quote_volume = close * volume
    taker_buy = volume * 0.6
    taker_buy_quote = close * taker_buy
    for idx in zero_rows:
        if 0 <= idx < n:
            volume[idx] = 0.0
            quote_volume[idx] = 0.0
            taker_buy[idx] = 0.0
            taker_buy_quote[idx] = 0.0
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "quote_volume": quote_volume,
            "taker_buy": taker_buy,
            "taker_buy_quote": taker_buy_quote,
        },
        index=pd.Index(opens_arr, name="open_time_ms"),
    )


def market_opens(
    n_closed: int, *, include_live: bool = True, step_ms: int = STEP
) -> np.ndarray:
    last_closed = LIVE_OPEN - step_ms
    closed = last_closed - (
        n_closed - 1 - np.arange(n_closed, dtype=np.int64)
    ) * step_ms
    if include_live:
        return np.concatenate([closed, np.array([LIVE_OPEN], dtype=np.int64)])
    return closed


def make_market_frame(
    n_closed: int = 10,
    *,
    include_live: bool = True,
    zero_rows: tuple[int, ...] = (),
    start_price: float = 100.0,
    step_ms: int = STEP,
) -> pd.DataFrame:
    return build_kline_frame(
        market_opens(n_closed, include_live=include_live, step_ms=step_ms),
        start_price=start_price,
        zero_rows=zero_rows,
    )


def oi_series(
    values: list[float] | np.ndarray,
    *,
    start_open_ms: int,
    step_ms: int = STEP,
    scale: float = 1.0,
) -> pd.Series:
    arr = np.asarray(values, dtype=np.float64) * scale
    index = start_open_ms + np.arange(len(arr), dtype=np.int64) * step_ms
    return pd.Series(arr, index=pd.Index(index, dtype="int64"))


def read_kline_flags(db_path: Path, market: str = "futures") -> dict[int, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT open_time_ms, is_closed FROM klines WHERE symbol='BTCUSDT' "
            "AND market=? ORDER BY open_time_ms",
            (market,),
        ).fetchall()
        return {int(row[0]): int(row[1]) for row in rows}
    finally:
        conn.close()


def _ref_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _ref_delta(frame: pd.DataFrame) -> pd.Series:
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


def _ref_cvd(delta: pd.Series, mode: str) -> tuple[pd.Series, pd.Series]:
    values = pd.to_numeric(delta, errors="coerce").astype(float)
    if str(mode).lower() == "utc":
        ts = values.index.to_numpy(dtype=np.int64)
        days = (ts // DAY_MS).astype(np.int64)
        cum = values.groupby(days).cumsum()
        day_series = pd.Series(days, index=values.index)
        return cum.astype(float), (~day_series.duplicated()).astype(bool)
    return values.cumsum().astype(float), pd.Series(False, index=values.index, dtype=bool)


def _ref_aggregate(
    rows_vals: list[dict[str, float | None]],
    master_ts: np.ndarray,
    exchange_order: tuple[str, ...] = ("binance", "bybit", "okx"),
) -> dict[str, object]:
    """Эталонная цикловая OI-агрегация Stage 5A (pairwise delta + chain)."""
    n = len(rows_vals)
    keys = [
        ex
        for ex in exchange_order
        if any(v.get(ex) is not None for v in rows_vals)
    ]
    for vals in rows_vals:
        for ex in vals:
            if ex not in keys:
                keys.append(ex)
    series = {
        ex: np.array(
            [np.nan if v.get(ex) is None else float(v[ex]) for v in rows_vals],
            dtype=float,
        )
        for ex in keys
    }
    binance = series.get("binance")
    mask = (
        np.isfinite(binance) if binance is not None else np.zeros(n, dtype=bool)
    )
    coverage = np.zeros(n, dtype=np.uint8)
    for arr in series.values():
        coverage += np.isfinite(arr).astype(np.uint8)
    raw_sum = np.full(n, np.nan, dtype=float)
    for i in range(n):
        if mask[i]:
            raw_sum[i] = sum(
                float(series[ex][i])
                for ex in keys
                if np.isfinite(series[ex][i])
            )
    delta = np.full(n, np.nan, dtype=float)
    for i in range(1, n):
        if not mask[i]:
            continue
        acc = 0.0
        ok = False
        for ex in keys:
            arr = series[ex]
            if np.isfinite(arr[i]) and np.isfinite(arr[i - 1]):
                acc += float(arr[i] - arr[i - 1])
                ok = True
        if ok:
            delta[i] = acc
    total = np.full(n, np.nan, dtype=float)
    valid = np.isfinite(raw_sum) & mask
    i = 0
    while i < n:
        if not valid[i]:
            i += 1
            continue
        start = i
        while i < n and valid[i]:
            i += 1
        end = i - 1
        max_cov = max(int(coverage[j]) for j in range(start, end + 1))
        anchor = max(
            j for j in range(start, end + 1) if int(coverage[j]) == max_cov
        )
        total[anchor] = raw_sum[anchor]
        for j in range(anchor - 1, start - 1, -1):
            if np.isfinite(delta[j + 1]) and np.isfinite(total[j + 1]):
                total[j] = total[j + 1] - delta[j + 1]
            else:
                total[j] = raw_sum[j]
        for j in range(anchor + 1, end + 1):
            if np.isfinite(delta[j]) and np.isfinite(total[j - 1]):
                total[j] = total[j - 1] + delta[j]
            else:
                total[j] = raw_sum[j]
    active = [ex for ex in keys if np.isfinite(series[ex]).any()]
    exchange_from_ms: dict[str, int] = {}
    for ex in active:
        for j in range(n):
            if np.isfinite(series[ex][j]):
                exchange_from_ms[ex] = int(master_ts[j])
                break
    expected = len(active)
    partial_before: int | None = None
    if expected > 1 and n > 0:
        full = [
            int(coverage[j]) == expected and np.isfinite(total[j])
            for j in range(n)
        ]
        k = n - 1
        while k >= 0 and full[k]:
            k -= 1
        first_full = k + 1
        if 0 < first_full < n and any(
            int(coverage[j]) < expected for j in range(first_full)
        ):
            partial_before = int(master_ts[first_full])
    return {
        "total": total,
        "delta": delta,
        "coverage": coverage,
        "partial_before": partial_before,
        "exchange_from": exchange_from_ms,
    }


def reference_engine(
    raw: DashboardRaw,
    params: DashboardParams,
    now_ms_value: int | None = None,
) -> dict[str, object]:
    """Эталонная цикловая реализация движка (включая OI-агрегацию Stage 5A)."""
    now = int(raw.fetched_at_ms if now_ms_value is None else now_ms_value)
    step = int(raw.step_ms)
    fut = raw.fut_klines[~raw.fut_klines.index.duplicated(keep="last")].sort_index()
    history_bars = max(1, int(params.history_bars))
    closed = fut.loc[fut.index + step <= now].tail(history_bars)
    live_open = (now // step) * step
    live = fut.loc[[live_open]] if live_open in fut.index else None
    if live is not None and int(live.index[0]) in {int(i) for i in closed.index}:
        live = None
    master = closed if live is None else pd.concat([closed, live]).sort_index()
    master = master[~master.index.duplicated(keep="last")]
    master_index = pd.Index(master.index.to_numpy(dtype=np.int64))
    master_aligned = fut.reindex(master_index)

    fut_delta_full = _ref_delta(fut)
    fut_cvd_full, fut_break_full = _ref_cvd(fut_delta_full, params.cvd_mode)
    fut_cvd = fut_cvd_full.reindex(master_index)
    fut_break = fut_break_full.reindex(master_index, fill_value=False).astype(bool)

    spot = raw.spot_klines
    spot_ok = bool(raw.spot_available and spot is not None and not spot.empty)
    if spot_ok:
        spot = spot[~spot.index.duplicated(keep="last")].sort_index()
        spot_delta_full = _ref_delta(spot)
        spot_cvd_full, spot_break_full = _ref_cvd(spot_delta_full, params.cvd_mode)
        spot_delta = spot_delta_full.reindex(master_index)
        spot_cvd = spot_cvd_full.reindex(master_index)
        spot_break = spot_break_full.reindex(master_index, fill_value=False).astype(bool)
    else:
        spot_delta = pd.Series(np.nan, index=master_index, dtype=float)
        spot_cvd = pd.Series(np.nan, index=master_index, dtype=float)
        spot_break = pd.Series(False, index=master_index, dtype=bool)

    oi_coin_norm = {
        ex: normalize_snapshots(s, step) for ex, s in raw.oi_by_exchange.items()
    }
    oi_usd_norm = {
        ex: normalize_snapshots(s, step) for ex, s in raw.oi_usd_by_exchange.items()
    }
    rows = []
    coin_vals_list: list[dict[str, float | None]] = []
    usd_vals_list: list[dict[str, float | None]] = []
    for ts in master_index:
        idx = int(ts)
        row = master_aligned.loc[ts]
        open_v = _ref_float(row.get("open"))
        open_price = 0.0 if open_v is None else open_v
        high_v = _ref_float(row.get("high"))
        high = open_price if high_v is None else high_v
        low_v = _ref_float(row.get("low"))
        low = open_price if low_v is None else low_v
        close_v = _ref_float(row.get("close"))
        close = open_price if close_v is None else close_v
        vol_v = _ref_float(row.get("volume"))
        volume = 0.0 if vol_v is None else vol_v
        qv = _ref_float(row.get("quote_volume"))
        if qv is None:
            qv = close * volume
        tb = _ref_float(row.get("taker_buy"))
        if tb is None:
            tb = 0.0
        tbq = _ref_float(row.get("taker_buy_quote"))
        if tbq is None:
            tbq = close * tb
        coin_vals: dict[str, float | None] = {}
        for ex, series in oi_coin_norm.items():
            value = _ref_float(series.get(idx))
            if live_open is not None and idx == int(live_open):
                live_value = raw.live_oi_by_exchange.get(ex)
                if live_value is not None:
                    value = _ref_float(live_value)
            coin_vals[ex] = value
        usd_vals: dict[str, float | None] = {}
        for ex, series in oi_usd_norm.items():
            value = _ref_float(series.get(idx))
            if live_open is not None and idx == int(live_open):
                live_value = raw.live_oi_usd_by_exchange.get(ex)
                if live_value is not None:
                    value = _ref_float(live_value)
            usd_vals[ex] = value
        coin_vals_list.append(coin_vals)
        usd_vals_list.append(usd_vals)
        is_live = live_open is not None and idx == int(live_open)
        rows.append(
            {
                "ts": idx,
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "quote_volume": qv,
                "taker_buy": tb,
                "taker_buy_quote": tbq,
                "fut_delta_usd": 2.0 * tbq - qv,
                "spot_delta_usd": _ref_float(spot_delta.get(ts)),
                "fut_cvd_usd": _ref_float(fut_cvd.get(ts)),
                "spot_cvd_usd": _ref_float(spot_cvd.get(ts)),
                "fut_cvd_break_before": bool(fut_break.get(ts, False)),
                "spot_cvd_break_before": bool(spot_break.get(ts, False)),
                "oi_by_exchange": coin_vals,
                "is_live": is_live,
            }
        )
    master_ts = master_index.to_numpy(dtype=np.int64)
    oi_ref = _ref_aggregate(coin_vals_list, master_ts)
    usd_ref = _ref_aggregate(usd_vals_list, master_ts)
    for i, row in enumerate(rows):
        row["oi_total"] = oi_ref["total"][i]
        row["oi_delta"] = oi_ref["delta"][i]
        row["oi_usd_total"] = usd_ref["total"][i]
        row["oi_delta_usd"] = usd_ref["delta"][i]
    return {
        "bars": rows,
        "anchor_open_ms": int(fut.index[0]),
        "oi_coverage_count": oi_ref["coverage"],
        "oi_partial_before_ms": oi_ref["partial_before"],
        "oi_exchange_from_ms": oi_ref["exchange_from"],
    }


# -------------------- 1-5: рыночный слой --------------------


def test_klines_window_paginates_and_filters(monkeypatch):
    client = MarketDataClient()
    step = STEP
    base = 1_700_000_000_000 // step * step
    calls: list[tuple[str, dict]] = []

    def fake_get_json(url, params, cancel_check=None):
        calls.append((url, dict(params)))
        start = int(params["startTime"])
        limit = int(params["limit"])
        rows = []
        for i in range(limit):
            ts = start + i * step
            if ts >= base + 5 * step:
                break
            rows.append(
                [ts, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 10.0,
                 ts + step - 1, 1000.0, 5, 6.0, 600.0, "0"]
            )
        return rows

    monkeypatch.setattr(client, "_get_json", fake_get_json)
    frame = client.get_klines_window(
        "futures", "BTCUSDT", "1h", base, base + 4 * step,
        limit_per_page=2, max_pages=5,
    )
    assert list(frame.index) == [base + i * step for i in range(5)]
    assert len(calls) == 3
    assert all("fapi/v1/klines" in url for url, _p in calls)
    assert calls[0][1]["limit"] == 2
    assert calls[1][1]["startTime"] == base + 2 * step
    assert calls[2][1]["startTime"] == base + 4 * step

    calls.clear()
    client.get_klines_window(
        "spot", "BTCUSDT", "1h", base, base + step,
        limit_per_page=5000, max_pages=1,
    )
    assert "api/v3/klines" in calls[0][0]
    assert calls[0][1]["limit"] == 1000

    calls.clear()
    client.get_klines_window(
        "futures", "BTCUSDT", "1h", base, base + step,
        limit_per_page=5000, max_pages=1,
    )
    assert calls[0][1]["limit"] == 1500


class _SpotStubClient:
    def __init__(self, symbols: set[str] | None) -> None:
        self.symbols = symbols
        self.window_calls: list[tuple] = []

    def get_spot_exchange_info(self, *, cancel_check=None):
        return ExchangeInfoLite(symbols=frozenset(self.symbols or set()))

    def get_klines_window(
        self, market, symbol, interval, start_ms, end_ms, *,
        limit_per_page=1000, max_pages=12, cancel_check=None,
    ):
        self.window_calls.append(
            (market, symbol, start_ms, end_ms, limit_per_page, max_pages)
        )
        if not self.symbols:
            return pd.DataFrame()
        return build_kline_frame([start_ms])


def test_spot_klines_window_resolves_symbol():
    stub = _SpotStubClient({"PEPEUSDT"})
    service = MarketDataService(client=stub)
    result = service.get_spot_klines_window(
        "1000PEPEUSDT", "1h", 0, STEP, limit_per_page=5000, max_pages=4
    )
    assert isinstance(result, SpotKlinesResult)
    assert result.spot_symbol == "PEPEUSDT"
    assert result.frame is not None and len(result.frame) == 1
    assert stub.window_calls[0][0] == "spot"
    assert stub.window_calls[0][1] == "PEPEUSDT"
    assert stub.window_calls[0][4] == 1000

    missing = MarketDataService(client=_SpotStubClient({"BTCUSDT"}))
    bad = missing.get_spot_klines_window("PEPEUSDT", "1h", 0, STEP)
    assert bad.frame is None and bad.error and "не найдена" in bad.error


def test_binance_oi_history_pagination_usd_and_30d_stop(monkeypatch):
    client = MarketDataClient()
    step = STEP
    now = 1_700_000_000_000 // step * step
    calls: list[dict] = []

    def fake_get_json(url, params, cancel_check=None):
        calls.append(dict(params))
        end = int(params["endTime"])
        limit = int(params["limit"])
        rows = []
        for i in range(limit):
            ts = end - i * step
            if ts < now - 30 * DAY_MS:
                break
            rows.append(
                {
                    "symbol": "BTCUSDT",
                    "sumOpenInterest": str(1000.0 + i),
                    "sumOpenInterestValue": str(50000.0 + i),
                    "timestamp": ts,
                }
            )
        return rows

    monkeypatch.setattr(client, "_get_json", fake_get_json)
    coin, usd = client.get_binance_oi_history(
        "BTCUSDT", "1h", 2000, now - 100 * DAY_MS, now, return_usd=True
    )
    assert not coin.empty and usd is not None
    assert list(usd.index) == list(coin.index)
    assert float(usd.iloc[-1]) == pytest.approx(50000.0)
    assert float(coin.iloc[-1]) == pytest.approx(1000.0)
    assert float(usd.iloc[0]) - float(coin.iloc[0]) == pytest.approx(49000.0)
    assert len(calls) >= 2
    assert all(c["limit"] == 500 for c in calls)
    assert calls[0]["endTime"] == now
    assert calls[1]["endTime"] < calls[0]["endTime"]
    assert int(coin.index[0]) >= now - 30 * DAY_MS - step


def test_bybit_okx_oi_fields_and_caps(monkeypatch):
    step = STEP
    now = 1_700_000_000_000 // step * step
    desired_start = now - 5000 * step

    # ---- OKX: row[2]=oiCcy, row[3]=oiUsd; динамический потолок страниц ----
    okx_client = MarketDataClient()
    okx_calls: list[dict] = []

    def fake_okx(url, params, cancel_check=None):
        okx_calls.append(dict(params))
        end = int(params.get("end", now))
        rows = []
        for i in range(100):
            ts = end - i * step
            if ts < desired_start:
                break
            rows.append([str(ts), "123.0", str(1000.0 + i), str(50000.0 + i)])
        return {"code": "0", "data": rows}

    monkeypatch.setattr(okx_client, "_get_json", fake_okx)
    coin, usd = okx_client.get_okx_oi_history(
        "BTC-USDT-SWAP", "1H", 5000, desired_start, return_usd=True
    )
    assert not coin.empty and usd is not None
    assert float(coin.iloc[-1]) == pytest.approx(1000.0)
    assert float(usd.iloc[-1]) == pytest.approx(50000.0)
    assert float(usd.iloc[0]) - float(coin.iloc[0]) == pytest.approx(49000.0)
    assert 45 <= len(okx_calls) <= 80
    assert okx_calls[0]["limit"] == 100
    assert "end" not in okx_calls[0]
    assert "end" in okx_calls[1]

    okx_calls.clear()
    okx_client.get_okx_oi_history(
        "BTC-USDT-SWAP", "1H", 5000, desired_start, max_pages=3
    )
    assert len(okx_calls) == 3

    # ---- Bybit: openInterest (coin), без USD; endTime + cursor ----
    bybit_client = MarketDataClient()
    bybit_calls: list[dict] = []

    def fake_bybit(url, params, cancel_check=None):
        bybit_calls.append(dict(params))
        end = int(params.get("endTime", now))
        rows = [
            {"openInterest": str(700.0 + i), "timestamp": str(end - i * step)}
            for i in range(200)
        ]
        return {"retCode": 0, "result": {"list": rows, "nextPageCursor": "cur-1"}}

    monkeypatch.setattr(bybit_client, "_get_json", fake_bybit)
    series = bybit_client.get_bybit_oi_history(
        "BTCUSDT", "1h", 1000, desired_start, end_ms=now - step, max_pages=2
    )
    assert isinstance(series, pd.Series) and not series.empty
    assert len(bybit_calls) == 2
    assert bybit_calls[0]["endTime"] == now - step
    assert "cursor" not in bybit_calls[0]
    assert bybit_calls[1]["cursor"] == "cur-1"
    assert "endTime" not in bybit_calls[1]
    assert bybit_calls[0]["limit"] == 200


def test_funding_history_pagination_and_limits(monkeypatch):
    client = MarketDataClient()
    step = STEP
    now = 1_700_000_000_000 // step * step
    page_calls: list[dict] = []

    def fake_get_json(url, params, cancel_check=None):
        page_calls.append(dict(params))
        start = int(params["startTime"])
        if len(page_calls) == 1:
            rows = [
                {"fundingTime": start + i * 8 * step, "fundingRate": "0.0001"}
                for i in range(1000)
            ]
        else:
            rows = [
                {"fundingTime": start + i * 8 * step, "fundingRate": "0.0002"}
                for i in range(3)
            ]
        return rows

    monkeypatch.setattr(client, "_get_json", fake_get_json)
    series = client.get_funding_history("BTCUSDT", now, now + 10000 * step)
    assert len(page_calls) == 2
    assert page_calls[0]["limit"] == 1000
    assert page_calls[0]["startTime"] == now
    assert page_calls[1]["startTime"] == now + 999 * 8 * step + 1
    assert len(series) == 1003
    assert float(series.iloc[0]) == pytest.approx(0.01)
    assert float(series.iloc[-1]) == pytest.approx(0.02)
    assert series.index.is_monotonic_increasing


# -------------------- 6-8: fetcher (декойплинг, live, гэпы) --------------------


def _make_fetcher(service, tmp_path, monkeypatch, *, use_cache=True, progress=None):
    monkeypatch.setattr(fetcher_module, "now_ms", lambda: NOW)
    return DashboardFetcher(
        service=service,
        progress_cb=progress,
        use_cache=use_cache,
        cache_dir=tmp_path,
    )


def test_fetch_full_decouples_funding_from_oi_cutoff(monkeypatch, tmp_path):
    step = STEP
    params = DashboardParams(timeframe="1h", history_bars=800, visible_bars=100)
    history_start = _floor((NOW - 800 * step), step)
    fut = make_market_frame(800)
    binance_oi = oi_series(
        [1000.0 + i for i in range(5)],
        start_open_ms=LIVE_OPEN - 4 * step,
    )
    funding = pd.Series(
        [0.01, 0.02],
        index=pd.Index([NOW - 32 * DAY_MS, NOW - 9 * step], dtype="int64"),
    )
    service = FakeService(
        fut=fut,
        oi={"binance": binance_oi, "bybit": binance_oi, "okx": binance_oi},
        funding=funding,
    )
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()

    funding_calls = service.calls_of("get_funding_history")
    assert funding_calls
    funding_start = funding_calls[0]["start_ms"]
    assert funding_start == history_start - step
    assert funding_start < NOW - 31 * DAY_MS

    oi_calls = service.calls_of("get_oi_history")
    by_exchange = {call["exchange"]: call for call in oi_calls}
    binance_target = max(history_start, NOW - 30 * DAY_MS + step)
    assert by_exchange["binance"]["desired_start"] == binance_target
    assert by_exchange["bybit"]["desired_start"] == history_start
    assert by_exchange["okx"]["desired_start"] == history_start

    assert raw.funding_series is not None and len(raw.funding_series) == 2
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    meta = store.get_sync_meta("1h", "oi_binance")
    assert meta is not None and meta.backfill_done is True
    store.close_thread_connection()


def _floor(ts_ms: int, step_ms: int = STEP) -> int:
    return (int(ts_ms) // int(step_ms)) * int(step_ms)


def _cached_raw(fut, *, spot=None, spot_symbol=None, funding=None):
    return DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=STEP,
        fut_klines=fut,
        spot_klines=spot,
        spot_available=bool(spot is not None and not spot.empty),
        spot_symbol=spot_symbol,
        oi_by_exchange={},
        oi_available={},
        oi_limited_before_ms={},
        live_oi_by_exchange={},
        funding_series=funding,
        premium=None,
        enabled_exchanges=("binance",),
        fetched_at_ms=NOW - STEP,
    )


def test_fetch_live_funding_incremental(monkeypatch, tmp_path):
    step = STEP
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=100)
    fut = make_market_frame(50)
    cached_funding_ts = NOW - 10 * step
    cached = _cached_raw(
        fut,
        funding=pd.Series(
            [0.01], index=pd.Index([cached_funding_ts], dtype="int64")
        ),
    )
    service = FakeService(
        fut=fut,
        funding=pd.Series([0.02], index=pd.Index([LIVE_OPEN], dtype="int64")),
        oi={"binance": oi_series([1000.0], start_open_ms=LIVE_OPEN - step)},
        oi_usd={"binance": oi_series([50000.0], start_open_ms=LIVE_OPEN - step)},
    )
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw = fetcher.fetch_live(cached, params)
    fetcher.close()

    funding_calls = service.calls_of("get_funding_history")
    assert len(funding_calls) == 1
    expected_start = _floor(cached_funding_ts - DAY_MS, step)
    assert funding_calls[0]["start_ms"] == expected_start
    assert funding_calls[0]["start_ms"] > int(fut.index[0])
    assert raw.funding_series is not None and len(raw.funding_series) == 2

    # Пустой кэш funding -> от самого раннего fut-бара, НЕ now - 30*step
    cached_empty = replace(cached, funding_series=None)
    service2 = FakeService(fut=fut, funding=pd.Series(dtype=float))
    fetcher2 = _make_fetcher(service2, tmp_path, monkeypatch)
    fetcher2.fetch_live(cached_empty, params)
    fetcher2.close()
    calls2 = service2.calls_of("get_funding_history")
    assert calls2[0]["start_ms"] == _floor(int(fut.index[0]) - step, step)
    assert calls2[0]["start_ms"] < NOW - 40 * step


def test_fetch_live_gap_and_error_handling(monkeypatch, tmp_path):
    bybit_okx_off = DashboardParams(
        timeframe="1h",
        history_bars=200,
        visible_bars=100,
        use_bybit=False,
        use_okx=False,
    )

    # (a) Гэп по фьючерсам -> полная загрузка (окно)
    cached_fut_stale_gap = build_kline_frame(
        market_opens(10, include_live=False) - 9 * STEP - 9 * STEP
    )
    service_a = FakeService(fut=make_market_frame(10))
    fetcher_a = _make_fetcher(service_a, tmp_path, monkeypatch, use_cache=False)
    raw_a = fetcher_a.fetch_live(
        _cached_raw(cached_fut_stale_gap), bybit_okx_off
    )
    fetcher_a.close()
    assert any("разрыв сетки" in w for w in raw_a.warnings)
    assert service_a.calls_of("get_klines_window")

    # (b) Гэп по споту -> полная загрузка
    fut_fresh = make_market_frame(10)
    spot_stale = build_kline_frame(
        market_opens(10, include_live=False) - 9 * STEP - 9 * STEP
    )
    service_b = FakeService(fut=fut_fresh, spot=make_market_frame(10))
    fetcher_b = _make_fetcher(service_b, tmp_path, monkeypatch, use_cache=False)
    raw_b = fetcher_b.fetch_live(
        _cached_raw(fut_fresh, spot=spot_stale, spot_symbol="BTCUSDT"),
        bybit_okx_off,
    )
    fetcher_b.close()
    assert any("разрыв спота" in w for w in raw_b.warnings)
    spot_window_calls = [
        call
        for call in service_b.calls_of("get_klines_window")
        if call["market"] == "spot"
    ]
    assert spot_window_calls

    # (c) Ошибка fut_patch при свежем кэше -> warning, кэш сохранён
    service_c = FakeService(fut=make_market_frame(10))
    service_c.fail["get_klines_latest"] = RuntimeError("boom")
    fetcher_c = _make_fetcher(service_c, tmp_path, monkeypatch, use_cache=False)
    raw_c = fetcher_c.fetch_live(_cached_raw(fut_fresh), bybit_okx_off)
    fetcher_c.close()
    assert any("Live klines Binance" in w for w in raw_c.warnings)
    assert not service_c.calls_of("get_klines_window")
    assert len(raw_c.fut_klines) == len(fut_fresh)

    # (d) Ошибка fut_patch при устаревшем кэше -> полная загрузка
    stale_opens = np.arange(
        LIVE_OPEN - 6 * STEP, LIVE_OPEN - STEP, STEP, dtype=np.int64
    )
    stale_fut = build_kline_frame(stale_opens)
    service_d = FakeService(fut=make_market_frame(10))
    service_d.fail["get_klines_latest"] = RuntimeError("boom")
    fetcher_d = _make_fetcher(service_d, tmp_path, monkeypatch, use_cache=False)
    raw_d = fetcher_d.fetch_live(_cached_raw(stale_fut), bybit_okx_off)
    fetcher_d.close()
    assert any("устаревший кэш" in w for w in raw_d.warnings)
    assert service_d.calls_of("get_klines_window")


# -------------------- 9-13: SQLite store --------------------


def test_store_roundtrip_upsert_dedup(tmp_path):
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    frame = build_kline_frame(market_opens(5, include_live=False), zero_rows=(0,))
    assert store.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    loaded = store.load_klines("1h", "futures")
    assert list(loaded.index) == list(frame.index)
    assert float(loaded["close"].iloc[1]) == pytest.approx(
        float(frame["close"].iloc[1])
    )
    assert float(loaded["quote_volume"].iloc[0]) == 0.0

    updated = frame.copy()
    updated["close"] = updated["close"] + 5.0
    assert store.upsert_klines("1h", "futures", updated, now_ms=NOW, step_ms=STEP)
    loaded2 = store.load_klines("1h", "futures")
    assert float(loaded2["close"].iloc[2]) == pytest.approx(
        float(updated["close"].iloc[2])
    )

    ts = LIVE_OPEN - 2 * STEP
    coin = pd.Series([100.0, 101.0], index=pd.Index([ts, ts + STEP], dtype="int64"))
    usd = pd.Series([5000.0, 5100.0], index=pd.Index([ts, ts + STEP], dtype="int64"))
    assert store.upsert_oi("1h", "binance", coin, usd, step_ms=STEP, now_ms=NOW)
    coin2 = pd.Series([110.0], index=pd.Index([ts + STEP], dtype="int64"))
    assert store.upsert_oi("1h", "binance", coin2, None, step_ms=STEP, now_ms=NOW)
    oi_frame = store.load_oi("1h", "binance")
    assert float(oi_frame.loc[ts + STEP, "oi_coin"]) == pytest.approx(110.0)
    assert float(oi_frame.loc[ts + STEP, "oi_usd"]) == pytest.approx(5100.0)
    assert float(oi_frame.loc[ts, "oi_usd"]) == pytest.approx(5000.0)

    funding = pd.Series(
        [0.01, -0.02], index=pd.Index([ts, ts + 8 * STEP], dtype="int64")
    )
    assert store.upsert_funding(funding)
    loaded_funding = store.load_funding()
    assert list(loaded_funding.index) == [ts, ts + 8 * STEP]
    assert float(loaded_funding.iloc[1]) == pytest.approx(-0.02)

    store.set_spot_symbol("1000pepeusdt")
    assert store.get_spot_symbol() == "1000PEPEUSDT"
    store.close_thread_connection()


def test_store_preserves_oi_older_than_30_days(monkeypatch, tmp_path):
    step = STEP
    params = DashboardParams(timeframe="1h", history_bars=800, visible_bars=100)
    old_ts_raw = NOW - 90 * DAY_MS
    old_ts = normalize_snapshots(
        pd.Series([900.0], index=pd.Index([old_ts_raw], dtype="int64")), step
    ).index[0]
    old_ts = int(old_ts)
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    store.upsert_oi(
        "1h",
        "binance",
        pd.Series([900.0], index=pd.Index([old_ts_raw], dtype="int64")),
        None,
        step_ms=step,
        now_ms=NOW,
    )
    meta0 = store.get_sync_meta("1h", "oi_binance")
    assert meta0 is not None and meta0.backfill_done is False

    fut = make_market_frame(300)
    recent_ts = LIVE_OPEN - 5 * step + np.arange(5, dtype=np.int64) * step
    recent_oi = pd.Series(
        np.arange(5, dtype=float) + 1000.0, index=pd.Index(recent_ts, dtype="int64")
    )
    service = FakeService(
        fut=fut, oi={"binance": recent_oi}, oi_usd={"binance": recent_oi * 100.0}
    )
    service.oi_floor_ms["binance"] = NOW - 30 * DAY_MS
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()

    merged = raw.oi_by_exchange["binance"]
    assert int(merged.index[0]) == old_ts
    assert int(merged.index[-1]) >= int(recent_oi.index[-1])
    assert any("старше 30д" in w for w in raw.warnings)
    loaded = store.load_oi("1h", "binance")
    assert int(loaded.index[0]) == old_ts
    meta = store.get_sync_meta("1h", "oi_binance")
    assert meta is not None and meta.backfill_done is True

    # Повторный синк: backfill_done=True -> только хвост, старые строки не тронуты
    service.calls.clear()
    fetcher2 = _make_fetcher(service, tmp_path, monkeypatch)
    fetcher2.fetch_full("BTCUSDT", params)
    fetcher2.close()
    oi_calls = service.calls_of("get_oi_history")
    assert oi_calls
    assert oi_calls[0]["desired_start"] == LIVE_OPEN - 3 * step
    loaded_after = store.load_oi("1h", "binance")
    assert int(loaded_after.index[0]) == old_ts
    store.close_thread_connection()


def test_oi_timestamps_rounded_dedup(tmp_path):
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    base = LIVE_OPEN - 5 * STEP
    raw_index = pd.Index(
        [base + STEP + 12345, base + STEP + STEP // 2 - 1], dtype="int64"
    )
    coin = pd.Series([111.0, 222.0], index=raw_index)
    usd = pd.Series([1110.0, 2220.0], index=raw_index)
    assert store.upsert_oi("1h", "binance", coin, usd, step_ms=STEP, now_ms=NOW)
    extra = pd.Series(
        [333.0], index=pd.Index([base + 2 * STEP + 100], dtype="int64")
    )
    assert store.upsert_oi("1h", "binance", extra, None, step_ms=STEP, now_ms=NOW)
    loaded = store.load_oi("1h", "binance")
    assert list(loaded.index) == [base + STEP, base + 2 * STEP]
    assert all(int(ts) % STEP == 0 for ts in loaded.index)
    assert float(loaded.loc[base + STEP, "oi_coin"]) == pytest.approx(222.0)
    assert float(loaded.loc[base + STEP, "oi_usd"]) == pytest.approx(2220.0)
    assert float(loaded.loc[base + 2 * STEP, "oi_coin"]) == pytest.approx(333.0)
    store.close_thread_connection()


def test_store_retention_prune_by_count_only(tmp_path):
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path, max_bars=5, max_funding=3)
    opens = np.array(
        [NOW - (i + 5) * DAY_MS - 400 * DAY_MS for i in range(10)], dtype=np.int64
    )
    frame = build_kline_frame(opens)
    assert store.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    loaded = store.load_klines("1h", "futures")
    assert len(loaded) == 5
    # Прунится только по счётному потолку: сохранены самые новые (пусть и >30д)
    assert int(loaded.index.min()) == int(sorted(opens)[5] // STEP * STEP)
    assert int(loaded.index.max()) == int(max(opens) // STEP * STEP)

    old_oi_ts = LIVE_OPEN - 500 * DAY_MS + np.arange(10, dtype=np.int64) * STEP
    store.upsert_oi(
        "1h",
        "binance",
        pd.Series(np.arange(10, dtype=float), index=pd.Index(old_oi_ts, dtype="int64")),
        None,
        step_ms=STEP,
        now_ms=NOW,
    )
    oi_loaded = store.load_oi("1h", "binance")
    assert len(oi_loaded) == 5
    assert int(oi_loaded.index.max()) == int(old_oi_ts[-1])
    assert int(oi_loaded.index.min()) == int(old_oi_ts[5])

    # 3 точки старше 90 дней при cap=5 не удаляются по возрасту
    few_ts = np.array(
        [NOW - 200 * DAY_MS, NOW - 150 * DAY_MS, NOW - 90 * DAY_MS], dtype=np.int64
    )
    store.upsert_oi(
        "1h",
        "okx",
        pd.Series([1.0, 2.0, 3.0], index=pd.Index(few_ts, dtype="int64")),
        None,
        step_ms=STEP,
        now_ms=NOW,
    )
    assert len(store.load_oi("1h", "okx")) == 3

    funding_idx = np.array(
        [NOW - (i + 1) * 8 * STEP for i in range(5)], dtype=np.int64
    )
    store.upsert_funding(pd.Series(np.arange(5, dtype=float), index=funding_idx))
    funding_loaded = store.load_funding()
    assert len(funding_loaded) == 3
    assert int(funding_loaded.index.min()) == int(sorted(funding_idx)[2])
    meta_star = store.get_sync_meta("*", "funding")
    assert meta_star is not None
    assert store.get_sync_meta("1h", "funding") is None
    store.close_thread_connection()


def test_store_schema_corruption_and_incompatible_recovery(tmp_path):
    frame = build_kline_frame(market_opens(3, include_live=False))
    warnings_list: list[str] = []
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path, on_warning=warnings_list.append)
    assert store.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    assert store.get_meta("schema_version") == str(SCHEMA_VERSION)
    db_path = store.db_path
    store.close_thread_connection()
    for suffix in ("", "-wal", "-shm"):
        side = Path(str(db_path) + suffix)
        if side.exists():
            side.unlink()
    db_path.write_bytes(b"this is not a sqlite database " * 200)

    warnings_list.clear()
    broken = CvdOiStore(
        "BTCUSDT", cache_dir=tmp_path, on_warning=warnings_list.append
    )
    assert broken.load_klines("1h", "futures").empty
    assert any(
        "переименован" in w or "поврежд" in w for w in warnings_list
    ), warnings_list
    assert list(tmp_path.glob("*.corrupt-*"))
    assert broken.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    assert len(broken.load_klines("1h", "futures")) == len(frame)
    broken.close_thread_connection()

    # Несовместимая версия схемы -> .incompatible-* и чистый файл
    inc_warnings: list[str] = []
    eth = CvdOiStore("ETHUSDT", cache_dir=tmp_path, on_warning=inc_warnings.append)
    assert eth.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    eth_path = eth.db_path
    eth.close_thread_connection()
    conn = sqlite3.connect(str(eth_path))
    try:
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
    finally:
        conn.close()
    inc_warnings.clear()
    future = CvdOiStore("ETHUSDT", cache_dir=tmp_path, on_warning=inc_warnings.append)
    assert future.load_klines("1h", "futures").empty
    assert any("incompatible" in w for w in inc_warnings), inc_warnings
    assert list(tmp_path.glob("*.incompatible-*"))
    assert future.upsert_klines("1h", "futures", frame, now_ms=NOW, step_ms=STEP)
    assert len(future.load_klines("1h", "futures")) == len(frame)
    future.close_thread_connection()


# -------------------- 14-16: инкрементальный синк / live bar --------------------


def test_incremental_sync_tail_and_left_backfill(monkeypatch, tmp_path):
    step = STEP
    fut = make_market_frame(300)
    service = FakeService(
        fut=fut, spot=make_market_frame(300), spot_symbol="BTCUSDT"
    )
    params_small = DashboardParams(timeframe="1h", history_bars=100, visible_bars=50)
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw1 = fetcher.fetch_full("BTCUSDT", params_small)
    fetcher.close()
    fut_calls = [
        c
        for c in service.calls_of("get_klines_window")
        if c["market"] == "futures"
    ]
    assert len(fut_calls) == 1
    assert fut_calls[0]["max_pages"] == 6
    assert len(raw1.fut_klines) == 101
    assert int(raw1.fut_klines.index[0]) == _floor(NOW - 100 * step, step)

    service.calls.clear()
    fetcher2 = _make_fetcher(service, tmp_path, monkeypatch)
    raw2 = fetcher2.fetch_full("BTCUSDT", params_small)
    fetcher2.close()
    fut_calls2 = [
        c
        for c in service.calls_of("get_klines_window")
        if c["market"] == "futures"
    ]
    assert len(fut_calls2) == 1  # только хвост, без повтора левого края
    last_cached = int(raw1.fut_klines.index[-1])
    assert fut_calls2[0]["start_ms"] == last_cached - 2 * step
    assert len(raw2.fut_klines) == len(raw1.fut_klines)

    params_big = DashboardParams(timeframe="1h", history_bars=200, visible_bars=50)
    service.calls.clear()
    fetcher3 = _make_fetcher(service, tmp_path, monkeypatch)
    raw3 = fetcher3.fetch_full("BTCUSDT", params_big)
    fetcher3.close()
    fut_calls3 = [
        c
        for c in service.calls_of("get_klines_window")
        if c["market"] == "futures"
    ]
    assert len(fut_calls3) == 2
    tail_call, head_call = fut_calls3
    assert tail_call["start_ms"] == int(raw2.fut_klines.index[-1]) - 2 * step
    new_history_start = _floor(NOW - 200 * step, step)
    assert head_call["start_ms"] == new_history_start
    assert head_call["end_ms"] == int(raw2.fut_klines.index[0]) - step
    assert int(raw3.fut_klines.index[0]) == new_history_start

    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    meta = store.get_sync_meta("1h", "fut_klines")
    assert meta is not None and meta.first_ms == new_history_start
    store.close_thread_connection()


def test_okx_backfill_target_clamped_to_retention(monkeypatch, tmp_path):
    """OKX отдаёт ~1440 баров: цель бэкфилла клампится, один чанк и done=True."""
    from app.services.market_data.api_utils import OKX_OI_MAX_BARS

    step = STEP
    params = DashboardParams(
        timeframe="1h", history_bars=4000, visible_bars=100, use_bybit=False
    )
    fut = make_market_frame(4000)
    okx_series = oi_series(
        np.arange(3500, dtype=float) + 50_000.0,
        start_open_ms=LIVE_OPEN - 3500 * step,
    )
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    recent = okx_series.tail(50)
    store.upsert_oi("1h", "okx", recent, None, step_ms=step, now_ms=NOW)

    service = FakeService(fut=fut, oi={"okx": okx_series})
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw1 = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()
    bf_calls = [
        c
        for c in service.calls_of("get_oi_history")
        if c["exchange"] == "okx" and c["end_ms"] is not None
    ]
    assert len(bf_calls) == 1
    assert bf_calls[0]["max_pages"] == 15
    assert bf_calls[0]["end_ms"] == int(recent.index[0]) - 1
    history_start = _floor(NOW - 4000 * step, step)
    expected_target = max(history_start, NOW - OKX_OI_MAX_BARS * step)
    assert bf_calls[0]["desired_start"] == expected_target
    first_after_1 = int(raw1.oi_by_exchange["okx"].index[0])
    assert first_after_1 == int(okx_series.index[-1550])
    meta1 = store.get_sync_meta("1h", "oi_okx")
    assert meta1 is not None and meta1.backfill_done is True

    # Повторный синк уже не запускает бэкфилл OKX.
    service2 = FakeService(fut=fut, oi={"okx": okx_series})
    fetcher2 = _make_fetcher(service2, tmp_path, monkeypatch)
    raw2 = fetcher2.fetch_full("BTCUSDT", params)
    fetcher2.close()
    bf_calls2 = [
        c
        for c in service2.calls_of("get_oi_history")
        if c["exchange"] == "okx" and c["end_ms"] is not None
    ]
    assert bf_calls2 == []
    assert int(raw2.oi_by_exchange["okx"].index[0]) == first_after_1
    store.close_thread_connection()


def test_bybit_backfill_bounded_and_resume(monkeypatch, tmp_path):
    """Bybit (200×15=3000 точек/синк) догружает левый край за 2 синка."""
    step = STEP
    params = DashboardParams(
        timeframe="1h", history_bars=4000, visible_bars=100, use_okx=False
    )
    fut = make_market_frame(4000)
    bybit_series = oi_series(
        np.arange(7000, dtype=float) + 20_000.0,
        start_open_ms=LIVE_OPEN - 6999 * step,
    )
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    recent = bybit_series.tail(50)
    store.upsert_oi("1h", "bybit", recent, None, step_ms=step, now_ms=NOW)

    service = FakeService(fut=fut, oi={"bybit": bybit_series})
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    raw1 = fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()
    bf1 = [
        c
        for c in service.calls_of("get_oi_history")
        if c["exchange"] == "bybit" and c["end_ms"] is not None
    ]
    assert len(bf1) == 1
    assert bf1[0]["max_pages"] == 15
    assert bf1[0]["end_ms"] == int(recent.index[0]) - 1
    first_after_1 = int(raw1.oi_by_exchange["bybit"].index[0])
    assert first_after_1 == int(bybit_series.index[3950])
    meta1 = store.get_sync_meta("1h", "oi_bybit")
    assert meta1 is not None and meta1.backfill_done is False

    service2 = FakeService(fut=fut, oi={"bybit": bybit_series})
    fetcher2 = _make_fetcher(service2, tmp_path, monkeypatch)
    raw2 = fetcher2.fetch_full("BTCUSDT", params)
    fetcher2.close()
    bf2 = [
        c
        for c in service2.calls_of("get_oi_history")
        if c["exchange"] == "bybit" and c["end_ms"] is not None
    ]
    assert len(bf2) == 1
    assert bf2[0]["end_ms"] == first_after_1 - 1
    assert int(raw2.oi_by_exchange["bybit"].index[0]) == int(
        bybit_series.index[950]
    )
    meta2 = store.get_sync_meta("1h", "oi_bybit")
    assert meta2 is not None and meta2.backfill_done is True
    store.close_thread_connection()


def test_backfill_cancellation_keeps_consistent_cache(monkeypatch, tmp_path):
    step = STEP
    params = DashboardParams(
        timeframe="1h", history_bars=1000, visible_bars=100, use_bybit=False
    )
    fut = make_market_frame(1000)
    okx_series = oi_series(
        np.arange(900, dtype=float) + 500.0,
        start_open_ms=LIVE_OPEN - 900 * step,
    )
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    recent = okx_series.tail(30)
    store.upsert_oi("1h", "okx", recent, None, step_ms=step, now_ms=NOW)

    service = FakeService(fut=fut, oi={"okx": okx_series})

    def raise_on_backfill(name: str, kw: dict) -> None:
        if name == "get_oi_history" and kw.get("end_ms") is not None:
            service.on_call = None
            raise DashboardFetchCancelled("cancelled mid-backfill")

    service.on_call = raise_on_backfill
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    with pytest.raises(DashboardFetchCancelled):
        fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()

    meta = store.get_sync_meta("1h", "oi_okx")
    assert meta is not None and meta.backfill_done is False
    assert int(meta.first_ms) == int(recent.index[0])
    assert len(store.load_oi("1h", "okx")) == 30

    # Повторный запуск продолжает с курсора и доводит бэкфилл до конца
    service2 = FakeService(fut=fut, oi={"okx": okx_series})
    fetcher2 = _make_fetcher(service2, tmp_path, monkeypatch)
    raw = fetcher2.fetch_full("BTCUSDT", params)
    fetcher2.close()
    bf_calls = [
        c
        for c in service2.calls_of("get_oi_history")
        if c["exchange"] == "okx" and c["end_ms"] is not None
    ]
    assert bf_calls and bf_calls[0]["end_ms"] == int(recent.index[0]) - 1
    assert bf_calls[0]["max_pages"] == 15
    assert int(raw.oi_by_exchange["okx"].index[0]) == int(okx_series.index[0])
    meta2 = store.get_sync_meta("1h", "oi_okx")
    assert meta2 is not None and meta2.backfill_done is True
    store.close_thread_connection()


def test_live_bar_is_closed_flag(monkeypatch, tmp_path):
    step = STEP
    params = DashboardParams(
        timeframe="1h",
        history_bars=50,
        visible_bars=20,
        use_bybit=False,
        use_okx=False,
    )
    fut = make_market_frame(10)
    service = FakeService(fut=fut)
    fetcher = _make_fetcher(service, tmp_path, monkeypatch)
    fetcher.fetch_full("BTCUSDT", params)
    fetcher.close()
    db_path = tmp_path / "BTCUSDT.sqlite3"
    flags = read_kline_flags(db_path)
    assert flags[LIVE_OPEN] == 0
    assert all(flags[ts] == 1 for ts in flags if ts != LIVE_OPEN)

    # Live-обновление перезаписывает теκущий бар как is_closed=0
    cached = _cached_raw(fut)
    live_updated = fut.copy()
    live_updated.loc[LIVE_OPEN, "close"] = 777.0
    service2 = FakeService(fut=live_updated)
    fetcher2 = _make_fetcher(service2, tmp_path, monkeypatch)
    fetcher2.fetch_live(cached, params)
    fetcher2.close()
    conn = sqlite3.connect(str(db_path))
    try:
        close_val, is_closed = conn.execute(
            "SELECT close, is_closed FROM klines WHERE symbol='BTCUSDT' "
            "AND market='futures' AND open_time_ms=?",
            (LIVE_OPEN,),
        ).fetchone()
    finally:
        conn.close()
    assert float(close_val) == pytest.approx(777.0)
    assert int(is_closed) == 0

    # После перехода границы бара тот же ts становится is_closed=1
    store = CvdOiStore("BTCUSDT", cache_dir=tmp_path)
    store.upsert_klines(
        "1h", "futures", live_updated.tail(1), now_ms=NOW + step, step_ms=step
    )
    store.close_thread_connection()
    flags2 = read_kline_flags(db_path)
    assert flags2[LIVE_OPEN] == 1


def test_cvd_math_window_and_utc():
    step = STEP
    day0_start = (LIVE_OPEN // DAY_MS) * DAY_MS
    # 22:00, 23:00 предыдущего UTC-дня и 00:00, 01:00 следующего
    opens = np.array(
        [
            day0_start - 2 * step,
            day0_start - step,
            day0_start,
            day0_start + step,
        ],
        dtype=np.int64,
    )
    frame = build_kline_frame(opens)
    now = day0_start + 2 * step + step // 2
    raw = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=step,
        fut_klines=frame,
        spot_klines=None,
        spot_available=False,
        spot_symbol=None,
        fetched_at_ms=now,
    )
    params = DashboardParams(
        timeframe="1h", history_bars=200, visible_bars=10, cvd_mode="window"
    )
    bundle = build_dashboard_bundle(raw, params)
    # close = 100, 100.5, 101, 101.5; delta = 2*(close*10*0.6) - close*10 = 2*close
    deltas = np.array([200.0, 201.0, 202.0, 203.0])
    np.testing.assert_allclose(bundle.fut_cvd_usd, np.cumsum(deltas), atol=1e-9)
    assert not bundle.fut_cvd_breaks.any()
    assert bundle.anchor_open_ms == int(opens[0])

    bundle_utc = build_dashboard_bundle(
        raw, replace(params, cvd_mode="utc")
    )
    np.testing.assert_allclose(
        bundle_utc.fut_cvd_usd, np.array([200.0, 401.0, 202.0, 405.0]), atol=1e-9
    )
    assert list(bundle_utc.fut_cvd_breaks) == [True, False, True, False]


def _build_parity_raw(n_closed: int) -> DashboardRaw:
    step = STEP
    opens = market_opens(n_closed, include_live=True)
    fut = build_kline_frame(opens, zero_rows=(3,))
    spot = build_kline_frame(opens[10:-2], zero_rows=(1,))
    bin_ts = np.delete(opens[20:], 3)
    binance = pd.Series(
        np.arange(len(bin_ts), dtype=float) + 1000.0,
        index=pd.Index(bin_ts, dtype="int64"),
    )
    bybit = pd.Series(
        np.arange(n_closed + 1 - 5, dtype=float) + 700.0,
        index=pd.Index(opens[5:], dtype="int64"),
    )
    okx = pd.Series(
        np.arange(n_closed + 1 - 30, dtype=float) + 300.0,
        index=pd.Index(opens[30:], dtype="int64"),
    )
    funding = pd.Series(
        [0.01, -0.02, 0.015],
        index=pd.Index(
            [opens[-1] - 5 * step, opens[-1] - 2 * step, opens[-1]],
            dtype="int64",
        ),
    )
    return DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=step,
        fut_klines=fut,
        spot_klines=spot,
        spot_available=True,
        spot_symbol="BTCUSDT",
        oi_by_exchange={"binance": binance, "bybit": bybit, "okx": okx},
        oi_available={"binance": True, "bybit": True, "okx": True},
        oi_limited_before_ms={"binance": NOW - 30 * DAY_MS},
        live_oi_by_exchange={"binance": 1234.5, "bybit": 123.0, "okx": 55.0},
        funding_series=funding,
        premium=PremiumIndex(
            mark_price=100.0,
            index_price=99.5,
            last_funding_rate_pct=0.01,
            next_funding_time_ms=NOW + step,
        ),
        enabled_exchanges=("binance", "bybit", "okx"),
        fetched_at_ms=NOW,
        oi_usd_by_exchange={"binance": binance * 10.0, "okx": okx * 9.0},
        live_oi_usd_by_exchange={"binance": 12345.0, "okx": 495.0},
        anchor_open_ms=int(opens[0]),
    )


def _opt_float(value: object) -> float:
    return np.nan if value is None else float(value)  # type: ignore[arg-type]


def _assert_bundle_matches_reference(
    bundle: DashboardBundle, ref: dict[str, object]
) -> None:
    rows = ref["bars"]
    assert isinstance(rows, list)
    n = len(rows)
    assert len(bundle.bars) == n
    assert bundle.times_ms.shape == (n,)
    np.testing.assert_array_equal(bundle.times_ms, [row["ts"] for row in rows])
    assert bundle.anchor_open_ms == ref["anchor_open_ms"]
    for arr_name, key in (
        ("open_arr", "open"),
        ("high_arr", "high"),
        ("low_arr", "low"),
        ("close_arr", "close"),
        ("volume_arr", "volume"),
        ("quote_volume_arr", "quote_volume"),
        ("fut_delta_usd", "fut_delta_usd"),
    ):
        np.testing.assert_allclose(
            getattr(bundle, arr_name),
            [row[key] for row in rows],
            rtol=0,
            atol=1e-9,
        )
    for arr_name, key in (
        ("spot_delta_usd", "spot_delta_usd"),
        ("fut_cvd_usd", "fut_cvd_usd"),
        ("spot_cvd_usd", "spot_cvd_usd"),
        ("oi_total", "oi_total"),
        ("oi_usd_total", "oi_usd_total"),
        ("oi_delta", "oi_delta"),
        ("oi_delta_usd", "oi_delta_usd"),
    ):
        np.testing.assert_allclose(
            getattr(bundle, arr_name),
            [_opt_float(row[key]) for row in rows],
            rtol=0,
            atol=1e-9,
            equal_nan=True,
        )
    np.testing.assert_array_equal(
        bundle.oi_coverage_count, ref["oi_coverage_count"]
    )
    assert bundle.oi_partial_before_ms == ref["oi_partial_before_ms"]
    assert bundle.oi_exchange_from_ms == ref["oi_exchange_from_ms"]
    assert list(bundle.fut_cvd_breaks) == [
        row["fut_cvd_break_before"] for row in rows
    ]
    assert list(bundle.spot_cvd_breaks) == [
        row["spot_cvd_break_before"] for row in rows
    ]
    for bar, row in zip(bundle.bars, rows):
        assert bar.open_time_ms == row["ts"]
        assert bar.is_live == row["is_live"]
        assert bar.open == pytest.approx(row["open"], abs=1e-9)
        assert bar.high == pytest.approx(row["high"], abs=1e-9)
        assert bar.low == pytest.approx(row["low"], abs=1e-9)
        assert bar.close == pytest.approx(row["close"], abs=1e-9)
        assert bar.volume == pytest.approx(row["volume"], abs=1e-9)
        assert bar.quote_volume == pytest.approx(row["quote_volume"], abs=1e-9)
        assert bar.fut_delta_usd == pytest.approx(row["fut_delta_usd"], abs=1e-9)
        assert bar.spot_delta_usd == (
            None
            if row["spot_delta_usd"] is None
            else pytest.approx(row["spot_delta_usd"], abs=1e-9)
        )
        for ex, ref_value in row["oi_by_exchange"].items():
            bar_value = bar.oi_by_exchange.get(ex)
            if ref_value is None:
                assert bar_value is None
            else:
                assert bar_value == pytest.approx(ref_value, abs=1e-9)


def test_vectorized_engine_parity_200_and_5000():
    for n_closed in (200, 5000):
        raw = _build_parity_raw(n_closed)
        params = DashboardParams(
            timeframe="1h", history_bars=n_closed + 100, visible_bars=100
        )
        bundle = build_dashboard_bundle(raw, params)
        ref = reference_engine(raw, params)
        _assert_bundle_matches_reference(bundle, ref)
        # 0.0 — валидное значение, не пропуск (zero_rows=(3,))
        assert float(bundle.quote_volume_arr[3]) == 0.0
        assert float(bundle.fut_delta_usd[3]) == 0.0
        assert bundle.bars[3].fut_delta_usd == 0.0
        assert bundle.anchor_open_ms == ref["anchor_open_ms"]
        assert bundle.anchor_open_ms == int(raw.fut_klines.index[0])

    # Бенчмарк 5000 баров (3 прогона)
    raw_big = _build_parity_raw(5000)
    params_big = DashboardParams(timeframe="1h", history_bars=5000, visible_bars=100)
    build_dashboard_bundle(raw_big, params_big)  # прогрев
    timings = []
    for _ in range(3):
        started = time.perf_counter()
        build_dashboard_bundle(raw_big, params_big)
        timings.append(time.perf_counter() - started)
    avg_ms = sum(timings) / len(timings) * 1000.0
    bench = (
        f"BENCHMARK build_dashboard_bundle 5000 bars: {avg_ms:.2f} ms/call "
        f"(3 runs, runs={[round(t * 1000.0, 2) for t in timings]} ms)"
    )
    print(bench)
    warnings.warn(bench, UserWarning, stacklevel=1)
    assert avg_ms < 2000.0


def test_live_bar_anchor_stability():
    step = STEP
    opens_closed = market_opens(300, include_live=False)
    fut_closed = build_kline_frame(opens_closed)
    raw1 = DashboardRaw(
        symbol="BTCUSDT",
        timeframe="1h",
        step_ms=step,
        fut_klines=fut_closed,
        spot_klines=None,
        spot_available=False,
        spot_symbol=None,
        fetched_at_ms=NOW,
    )
    params = DashboardParams(timeframe="1h", history_bars=400, visible_bars=100)
    bundle1 = build_dashboard_bundle(raw1, params, now_ms_value=NOW)
    assert len(bundle1.bars) == 300
    assert bundle1.bars[-1].is_live is False

    raw2 = replace(raw1, fut_klines=make_market_frame(300))
    bundle2 = build_dashboard_bundle(raw2, params, now_ms_value=NOW)
    assert len(bundle2.bars) == 301
    assert bundle2.bars[-1].is_live is True
    assert bundle2.anchor_open_ms == bundle1.anchor_open_ms
    assert bundle2.anchor_open_ms == int(fut_closed.index[0])
    np.testing.assert_allclose(
        bundle2.fut_cvd_usd[: len(bundle1.bars)], bundle1.fut_cvd_usd, atol=1e-9
    )
    np.testing.assert_array_equal(
        bundle2.times_ms[: len(bundle1.bars)], bundle1.times_ms
    )
    for bar_a, bar_b in zip(bundle1.bars, bundle2.bars[: len(bundle1.bars)]):
        assert bar_a.close == pytest.approx(bar_b.close, abs=1e-9)
        assert bar_a.fut_delta_usd == pytest.approx(bar_b.fut_delta_usd, abs=1e-9)

    # Левый бэкфилл меняет якорь
    older_opens = np.array(
        [int(fut_closed.index[0]) - 10 * step, int(fut_closed.index[0]) - 9 * step],
        dtype=np.int64,
    )
    older = build_kline_frame(older_opens, start_price=50.0)
    raw3 = replace(
        raw1, fut_klines=pd.concat([older, fut_closed]).sort_index()
    )
    bundle3 = build_dashboard_bundle(raw3, params, now_ms_value=NOW)
    assert bundle3.anchor_open_ms == int(older.index[0])
    assert bundle3.anchor_open_ms != bundle1.anchor_open_ms
    assert len(bundle3.bars) == 302


def test_bundle_arrays_funding_lookup_and_compat():
    raw = _build_parity_raw(120)
    params = DashboardParams(timeframe="1h", history_bars=200, visible_bars=50)
    bundle = build_dashboard_bundle(raw, params)
    n = len(bundle.bars)
    assert n == 121
    assert bundle.times_ms.dtype == np.int64 and bundle.times_ms.shape == (n,)
    for arr_name in (
        "open_arr",
        "high_arr",
        "low_arr",
        "close_arr",
        "volume_arr",
        "quote_volume_arr",
        "fut_delta_usd",
        "spot_delta_usd",
        "fut_cvd_usd",
        "spot_cvd_usd",
        "oi_total",
        "oi_delta",
        "oi_usd_total",
        "oi_delta_usd",
        "oi_coverage_count",
    ):
        arr = getattr(bundle, arr_name)
        assert isinstance(arr, np.ndarray) and arr.shape == (n,), arr_name
    assert bundle.oi_coverage_count.dtype == np.uint8
    assert set(bundle.oi_by_exchange) == {"binance", "bybit", "okx"}
    assert all(arr.shape == (n,) for arr in bundle.oi_by_exchange.values())
    assert set(bundle.oi_usd_by_exchange) == {"binance", "okx"}
    assert bundle.oi_usd_active_exchanges == ["binance", "okx"]
    assert bundle.oi_active_exchanges == ["binance", "bybit", "okx"]
    assert bundle.live_open_time_ms == LIVE_OPEN
    assert bundle.live_funding_rate_pct == pytest.approx(0.01)
    assert bundle.last_price == pytest.approx(bundle.bars[-1].close)

    # oi_delta: первый NaN, дальше pairwise-сумма по биржам, конечным на обоих барах
    assert np.isnan(bundle.oi_delta[0])
    mask = np.isfinite(bundle.oi_total)
    expected_delta = np.full(n, np.nan)
    for i in range(1, n):
        if not mask[i]:
            continue
        acc = 0.0
        ok = False
        for arr in bundle.oi_by_exchange.values():
            if np.isfinite(arr[i]) and np.isfinite(arr[i - 1]):
                acc += float(arr[i] - arr[i - 1])
                ok = True
        if ok:
            expected_delta[i] = acc
    np.testing.assert_allclose(bundle.oi_delta, expected_delta, equal_nan=True)
    # USD-агрегат нативный: только binance+okx (bybit в USD-рядах нет).
    usd_mask = np.isfinite(bundle.oi_usd_total)
    expected_usd_delta = np.full(n, np.nan)
    for i in range(1, n):
        if not usd_mask[i]:
            continue
        acc = 0.0
        ok = False
        for arr in bundle.oi_usd_by_exchange.values():
            if np.isfinite(arr[i]) and np.isfinite(arr[i - 1]):
                acc += float(arr[i] - arr[i - 1])
                ok = True
        if ok:
            expected_usd_delta[i] = acc
    np.testing.assert_allclose(
        bundle.oi_delta_usd, expected_usd_delta, equal_nan=True
    )
    # bybit не имеет USD -> не входит в oi_usd_active_exchanges
    assert "bybit" not in bundle.oi_usd_by_exchange

    # funding: отсортированные массивы + as-of helper
    ft = bundle.funding_times_ms
    assert ft.dtype == np.int64
    assert list(ft) == sorted(ft)
    assert list(bundle.funding_rates_pct) == pytest.approx([0.01, -0.02, 0.015])
    assert bundle.funding_rate_asof(int(ft[0]) - 1) is None
    assert bundle.funding_rate_asof(int(ft[0])) == pytest.approx(0.01)
    assert bundle.funding_rate_asof(int(ft[1]) - 1) == pytest.approx(0.01)
    assert bundle.funding_rate_asof(int(ft[1])) == pytest.approx(-0.02)
    assert bundle.funding_rate_asof(int(ft[2])) == pytest.approx(0.015)
    assert bundle.funding_rate_asof(NOW) == pytest.approx(0.015)
    assert [(e.funding_time_ms, e.rate_pct) for e in bundle.funding_events] == list(
        zip(ft.tolist(), bundle.funding_rates_pct.tolist())
    )
    assert bundle.funding_available is True

    # Опциональный слот basis из premium_klines
    basis = pd.DataFrame(
        {"basis_pct": np.arange(len(raw.fut_klines), dtype=float) * 0.1},
        index=raw.fut_klines.index,
    )
    bundle_basis = build_dashboard_bundle(
        replace(raw, premium_klines=basis), params
    )
    assert bundle_basis.premium_basis_pct is not None
    np.testing.assert_allclose(
        bundle_basis.premium_basis_pct,
        np.arange(len(bundle_basis.bars), dtype=float) * 0.1,
    )
















