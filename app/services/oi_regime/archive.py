"""Архивная аналитика OI & Delta Regime: SQLite ↔ кадр анализа и кэш.

Модуль связывает накопительное хранилище (:mod:`app.services.store.oi_store`)
с выровненным кадром движка без зависимостей от Qt:

* ``params_hash`` — стабильный хэш параметров расчёта;
* ``backfill_depth`` / ``store_needs_backfill`` — правила глубокого бэкфилла;
* ``aligned_frame_from_store`` — восстановление выровненного кадра из сырых
  баров SQLite (ΔOI, fut_delta, has_oi и т.д.);
* ``AnalyticsCache`` — кэш аналитики по ``(symbol, tf, params_hash,
  last_closed_bar_ms)``: при live-тике, когда последний закрытый бар и
  параметры не менялись, тяжёлая часть (полная база) не пересчитывается —
  пересчитывается только live-хвост;
* ``analyze_archive`` — сборка bundle (видимый хвост графика) + статистики по
  всей накопленной базе SQLite.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from app.services.market_data.api_utils import BINANCE_OI_MAX_AGE_MS
from app.services.oi_regime.engine import (
    _assemble_bundle,
    _atr14_context,
    _compute_bars_full,
    _outcome_horizons,
    _outcome_stats,
    coverage_from_bars,
)
from app.services.oi_regime.fetcher import AlignedRegimeData
from app.services.oi_regime.models import (
    ArchiveCoverage,
    CandleBar,
    OutcomeStats,
    RegimeBundle,
    RegimeParams,
    SetupStats,
)
from app.services.oi_regime.setups import compute_setup_stats

log = logging.getLogger(__name__)

BACKFILL_MAX_BARS = 3000
_PARAMS_HASH_FIELDS = (
    "timeframe",
    "z_window",
    "threshold_oi",
    "threshold_delta",
    "absorption_close_ratio",
    "absorption_min_z_delta",
    "absorption_effort_range_ratio",
    "absorption_mode",
    "absorption_effort_atr",
    "spot_sync_min_z",
    "spot_div_min_z",
    "spot_dead_max_z",
    "spot_dead_extreme_oi_z",
    "multi_bar_window",
    "multi_bar_threshold_oi",
    "multi_bar_threshold_delta",
    "trap_level_min_z",
    "use_bybit",
    "use_okx",
    "z_scale_floor_frac",
    "outcome_horizons",
)


def params_hash(params: RegimeParams | Any) -> str:
    """Короткий стабильный хэш параметров расчёта (для ключа кэша и БД)."""
    payload: dict[str, Any] = {}
    for name in _PARAMS_HASH_FIELDS:
        value = getattr(params, name, None)
        if isinstance(value, (list, tuple)):
            value = list(value)
        payload[name] = value
    try:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except TypeError:
        raw = json.dumps(asdict(params), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class ArchiveSnapshot:
    """Закэшированная аналитика закрытой части архива."""

    key: tuple[Any, ...]
    bars: list[CandleBar] = field(default_factory=list)
    outcome_stats: OutcomeStats = field(default_factory=OutcomeStats)
    # Статистика БЕЗ UI-фильтров (сырая, для записи в SQLite-архив сетапов).
    setup_stats: SetupStats = field(default_factory=SetupStats)
    # Статистика по комбинациям UI-фильтров (only_absorption, hide_weak_spot, hide_closes).
    setup_stats_by_filters: dict[tuple[bool, bool, bool], SetupStats] = field(
        default_factory=dict
    )
    last_atr14: float | None = None
    created_at_ms: int = 0


class AnalyticsCache:
    """LRU-кэш снимков аналитики по (symbol, tf, params_hash, last_closed_ms)."""

    def __init__(self, max_entries: int = 4) -> None:
        self._max_entries = max(1, int(max_entries))
        self._items: "OrderedDict[tuple[Any, ...], ArchiveSnapshot]" = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> ArchiveSnapshot | None:
        snap = self._items.get(key)
        if snap is not None:
            self._items.move_to_end(key)
        return snap

    def put(self, snapshot: ArchiveSnapshot) -> None:
        self._items[snapshot.key] = snapshot
        self._items.move_to_end(snapshot.key)
        while len(self._items) > self._max_entries:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    @staticmethod
    def make_key(
        symbol: str,
        params: RegimeParams,
        closed_frame: pd.DataFrame,
    ) -> tuple[Any, ...]:
        """Ключ кэша: (symbol, tf, params_hash, last_closed_ms, count, first_ms)."""
        if len(closed_frame) > 0:
            last_ms = int(closed_frame.index[-1])
            first_ms = int(closed_frame.index[0])
            count = int(len(closed_frame))
        else:
            last_ms = first_ms = 0
            count = 0
        return (
            str(symbol).strip().upper(),
            str(params.timeframe),
            params_hash(params),
            last_ms,
            count,
            first_ms,
        )


_default_cache = AnalyticsCache()


def get_analytics_cache() -> AnalyticsCache:
    return _default_cache


# ==================== БЭКФИЛЛ ====================


def backfill_depth(params: RegimeParams, step_ms: int) -> int:
    """Глубина бэкфилла: хватает и на график, и на доступные 30 дней OI."""
    step = max(1, int(step_ms))
    visible = int(getattr(params, "visible_bars", 600) or 600)
    z_window = int(getattr(params, "z_window", 60) or 60)
    closed_needed = max(1, visible + z_window + 10)
    thirty_day_bars = int(BINANCE_OI_MAX_AGE_MS // step)
    return int(min(BACKFILL_MAX_BARS, max(closed_needed, thirty_day_bars)))


def store_needs_backfill(
    store: Any,
    symbol: str,
    timeframe: str,
    step_ms: int,
    now_ms: int | None = None,
) -> bool:
    """True, если в SQLite пусто, архив устарел или есть разрыв в последнем окне."""
    if store is None:
        return False
    try:
        return bool(store.has_gap(symbol, timeframe, step_ms, now_ms=now_ms))
    except Exception:  # noqa: BLE001 - архив не должен ломать загрузку
        log.warning("Не удалось проверить разрыв OI-архива", exc_info=True)
        return False


# ==================== SQLITE → ВЫРОВНЕННЫЙ КАДР ====================


def _float_series(frame: pd.DataFrame, column: str, index: pd.Index) -> pd.Series:
    if column in frame:
        return pd.to_numeric(frame[column], errors="coerce").astype(np.float64)
    return pd.Series(np.nan, index=index, dtype=np.float64)


def aligned_frame_from_store(
    history: pd.DataFrame,
    step_ms: int,
    active_exchanges: list[str] | tuple[str, ...],
    live_row: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Восстанавливает выровненный кадр движка из сырых баров SQLite.

    ``history`` — результат ``OiStore.read_bars`` (индекс open_time_ms).
    Закрытые бары (``is_closed = 1``) восстанавливают ΔOI по биржам, сумму
    ΔOI по активным биржам, ``fut_delta`` и ``has_oi``; незакрытая live-строка
    добавляется из текущего снимка загрузки.
    """
    active = [str(ex) for ex in (active_exchanges or ["binance"])]
    if history is None or history.empty:
        closed = pd.DataFrame(index=pd.Index([], dtype="int64"))
    elif "is_closed" in history.columns:
        closed = history.loc[history["is_closed"].astype(int) == 1].sort_index()
    else:
        closed = history.sort_index()
    index = closed.index
    out = pd.DataFrame(index=index)
    for col in (
        "open",
        "high",
        "low",
        "close",
        "volume",
        "taker_buy",
        "quote_volume",
        "spot_delta",
        "basis_pct",
        "funding_rate",
    ):
        out[col] = _float_series(closed, col, index)
    if len(index):
        out["close_time_ms"] = index.to_numpy(dtype=np.int64) + int(step_ms) - 1
    else:
        out["close_time_ms"] = pd.Series(dtype=np.float64)
    out["spot_available"] = out["spot_delta"].notna()
    spot_ok = bool(out["spot_delta"].notna().any()) if len(out) else False
    for ex in ("binance", "bybit", "okx"):
        start_col = f"oi_{ex}_start"
        end_col = f"oi_{ex}_end"
        start = _float_series(closed, start_col, index)
        end = _float_series(closed, end_col, index)
        out[start_col] = start
        out[end_col] = end
        out[f"delta_oi_{ex}"] = end - start
    total = out["delta_oi_binance"].copy()
    for ex in active:
        if ex == "binance":
            continue
        delta = _float_series(out, f"delta_oi_{ex}", index)
        contribution = delta.where(delta.notna(), 0.0)
        total = total.add(contribution, fill_value=0.0)
    out["delta_oi_total"] = total.where(out["delta_oi_binance"].notna())
    out["fut_delta"] = 2.0 * out["taker_buy"] - out["volume"]
    out["is_live"] = False
    out["live_start_estimated"] = False
    out["has_oi"] = out["delta_oi_total"].notna()

    if live_row is not None and not live_row.empty:
        live = live_row.copy()
        target_columns = list(out.columns)
        live_aligned = pd.DataFrame(index=live.index)
        for col in target_columns:
            if col in live.columns:
                live_aligned[col] = live[col]
            elif col == "is_live":
                live_aligned[col] = True
            elif col in ("live_start_estimated", "spot_available", "has_oi"):
                live_aligned[col] = False
            else:
                live_aligned[col] = np.nan
        if "is_live" in live.columns:
            live_aligned["is_live"] = live["is_live"].astype(bool)
        if "spot_available" in live.columns:
            live_aligned["spot_available"] = live["spot_available"].astype(bool)
        if "has_oi" in live.columns:
            live_aligned["has_oi"] = live["has_oi"].astype(bool)
        if live["spot_delta"].notna().any():
            spot_ok = True
        out = pd.concat([out, live_aligned]) if len(out) else live_aligned
    out = out[~out.index.duplicated(keep="last")].sort_index()
    for col in ("is_live", "live_start_estimated", "spot_available", "has_oi"):
        out[col] = out[col].fillna(False).astype(bool)
    return out, spot_ok


