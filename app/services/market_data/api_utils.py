"""Общие константы и чистые утилиты для REST-слоя рыночных данных.

Модуль не зависит от Qt и от конкретного инструмента: его используют
инструменты, работающие с публичными API Binance, Bybit и OKX.
"""

from __future__ import annotations

import logging
import time

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

BINANCE_FAPI = "https://fapi.binance.com"
BINANCE_SPOT = "https://api.binance.com"
BYBIT_API = "https://api.bybit.com"
OKX_API = "https://www.okx.com"

OKX_OI_HISTORY_URL = f"{OKX_API}/api/v5/rubik/stat/contracts/open-interest-history"
OKX_OPEN_INTEREST_URL = f"{OKX_API}/api/v5/public/open-interest"

TIMEFRAMES: dict[str, dict[str, object]] = {
    "5m": {"step_ms": 300_000, "bybit": "5min", "okx": "5m"},
    "15m": {"step_ms": 900_000, "bybit": "15min", "okx": "15m"},
    "1h": {"step_ms": 3_600_000, "bybit": "1h", "okx": "1H"},
    "4h": {"step_ms": 14_400_000, "bybit": "4h", "okx": "4H"},
}

BINANCE_KLINES_LIMIT = 1500
BINANCE_SPOT_KLINES_LIMIT = 1000
BINANCE_OI_LIMIT = 500
BYBIT_OI_LIMIT = 200
BYBIT_MAX_PAGES = 30
OKX_OI_LIMIT = 100
OKX_MAX_PAGES = 30
# OKX отдаёт максимум ~1440 последних баров на любой period (проверено live:
# 5m=1439, 15m=1440, 1H=1444, 4H=1440 строк); глубже истории у API нет.
OKX_OI_MAX_BARS = 1440
BINANCE_OI_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000
SECONDARY_RECOVERY_COOLDOWN_MS = 5 * 60 * 1000
MAX_OI_PAGES = 80
OI_PAGE_OVERLAP = 5


def oi_pages_needed(need_points: int, page_limit: int, *, extra: int = 2) -> int:
    """Количество страниц на ``need_points`` с запасом (ограничено MAX_OI_PAGES)."""
    need = max(1, int(need_points))
    limit = max(1, int(page_limit))
    pages = (need + OI_PAGE_OVERLAP + limit - 1) // limit + max(0, int(extra))
    return max(1, min(MAX_OI_PAGES, pages))

# Фиксированный порядок бирж для подписей, статусов и агрегации.
EXCHANGE_ORDER: tuple[str, ...] = ("binance", "bybit", "okx")
SECONDARY_EXCHANGES: tuple[str, ...] = ("bybit", "okx")
EXCHANGE_LABELS: dict[str, str] = {
    "binance": "Binance",
    "bybit": "Bybit",
    "okx": "OKX",
}

_QUOTE_ASSETS = ("USDT", "USDC", "FDUSD", "TUSD", "BUSD", "BTC", "ETH", "EUR", "USD")
_SPOT_NUMERIC_PREFIXES = ("1000000", "1000")


def now_ms() -> int:
    """Текущее время в миллисекундах UTC."""
    return int(time.time() * 1000)


