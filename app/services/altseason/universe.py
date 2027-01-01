"""Построение чистого альт-универсума (стейблы/обёртки/плечевые токены исключены)."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable

from app.services.altseason.client import AltseasonApiClient
from app.services.altseason.models import AltseasonFetchCancelled, UniverseCoin
from app.services.market_data.api_utils import add_warning

log = logging.getLogger(__name__)

CancelCheck = Callable[[], object] | None

BTC_SYMBOL = "BTCUSDT"
ETH_SYMBOL = "ETHUSDT"

# Стейблкоины и фиат-привязанные токены.
STABLE_FIAT_BASES: frozenset[str] = frozenset(
    {
        "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "USDP", "DAI", "USDE",
        "USD1", "USDS", "RLUSD", "USDG", "USDCV", "USD0", "XUSD", "USDD",
        "EUR", "AEUR", "EURI", "EURC", "GBP", "TRY", "BRL", "AUD", "RUB",
        "UAH", "ZAR", "PLN", "JPY", "IDRT", "BFUSD", "USTC", "PYUSD",
    }
)

# Обёртки, ликвидные стейки, синтетические дубли и товарные токены.
WRAPPED_BASES: frozenset[str] = frozenset(
    {
        "WBTC", "CBBTC", "WETH", "BETH", "WBETH", "STETH", "WSTETH",
        "BNSOL", "WSOL", "WBNB", "PAXG", "XAUT",
    }
)

# Явные плечевые токены Binance (3x/5x long/short), а не голый суффикс:
# (UP|DOWN|BULL|BEAR)$ ложно отсекал бы, например, JUP и SYRUP.
_LEVERAGED_BASES = (
    r"BTC|ETH|BNB|XRP|ADA|DOT|LINK|LTC|BCH|EOS|TRX|XLM|UNI|AAVE|SUSHI|"
    r"FIL|YFI|XTZ|SXP|1INCH|SOL|DOGE|MATIC|AVAX"
)
LEVERAGED_RE = re.compile(
    rf"^(?:{_LEVERAGED_BASES})(?:UP|DOWN|BULL|BEAR)$|(?:3L|3S|5L|5S)$"
)

TOP10_MAJORS = 10


def is_clean_alt(base: str) -> bool:
    """True, если базовый актив — чистый альткоин (без стейблов/обёрток/плечей)."""
    clean = str(base or "").strip().upper()
    if not clean or clean == "BTC":
        return False
    if clean in STABLE_FIAT_BASES or clean in WRAPPED_BASES:
        return False
    return not LEVERAGED_RE.search(clean)


def _symbols_by_base(
    rows: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    """Справочник {база: строка exchangeInfo} по USDT-парам."""
    result: dict[str, dict[str, object]] = {}
    for item in rows:
        symbol = str(item.get("symbol", "")).upper()
        base = str(item.get("baseAsset", "")).upper()
        if not symbol or not base or not symbol.endswith("USDT"):
            continue
        result.setdefault(base, item)
    return result


def _volumes_by_symbol(rows: list[dict[str, object]]) -> dict[str, float]:
    result: dict[str, float] = {}
    for item in rows:
        symbol = str(item.get("symbol", "")).upper()
        if not symbol:
            continue
        try:
            value = float(item.get("quoteVolume"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        result[symbol] = value
    return result


def _coingecko_ranks(
    markets: list[dict[str, object]] | None,
) -> tuple[dict[str, int], dict[str, float]]:
    """{base: позиция} и {base: market_cap_usd} из ответа CoinGecko."""
    ranks: dict[str, int] = {}
    caps: dict[str, float] = {}
    if not markets:
        return ranks, caps
    position = 0
    for item in markets:
        base = str(item.get("symbol", "")).strip().upper()
        if not base or base in ranks:
            continue
        position += 1
        ranks[base] = position
        try:
            cap = float(item.get("market_cap"))
        except (TypeError, ValueError):
            cap = 0.0
        caps[base] = cap if math.isfinite(cap) and cap > 0 else 0.0
    return ranks, caps


def build_universe(
    client: AltseasonApiClient,
    *,
    size: int = 50,
    cancel_check: CancelCheck = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[list[UniverseCoin], list[str]]:
    """Строит универсум: BTC (бенчмарк) + Top-N чистых альтов (включая ETH).

    Ранжирование — CoinGecko market cap; при его недоступности (429/таймаут)
    автоматический fallback на 24h quote volume Binance. ETHUSDT всегда входит
    в альт-корзину (tier="major"), только BTCUSDT — бенчмарк.
    """
    warnings: list[str] = []
    top_n = max(1, int(size))

    def _stage(text: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(text)
            except Exception:
                log.debug("Ошибка progress_cb Altseason", exc_info=True)

    def _probe() -> None:
        if cancel_check is not None and cancel_check():
            raise AltseasonFetchCancelled("Построение универсума Altseason отменено")

    _stage("Справочники Binance (spot + futures)...")
    _probe()
    try:
        spot_info = client.get_spot_exchange_info(cancel_check=cancel_check)
    except AltseasonFetchCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - фолбэк на futures
        spot_info = []
        add_warning(warnings, f"Binance spot exchangeInfo: {exc}")
    _probe()
    try:
        fut_info = client.get_futures_exchange_info(cancel_check=cancel_check)
    except AltseasonFetchCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - фолбэк на spot
        fut_info = []
        add_warning(warnings, f"Binance futures exchangeInfo: {exc}")
    if not spot_info and not fut_info:
        raise RuntimeError("Binance exchangeInfo недоступен (spot и futures)")

    _probe()
    _stage("Тикеры 24ч Binance...")
    try:
        spot_tickers = client.get_spot_tickers_24hr(cancel_check=cancel_check)
    except AltseasonFetchCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        spot_tickers = []
        add_warning(warnings, f"Binance spot 24hr: {exc}")
    _probe()
    try:
        fut_tickers = client.get_futures_tickers_24hr(cancel_check=cancel_check)
    except AltseasonFetchCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        fut_tickers = []
        add_warning(warnings, f"Binance futures 24hr: {exc}")

    spot_by_base = _symbols_by_base(spot_info)
    fut_by_base = _symbols_by_base(fut_info)
    spot_vol = _volumes_by_symbol(spot_tickers)
    fut_vol = _volumes_by_symbol(fut_tickers)

    bases: set[str] = set(spot_by_base) | set(fut_by_base)
    # ВАЖНО: ETH остаётся в альт-корзине; бенчмарк только BTC.
    clean_bases = sorted(base for base in bases if base == "ETH" or is_clean_alt(base))
    if "ETH" not in clean_bases:
        clean_bases.append("ETH")

    _probe()
    _stage("Ранжирование по капитализации (CoinGecko)...")
    markets = None
    try:
        markets = client.get_coingecko_markets(cancel_check=cancel_check)
    except AltseasonFetchCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - fallback ниже
        log.info("CoinGecko markets error: %s", exc)
        markets = None
    ranks, caps = _coingecko_ranks(markets)
    rank_source = "coingecko" if ranks else "binance_volume"
    if not ranks:
        add_warning(
            warnings,
            "CoinGecko недоступен (429/таймаут) — ранжирование по объёму Binance 24ч",
        )

    def _spot_symbol(base: str) -> str:
        item = spot_by_base.get(base)
        return str(item.get("symbol", f"{base}USDT")) if item else f"{base}USDT"

    def _fut_symbol(base: str) -> str:
        item = fut_by_base.get(base)
        return str(item.get("symbol", f"{base}USDT")) if item else f"{base}USDT"

    def _volume(base: str) -> float:
        fut = fut_vol.get(_fut_symbol(base), 0.0)
        spot = spot_vol.get(_spot_symbol(base), 0.0)
        return max(fut, spot)

    if rank_source == "coingecko":
        ordered = sorted(
            clean_bases,
            key=lambda base: (
                0 if base in ranks else 1,
                ranks.get(base, 10_000),
                -_volume(base),
                base,
            ),
        )
    else:
        ordered = sorted(clean_bases, key=lambda base: (-_volume(base), base))

    # ETH гарантированно в Top-N (если его нет в списке — подставляем первым)
    if "ETH" in ordered:
        ordered.remove("ETH")
        ordered.insert(0, "ETH")

    selected = ordered[:top_n]
    universe: list[UniverseCoin] = [
        UniverseCoin(
            symbol=BTC_SYMBOL,
            base_asset="BTC",
            rank=0,
            tier="benchmark",
            market_cap_usd=caps.get("BTC"),
            quote_volume_24h_usd=_volume("BTC"),
            has_spot="BTC" in spot_by_base or BTC_SYMBOL in spot_vol,
            has_futures="BTC" in fut_by_base or BTC_SYMBOL in fut_vol,
            rank_source=rank_source,
        )
    ]
    for position, base in enumerate(selected, start=1):
        universe.append(
            UniverseCoin(
                symbol=_fut_symbol(base) if base in fut_by_base else _spot_symbol(base),
                base_asset=base,
                rank=position,
                tier="major" if position <= TOP10_MAJORS else "mid",
                market_cap_usd=caps.get(base),
                quote_volume_24h_usd=_volume(base),
                has_spot=base in spot_by_base or _spot_symbol(base) in spot_vol,
                has_futures=base in fut_by_base or _fut_symbol(base) in fut_vol,
                rank_source=rank_source,
            )
        )
    _stage(f"Универсум: BTC + {len(selected)} альтов ({rank_source})")
    return universe, warnings