def build_store_aligned(
    store: Any,
    symbol: str,
    timeframe: str,
    step_ms: int,
    *,
    active_exchanges: list[str] | tuple[str, ...],
    warnings: list[str] | None = None,
    live_row: pd.DataFrame | None = None,
) -> tuple[AlignedRegimeData, ArchiveCoverage]:
    """Читает полную историю (symbol, tf) из SQLite и собирает AlignedRegimeData."""
    history = store.read_bars(symbol, timeframe)
    frame, spot_ok = aligned_frame_from_store(
        history, step_ms, active_exchanges, live_row
    )
    first_ts, last_ts, oi_bars, total_bars = store.get_oi_coverage(symbol, timeframe)
    coverage = ArchiveCoverage(
        first_oi_ts_ms=first_ts,
        last_oi_ts_ms=last_ts,
        oi_bars=oi_bars,
        total_bars=total_bars,
    )
    active = list(active_exchanges or ["binance"])
    aligned = AlignedRegimeData(
        frame=frame,
        spot_available=spot_ok,
        exchange_valid={ex: True for ex in active},
        active_exchanges=active,
        live_start_estimated_by_ex={ex: False for ex in active},
        warnings=list(warnings or []),
    )
    return aligned, coverage


# ==================== АНАЛИТИКА С КЭШЕМ ====================


