"""Тесты универсума Altseason: фильтры чистых альтов, ETH в корзине, fallback."""

from __future__ import annotations

from app.services.altseason.models import AltseasonFetchCancelled
from app.services.altseason.universe import build_universe, is_clean_alt


class FakeClient:
    """Минимальный фейковый клиент для build_universe."""

    def __init__(
        self,
        spot_symbols: list[str],
        fut_symbols: list[str],
        volumes: dict[str, float] | None = None,
        markets: list[dict[str, object]] | None = None,
    ) -> None:
        self._spot = spot_symbols
        self._fut = fut_symbols
        self._volumes = volumes or {}
        self._markets = markets

    def get_spot_exchange_info(self, *, cancel_check=None):
        return [
            {"symbol": sym, "baseAsset": sym[:-4], "quoteAsset": "USDT"}
            for sym in self._spot
        ]

    def get_futures_exchange_info(self, *, cancel_check=None):
        return [
            {"symbol": sym, "baseAsset": sym[:-4], "quoteAsset": "USDT"}
            for sym in self._fut
        ]

    def get_spot_tickers_24hr(self, *, cancel_check=None):
        return [
            {"symbol": sym, "quoteVolume": str(self._volumes.get(sym, 0.0))}
            for sym in self._spot
        ]

    def get_futures_tickers_24hr(self, *, cancel_check=None):
        return [
            {"symbol": sym, "quoteVolume": str(self._volumes.get(sym, 0.0))}
            for sym in self._fut
        ]

    def get_coingecko_markets(self, *, per_page=250, cancel_check=None):
        return self._markets


def test_is_clean_alt_positive_cases() -> None:
    # JUP и SYRUP — реальные альткоины, НЕ плечевые токены.
    for base in ("ETH", "SOL", "LINK", "ARB", "JUP", "SYRUP", "OP", "INJ"):
        assert is_clean_alt(base) is True, base


def test_is_clean_alt_filters_stables_wrapped_leveraged() -> None:
    for base in ("USDT", "USDC", "FDUSD", "DAI", "USDE", "EUR", "TUSD", "BFUSD"):
        assert is_clean_alt(base) is False, base
    for base in ("WBTC", "WETH", "STETH", "WSTETH", "BNSOL", "PAXG", "XAUT"):
        assert is_clean_alt(base) is False, base
    for base in ("BTCUP", "BTCDOWN", "ETHUP", "ETHDOWN", "BNBBULL", "SOLBEAR"):
        assert is_clean_alt(base) is False, base
    for base in ("BTC3L", "ETH3S", "SOL5L", "ADA5S"):
        assert is_clean_alt(base) is False, base
    assert is_clean_alt("BTC") is False


def test_build_universe_ranks_by_coingecko_and_keeps_eth() -> None:
    spot = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "JUPUSDT", "SYRUPUSDT", "USDCUSDT", "WBTCUSDT", "LINKUSDT"]
    fut = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    volumes = {
        "SOLUSDT": 5e8,
        "LINKUSDT": 1e8,
        "JUPUSDT": 5e7,
        "SYRUPUSDT": 2e7,
        "USDCUSDT": 9e9,
        "WBTCUSDT": 9e9,
    }
    markets = [
        {"symbol": "btc", "market_cap": 1e12},
        {"symbol": "eth", "market_cap": 4e11},
        {"symbol": "sol", "market_cap": 8e10},
        {"symbol": "link", "market_cap": 2e10},
        {"symbol": "jup", "market_cap": 1e9},
        {"symbol": "syrup", "market_cap": 5e8},
    ]
    universe, warnings = build_universe(
        FakeClient(spot, fut, volumes, markets), size=30
    )
    bases = [coin.base_asset for coin in universe]
    assert bases[0] == "BTC"
    assert universe[0].tier == "benchmark"
    assert "ETH" in bases
    assert universe[1].base_asset == "ETH"
    assert universe[1].tier == "major"
    # стейблы/обёртки исключены, JUP/SYRUP сохранены
    assert "USDC" not in bases and "WBTC" not in bases
    assert "JUP" in bases and "SYRUP" in bases
    assert all(coin.rank_source == "coingecko" for coin in universe)
    assert not warnings
    by_base = {coin.base_asset: coin for coin in universe}
    assert by_base["LINK"].has_futures is True
    assert by_base["JUP"].has_futures is False
    assert by_base["JUP"].has_spot is True
    # Top-10 major / mid деление
    assert by_base["SYRUP"].tier == "major"  # позиция <= 10


def test_build_universe_fallback_to_binance_volume() -> None:
    spot = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "JUPUSDT"]
    fut = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"]
    volumes = {"SOLUSDT": 9e8, "LINKUSDT": 5e8, "JUPUSDT": 1e7, "ETHUSDT": 3e8}
    universe, warnings = build_universe(
        FakeClient(spot, fut, volumes, markets=None), size=30
    )
    bases = [coin.base_asset for coin in universe]
    assert bases[0] == "BTC"
    assert bases[1] == "ETH"  # ETH всегда первой в альт-корзине
    assert bases[2] == "SOL"  # далее по объёму
    assert bases[3] == "LINK"
    assert bases[4] == "JUP"
    assert all(coin.rank_source == "binance_volume" for coin in universe)
    assert any("CoinGecko" in w for w in warnings)


def test_build_universe_respects_size() -> None:
    bases = ["BTC", "ETH"] + [f"T{i}" for i in range(40)]
    symbols = [f"{b}USDT" for b in bases]
    volumes = {f"{b}USDT": float(1000 - i) for i, b in enumerate(bases)}
    universe, _ = build_universe(
        FakeClient(symbols, symbols, volumes, markets=None), size=30
    )
    assert universe[0].base_asset == "BTC"
    assert len(universe) == 31  # BTC + Top-30 альтов
    majors = [c for c in universe[1:] if c.tier == "major"]
    mids = [c for c in universe[1:] if c.tier == "mid"]
    assert len(majors) == 10
    assert len(mids) == 20


def test_build_universe_cancellation() -> None:
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    client = FakeClient(symbols, symbols, {}, None)
    raised = False
    try:
        build_universe(client, size=30, cancel_check=lambda: True)
    except AltseasonFetchCancelled:
        raised = True
    assert raised
