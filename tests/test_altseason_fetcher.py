"""Тесты загрузчика Altseason: инкрементальный синк, TTL деривативов, fallback."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.altseason import fetcher as fetcher_module
from app.services.altseason.engine import build_altseason_bundle
from app.services.altseason.fetcher import AltseasonFetcher
from app.services.altseason.models import AltseasonFetchCancelled, AltseasonParams
from app.services.altseason.store import AltseasonStore

DAY_MS = 86_400_000

SPOT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "JUPUSDT"]
FUT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
VOLUMES = {
    "BTCUSDT": 1e10,
    "ETHUSDT": 5e8,
    "SOLUSDT": 1e9,
    "JUPUSDT": 1e7,
}


def _day_floor(ts: int) -> int:
    return (ts // DAY_MS) * DAY_MS


class FakeService:
    """Фейковый MarketDataService: отдаёт дневные свечи за последние N дней."""

    def __init__(self, now: int, total_days: int = 40) -> None:
        self.now = now
        self.total_days = total_days
        self.calls: list[tuple[str, str, int, int]] = []

    def get_klines_window(
        self,
        market: str,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        *,
        limit_per_page: int = 1000,
        max_pages: int = 2,
        cancel_check=None,
    ) -> pd.DataFrame:
        if cancel_check is not None and cancel_check():
            raise AltseasonFetchCancelled("cancelled")
        self.calls.append((market, symbol, int(start_ms), int(end_ms)))
        last_closed = _day_floor(self.now) - DAY_MS
        days = [
            last_closed - (self.total_days - 1 - i) * DAY_MS
            for i in range(self.total_days)
        ]
        days = [d for d in days if d >= int(start_ms)]
        if not days:
            return pd.DataFrame()
        seed = sum(ord(ch) for ch in symbol) % 7 + 1
        closes = np.array(
            [10.0 + seed + 0.01 * i for i in range(len(days))], dtype=np.float64
        )
        index = np.array(days, dtype=np.int64)
        return pd.DataFrame(
            {
                "open": closes,
                "high": closes * 1.01,
                "low": closes * 0.99,
                "close": closes,
                "quote_volume": np.full(len(days), 1e6),
            },
            index=index,
        )


class FakeClient:
    def __init__(
        self,
        now: int,
        *,
        coingecko_ok: bool = True,
        defillama_ok: bool = True,
    ) -> None:
        self.now = now
        self.coingecko_ok = coingecko_ok
        self.defillama_ok = defillama_ok
        self.premium_calls = 0
        self.oi_calls = 0

    def get_spot_exchange_info(self, *, cancel_check=None):
        return [
            {"symbol": s, "baseAsset": s[:-4], "quoteAsset": "USDT"}
            for s in SPOT_SYMBOLS
        ]

    def get_futures_exchange_info(self, *, cancel_check=None):
        return [
            {"symbol": s, "baseAsset": s[:-4], "quoteAsset": "USDT"}
            for s in FUT_SYMBOLS
        ]

    def get_spot_tickers_24hr(self, *, cancel_check=None):
        return [
            {"symbol": s, "quoteVolume": str(VOLUMES.get(s, 0.0))}
            for s in SPOT_SYMBOLS
        ]

    def get_futures_tickers_24hr(self, *, cancel_check=None):
        return [
            {"symbol": s, "quoteVolume": str(VOLUMES.get(s, 0.0))}
            for s in FUT_SYMBOLS
        ]

    def get_coingecko_markets(self, *, per_page=250, cancel_check=None):
        if not self.coingecko_ok:
            return None
        return [
            {"symbol": "btc", "market_cap": 1e12},
            {"symbol": "eth", "market_cap": 4e11},
            {"symbol": "sol", "market_cap": 8e10},
            {"symbol": "jup", "market_cap": 1e9},
        ]

    def get_premium_index_all(self, *, cancel_check=None):
        self.premium_calls += 1
        return [
            {"symbol": s, "markPrice": "100.0", "lastFundingRate": "0.0001"}
            for s in FUT_SYMBOLS
        ]

    def get_open_interest(self, symbol, *, cancel_check=None):
        self.oi_calls += 1
        if symbol == "SOLUSDT":
            raise RuntimeError("OI timeout")
        return 10_000.0

    def get_coingecko_global(self, *, cancel_check=None):
        if not self.coingecko_ok:
            return None
        return {
            "market_cap_percentage": {"btc": 55.0, "eth": 12.0},
            "total_market_cap": {"usd": 2.0e12},
        }

    def get_defillama_stablecoins(self, *, cancel_check=None):
        if not self.defillama_ok:
            return None
        last = _day_floor(self.now)
        payload: list[object] = []
        for i in range(40):
            day = last - (39 - i) * DAY_MS
            payload.append(
                {
                    "date": str(day // 1000),
                    "totalCirculating": {"peggedUSD": 1.0e11 * (1.0 + 0.001 * i)},
                }
            )
        return payload

    def close_thread_session(self) -> None:
        pass


@pytest.fixture
def now_ms_fixed(monkeypatch) -> int:
    fixed = _day_floor(1_750_000_000_000) + 12 * 3_600_000
    monkeypatch.setattr(fetcher_module, "now_ms", lambda: fixed)
    return fixed


def _make_fetcher(tmp_path, now, **client_kwargs):
    service = FakeService(now)
    client = FakeClient(now, **client_kwargs)
    store = AltseasonStore(cache_dir=tmp_path)
    fetcher = AltseasonFetcher(
        service=service, client=client, store=store, use_cache=True
    )
    return fetcher, service, client, store


def test_fetch_full_end_to_end(tmp_path, now_ms_fixed) -> None:
    fetcher, _service, _client, store = _make_fetcher(tmp_path, now_ms_fixed)
    raw = fetcher.fetch_full(AltseasonParams(universe_size=30, window_days=90))

    bases = [coin.base_asset for coin in raw.universe]
    assert bases[0] == "BTC"
    assert "ETH" in bases and "JUP" in bases
    assert "USDT" not in bases
    assert raw.deriv is not None and raw.deriv.funding_rate_pct
    assert raw.macro is not None
    assert raw.macro.btc_dominance == pytest.approx(55.0)
    assert raw.macro.btc_dominance_ex_stables is not None
    assert "BTCUSDT" in raw.deriv.open_interest_usd
    assert any("openInterest" in w for w in raw.warnings)
    assert "JUPUSDT" in raw.spot_klines
    assert "JUPUSDT" not in raw.fut_klines

    assert [c.symbol for c in store.load_universe()]
    assert store.kline_bounds("BTCUSDT", "spot")[1] is not None
    assert len(store.load_macro_series()) >= 1
    assert len(store.load_deriv_series()) >= 1

    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.composite_score is not None
    assert bundle.rows
    fetcher.close()


def test_incremental_sync_requests_only_tail(tmp_path, now_ms_fixed) -> None:
    fetcher, service, _client, _store = _make_fetcher(tmp_path, now_ms_fixed)
    params = AltseasonParams(universe_size=30, window_days=90)
    fetcher.fetch_full(params)
    first_start = min(call[2] for call in service.calls)

    service.calls.clear()
    fetcher.fetch_full(params)
    second_start = min(call[2] for call in service.calls)
    assert second_start > first_start
    last_closed = _day_floor(now_ms_fixed) - DAY_MS
    assert second_start >= last_closed - 3 * DAY_MS
    fetcher.close()


def test_derivatives_ttl_and_force_refresh(tmp_path, now_ms_fixed) -> None:
    fetcher, _service, client, _store = _make_fetcher(tmp_path, now_ms_fixed)
    params = AltseasonParams(universe_size=30, window_days=90)
    fetcher.fetch_full(params)
    assert client.premium_calls == 1

    fetcher.fetch_full(params)
    assert client.premium_calls == 1

    forced = AltseasonParams(universe_size=30, window_days=90, force_refresh=True)
    fetcher.fetch_full(forced)
    assert client.premium_calls == 2
    fetcher.close()


def test_macro_providers_failure_degrades_gracefully(
    tmp_path, now_ms_fixed
) -> None:
    fetcher, _service, _client, _store = _make_fetcher(
        tmp_path, now_ms_fixed, coingecko_ok=False, defillama_ok=False
    )
    raw = fetcher.fetch_full(AltseasonParams(universe_size=30, window_days=90))
    assert raw.macro is None
    assert all(coin.rank_source == "binance_volume" for coin in raw.universe)
    assert any("CoinGecko" in w for w in raw.warnings)
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.macro_available["coingecko"] is False
    assert bundle.macro_available["defillama"] is False
    assert bundle.composite_score is not None
    fetcher.close()


def test_cancellation_raises(tmp_path, now_ms_fixed) -> None:
    fetcher, _service, _client, _store = _make_fetcher(tmp_path, now_ms_fixed)
    fetcher._cancel_check = lambda: True
    raised = False
    try:
        fetcher.fetch_full(AltseasonParams(universe_size=30, window_days=90))
    except AltseasonFetchCancelled:
        raised = True
    assert raised
    fetcher.close()


def test_load_cached_before_and_after_fetch(tmp_path, now_ms_fixed) -> None:
    fetcher, _service, _client, _store = _make_fetcher(tmp_path, now_ms_fixed)
    params = AltseasonParams(universe_size=30, window_days=90)
    assert fetcher.load_cached(params) is None

    fetcher.fetch_full(params)
    cached = fetcher.load_cached(params)
    assert cached is not None
    assert cached.cache_info.get("source") == "cache"
    assert cached.universe
    bundle = build_altseason_bundle(cached, params)
    assert bundle.composite_score is not None
    fetcher.close()