def _atr_at_last_closed(frame: pd.DataFrame, seed: float) -> float | None:
    atr_s, _ = _atr14_context(frame, seed)
    if frame is None or frame.empty:
        return None
    if "is_live" in frame:
        live_mask = frame["is_live"].astype(bool).to_numpy(dtype=bool)
    else:
        live_mask = np.zeros(len(frame), dtype=bool)
    closed_index = frame.index[~live_mask]
    if len(closed_index) == 0:
        return None
    value = atr_s.loc[closed_index[-1]]
    if pd.isna(value) or not np.isfinite(float(value)):
        return None
    return float(value)


def _seed_for_target_atr(tail_frame: pd.DataFrame, target_atr: float | None) -> float | None:
    """Решает seed ATR так, чтобы ATR последнего закрытого бара tail равнялся target."""
    if target_atr is None or not np.isfinite(float(target_atr)):
        return None
    a0 = _atr_at_last_closed(tail_frame, 0.0)
    a1 = _atr_at_last_closed(tail_frame, 1.0)
    if a0 is None or a1 is None or abs(a1 - a0) < 1e-12:
        return None
    return (float(target_atr) - a0) / (a1 - a0)


def _compute_live_bars(
    closed: pd.DataFrame,
    live_frame: pd.DataFrame,
    params: RegimeParams,
    active: list[str],
    *,
    fetched_at_ms: int,
    step_ms: int,
    last_atr: float | None,
) -> list[CandleBar]:
    """Пересчитывает только live-хвост на коротком окне поверх кэша закрытых баров."""
    z_window = max(1, int(params.z_window))
    k = max(3, min(6, int(params.multi_bar_window)))
    tail_len = z_window + 2 * k + 40
    tail_all = pd.concat([closed.tail(tail_len), live_frame]).sort_index()
    tail_all = tail_all[~tail_all.index.duplicated(keep="last")]
    seed = _seed_for_target_atr(tail_all, last_atr)
    tail_bars = _compute_bars_full(
        tail_all,
        active,
        params,
        fetched_at_ms=fetched_at_ms,
        step_ms=step_ms,
        atr_seed=seed,
    )
    return tail_bars[-len(live_frame):]