def finite(value: object) -> bool:
    """True, если значение приводится к конечному float."""
    try:
        return bool(np.isfinite(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def add_warning(warnings: list[str], message: str) -> None:
    """Добавляет предупреждение без дублей, сохраняя порядок."""
    if message not in warnings:
        warnings.append(message)


def base_asset(symbol: str) -> str:
    """Возвращает базовый актив тикера (BTC для BTCUSDT)."""
    clean = str(symbol).strip().upper()
    for quote in _QUOTE_ASSETS:
        if clean.endswith(quote) and len(clean) > len(quote):
            return clean[: -len(quote)]
    return clean


def spot_symbol_candidates(symbol: str) -> list[str]:
    """Варианты спотового тикера: сам тикер и версия без префикса 1000/1000000."""
    clean = str(symbol).strip().upper()
    candidates = [clean]
    for prefix in _SPOT_NUMERIC_PREFIXES:
        if clean.startswith(prefix) and len(clean) > len(prefix):
            stripped = clean[len(prefix) :]
            if stripped and stripped not in candidates:
                candidates.append(stripped)
            break
    return candidates


def to_okx_swap_inst_id(symbol: str) -> str | None:
    """Конвертация тикера Binance в OKX swap instId (BTCUSDT → BTC-USDT-SWAP).

    Поддерживаются только USDT-маржинальные пары; для остальных возвращается
    ``None``, чтобы OKX-источник корректно отключился без падения мастер-загрузки.
    """
    clean = str(symbol).strip().upper()
    if not clean:
        return None
    if clean.endswith("USDT") and len(clean) > len("USDT"):
        return f"{clean[:-4]}-USDT-SWAP"
    return None


def timeframe_config(timeframe: str) -> dict[str, object]:
    """Возвращает конфигурацию ТФ; при неизвестном значении — fallback 1h."""
    clean = str(timeframe).strip().lower()
    if clean in TIMEFRAMES:
        return TIMEFRAMES[clean]
    log.warning(
        "Неизвестный таймфрейм %r — используется 1h",
        timeframe,
        extra={"tool": "MarketData"},
    )
    return TIMEFRAMES["1h"]


def normalize_snapshots(series: pd.Series | None, step_ms: int) -> pd.Series:
    """Округляет timestamp снимков к ближайшей границе шага и убирает дубли."""
    if series is None or len(series) == 0:
        return pd.Series(dtype=np.float64)
    clean = pd.Series(
        pd.to_numeric(series.to_numpy(dtype=np.float64), errors="coerce"),
        index=pd.to_numeric(series.index, errors="coerce"),
    )
    clean = clean[np.isfinite(clean.index.to_numpy(dtype=np.float64))]
    clean = clean[np.isfinite(clean.to_numpy(dtype=np.float64))]
    if clean.empty:
        return pd.Series(dtype=np.float64)

    half = step_ms // 2
    rounded = ((clean.index.to_numpy(dtype=np.int64) + half) // step_ms) * step_ms
    grouped = pd.DataFrame({"ts": rounded, "value": clean.to_numpy(dtype=np.float64)})
    grouped = grouped.groupby("ts", sort=True, as_index=False)["value"].last()
    return pd.Series(
        grouped["value"].to_numpy(dtype=np.float64), index=grouped["ts"].to_numpy()
    )


def merge_klines(
    base: pd.DataFrame | None, patch: pd.DataFrame | None, max_rows: int
) -> pd.DataFrame:
    """Сливает свечи по индексу open_time, оставляя последние значения."""
    if base is None or base.empty:
        result = patch.copy() if patch is not None else pd.DataFrame()
    elif patch is None or patch.empty:
        result = base.copy()
    else:
        result = pd.concat([base, patch])
    if result.empty:
        return result
    result = result[~result.index.duplicated(keep="last")].sort_index()
    return result.tail(max_rows)


def merge_series(
    base: pd.Series | None, patch: pd.Series | None, max_points: int
) -> pd.Series:
    """Сливает разреженные ряды по timestamp, оставляя последние значения."""
    if base is None or base.empty:
        result = patch.copy() if patch is not None else pd.Series(dtype=np.float64)
    elif patch is None or patch.empty:
        result = base.copy()
    else:
        result = pd.concat([base, patch])
    if result.empty:
        return result
    result = result[~result.index.duplicated(keep="last")].sort_index()
    return result.tail(max_points)


def align_asof(series: pd.Series | None, target_index: pd.Index) -> pd.Series:
    """Выравнивает разреженный ряд на сетку баров: последнее значение <= ts."""
    target = np.asarray(target_index, dtype=np.int64)
    empty = pd.Series(np.nan, index=pd.Index(target), dtype=np.float64)
    if series is None or series.empty or target.size == 0:
        return empty
    ordered = series[~series.index.duplicated(keep="last")].sort_index()
    left = pd.DataFrame({"ts": target}).sort_values("ts")
    right = pd.DataFrame(
        {
            "ts": ordered.index.to_numpy(dtype=np.int64),
            "value": ordered.to_numpy(dtype=np.float64),
        }
    ).sort_values("ts")
    merged = pd.merge_asof(left, right, on="ts", direction="backward")
    aligned = pd.Series(
        merged["value"].to_numpy(dtype=np.float64),
        index=merged["ts"].to_numpy(dtype=np.int64),
    )
    return aligned.reindex(pd.Index(target))