def analyze_archive(
    aligned: AlignedRegimeData,
    params: RegimeParams,
    symbol: str,
    *,
    fetched_at_ms: int,
    step_ms: int,
    cache: AnalyticsCache | None = None,
    coverage: ArchiveCoverage | None = None,
    stats_filters: tuple[bool, bool, bool] = (False, False, False),
) -> tuple[RegimeBundle, bool]:
    """Аналитика по всей базе SQLite с кэшем по закрытой части архива.

    Возвращает ``(bundle, cache_hit)``. При ``cache_hit=True`` тяжёлый расчёт
    закрытых баров и статистики сетапов не выполняется: переиспользуется
    снимок по ключу ``(symbol, tf, params_hash, last_closed_bar_ms, ...)``,
    а при наличии live-свечи пересчитывается только короткий live-хвост.

    UI-фильтры ``stats_filters`` = ``(only_absorption, hide_weak_spot,
    hide_closes)`` применяются только к производной статистике сетапов:
    сырые бары и сырая статистика (``bundle.setup_stats_raw``) остаются
    неизменными, а фильтрованная статистика кэшируется отдельно по
    комбинации флагов в рамках того же снимка.
    """
    frame = aligned.frame
    if frame is None or frame.empty:
        raise RuntimeError("Нет данных для расчёта OI & Delta Regime")
    active = list(aligned.active_exchanges or ["binance"])
    if "is_live" in frame.columns:
        live_mask = frame["is_live"].astype(bool)
    else:
        live_mask = pd.Series(False, index=frame.index, dtype=bool)
    closed = frame.loc[~live_mask]
    live_frame = frame.loc[live_mask]
    if closed.empty and live_frame.empty:
        raise RuntimeError("Нет данных для расчёта OI & Delta Regime")

    filters_key = (
        bool(stats_filters[0]) if len(stats_filters) > 0 else False,
        bool(stats_filters[1]) if len(stats_filters) > 1 else False,
        bool(stats_filters[2]) if len(stats_filters) > 2 else False,
    )
    horizons = _outcome_horizons(params)
    key = AnalyticsCache.make_key(symbol, params, closed)
    snapshot = cache.get(key) if cache is not None else None

    if snapshot is not None:
        cache_hit = True
        closed_bars = snapshot.bars
        outcome_stats = snapshot.outcome_stats
        raw_setup_stats = snapshot.setup_stats
        if not raw_setup_stats.rows and not raw_setup_stats.entries and closed_bars:
            raw_setup_stats = compute_setup_stats(closed_bars, params, horizons)
            snapshot.setup_stats = raw_setup_stats
        last_atr = snapshot.last_atr14
    else:
        cache_hit = False
        if closed.empty:
            closed_bars = []
        else:
            closed_bars = _compute_bars_full(
                closed,
                active,
                params,
                fetched_at_ms=fetched_at_ms,
                step_ms=step_ms,
            )
        outcome_stats = _outcome_stats(closed_bars, horizons)
        raw_setup_stats = compute_setup_stats(closed_bars, params, horizons)
        last_atr = next(
            (bar.atr14 for bar in reversed(closed_bars) if bar.atr14 is not None), None
        )
        snapshot = ArchiveSnapshot(
            key=key,
            bars=closed_bars,
            outcome_stats=outcome_stats,
            setup_stats=raw_setup_stats,
            setup_stats_by_filters={},
            last_atr14=last_atr,
            created_at_ms=int(time.time() * 1000),
        )
        if cache is not None:
            cache.put(snapshot)

    if filters_key == (False, False, False):
        setup_stats = raw_setup_stats
    else:
        cached_stats = snapshot.setup_stats_by_filters.get(filters_key)
        if cached_stats is None:
            cached_stats = compute_setup_stats(
                closed_bars,
                params,
                horizons,
                only_absorption=filters_key[0],
                hide_weak_spot=filters_key[1],
                hide_closes=filters_key[2],
            )
            snapshot.setup_stats_by_filters[filters_key] = cached_stats
        setup_stats = cached_stats

    live_bars: list[CandleBar] = []
    if not live_frame.empty and not closed.empty:
        live_bars = _compute_live_bars(
            closed,
            live_frame,
            params,
            active,
            fetched_at_ms=fetched_at_ms,
            step_ms=step_ms,
            last_atr=last_atr,
        )
    bars_full = list(closed_bars) + list(live_bars)
    archive_coverage = coverage or coverage_from_bars(bars_full)
    bundle = _assemble_bundle(
        bars_full,
        aligned,
        params,
        symbol,
        fetched_at_ms=fetched_at_ms,
        step_ms=step_ms,
        outcome_stats=outcome_stats,
        setup_stats=setup_stats,
        archive_coverage=archive_coverage,
        cache_hit=cache_hit,
        stats_filters=filters_key,
    )
    bundle.setup_stats_raw = raw_setup_stats
    return bundle, cache_hit


def persist_setups(
    store: Any,
    symbol: str,
    timeframe: str,
    params: RegimeParams,
    stats: SetupStats,
) -> int:
    """Записывает детальные сетапы и исходы в SQLite (кэш по params_hash)."""
    if store is None or stats is None:
        return 0
    setups: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    for entry in stats.entries:
        setups.append(
            {
                "setup_id": entry.setup_id,
                "kind": entry.kind,
                "subtype": entry.subtype,
                "direction": entry.direction,
                "anchor_time_ms": entry.anchor_time_ms,
                "entry_price": entry.entry_price,
                "atr14": entry.atr14,
                "extra": {"label": entry.label},
            }
        )
        for horizon, tri in sorted(entry.outcomes.items()):
            outcomes.append(
                {
                    "setup_id": entry.setup_id,
                    "horizon": int(horizon),
                    "mfe_pct": tri[0],
                    "mae_pct": tri[1],
                    "close_pct": tri[2],
                    "rr15_outcome": entry.rr15_outcome,
                    "rr15_r": entry.rr15_r,
                    "rr20_outcome": entry.rr20_outcome,
                    "rr20_r": entry.rr20_r,
                }
            )
    return store.upsert_setups(
        symbol, timeframe, params_hash(params), setups, outcomes
    )