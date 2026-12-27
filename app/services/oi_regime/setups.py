"""Оценка сетапов OI & Delta Regime по всей накопленной истории (без Qt).

Математические инварианты:
* Для **любой** сделки направления ``side`` выполняется ``MFE >= 0`` и ``MAE <= 0``:
  - ``LONG``: ``MFE = max(0, (max_high - entry) / entry * 100)``,
    ``MAE = min(0, (min_low - entry) / entry * 100)``;
  - ``SHORT``: ``MFE = max(0, (entry - min_low) / entry * 100)``,
    ``MAE = min(0, (entry - max_high) / entry * 100)``.
* Оценка фиксированных R:R (1.5 и 2.0) идёт свеча за свечой после бара входа
  в пределах максимального горизонта без заглядывания в будущее. Базовый
  риск ``1R = 1.0 * ATR(14)`` на баре входа. Консервативный tie-breaker:
  если на одной свече задеты и SL, и TP — засчитывается **SL**.
* ``Hit TP%`` — доля TP среди всех оценённых сделок (``n``), ``Expectancy (R)`` =
  ``p_tp * RR - p_sl * 1.0 + p_open * mean_open_r`` на горизонте.
* Флаг недостаточной выборки: ``N < 25`` (``MIN_SAMPLE``).

Сетапы (без ошибки выжившего):
* режимы и поглощение (по направлениям);
* зона ловушки: формирование (включая **все** митигированные зоны) и ретест
  немитигированной зоны;
* «М-бар +» от бара завершения зоны в двух направлениях (продолжение/разворот);
* подтипы «М-бар +» (``flat`` / ``initiative`` / ``climax``) + осмысленный срез
  по споту внутри зоны: ``· спот подтверждён`` (большинство баров зоны
  подтверждают направление набора знаком спотовой дельты) и
  ``· дивергенция спота`` (большинство баров зоны расходятся с направлением).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

import numpy as np

from app.services.oi_regime.models import (
    RrMetric,
    OutcomeHorizonRow,
    SetupEntry,
    SetupStatRow,
    SetupStats,
    CandleBar,
)

MIN_SAMPLE = 25
RR_TARGETS: tuple[float, ...] = (1.5, 2.0)
DEFAULT_HORIZONS: tuple[int, ...] = (3, 6, 12)

# Направление торговли по режиму матрицы OI & Delta.
REGIME_SIDE: dict[str, str] = {
    "LONG_BUILD": "LONG",
    "SHORT_CLOSE": "LONG",
    "SHORT_BUILD": "SHORT",
    "LONG_CLOSE": "SHORT",
}
REGIME_LABELS: dict[str, str] = {
    "LONG_BUILD": "Покупатель набирает позицию",
    "LONG_CLOSE": "Покупатель закрывает позицию",
    "SHORT_BUILD": "Продавец набирает позицию",
    "SHORT_CLOSE": "Продавец закрывает позицию",
}
ABSORPTION_SIDE: dict[str, str] = {"SHORT_TRAP": "LONG", "LONG_TRAP": "SHORT"}
ABSORPTION_LABELS: dict[str, str] = {
    "SHORT_TRAP": "Поглощение продавцов у поддержки",
    "LONG_TRAP": "Поглощение покупателей у сопротивления",
}
SIDE_BY_TRAP_SIDE: dict[str, str] = {"SUPPORT": "LONG", "RESISTANCE": "SHORT"}
_SUBTYPE_TITLES: dict[str, str] = {
    "flat": "Ровный набор",
    "initiative": "Инициатива",
    "climax": "Кульминация",
}
_SUBTYPE_ORDER: tuple[str, ...] = ("flat", "initiative", "climax")


def _opposite(side: str) -> str:
    return "SHORT" if side == "LONG" else "LONG"


def _valid_anchor(bar: CandleBar) -> bool:
    """Бар-якорь сетапа: закрытый, не warmup и строго с OI."""
    return bool(not bar.is_live and not bar.is_warmup and bar.has_oi)


# ==================== MFE / MAE / R:R ====================


def trade_extremes(
    entry: float,
    side: str,
    max_high: float,
    min_low: float,
    exit_close: float,
) -> tuple[float, float, float] | None:
    """Возвращает ``(mfe_pct, mae_pct, close_pct)`` с инвариантом MFE>=0, MAE<=0."""
    if entry is None or entry <= 0:
        return None
    if side == "LONG":
        mfe = max(0.0, (max_high - entry) / entry * 100.0)
        mae = min(0.0, (min_low - entry) / entry * 100.0)
        close = (exit_close - entry) / entry * 100.0
    else:
        mfe = max(0.0, (entry - min_low) / entry * 100.0)
        mae = min(0.0, (entry - max_high) / entry * 100.0)
        close = (entry - exit_close) / entry * 100.0
    return mfe, mae, close


def evaluate_rr(
    bars: list[CandleBar],
    anchor_pos: int,
    side: str,
    rr: float,
    max_horizon: int,
) -> tuple[str, float] | None:
    """Проход свеча за свечой от бара входа до ``max_horizon``.

    Возвращает ``(outcome, r_multiple)``: outcome ∈ {"tp", "sl", "open"}.
    ``None`` — R-метрики для сетапа пропускаются (нет ATR/цены входа или
    недостаточно закрытых будущих свечей для горизонта).
    """
    if anchor_pos < 0 or anchor_pos >= len(bars):
        return None
    anchor = bars[anchor_pos]
    entry = float(anchor.close)
    atr = anchor.atr14
    if entry <= 0 or atr is None or not np.isfinite(atr) or float(atr) <= 0:
        return None
    risk = float(atr)
    end = anchor_pos + int(max_horizon)
    if end >= len(bars):
        return None
    if side == "LONG":
        sl = entry - risk
        tp = entry + rr * risk
    else:
        sl = entry + risk
        tp = entry - rr * risk
    for pos in range(anchor_pos + 1, end + 1):
        bar = bars[pos]
        if bar.is_live:
            return None
        if side == "LONG":
            sl_hit = float(bar.low) <= sl
            tp_hit = float(bar.high) >= tp
        else:
            sl_hit = float(bar.high) >= sl
            tp_hit = float(bar.low) <= tp
        # Консервативный tie-breaker: SL приоритетнее TP на одной свече.
        if sl_hit:
            return "sl", -1.0
        if tp_hit:
            return "tp", float(rr)
    last_close = float(bars[end].close)
    if side == "LONG":
        open_r = (last_close - entry) / risk
    else:
        open_r = (entry - last_close) / risk
    return "open", open_r


def _normalize_horizons(horizons: Iterable[Any] | None) -> tuple[int, ...]:
    values: list[int] = []
    for item in horizons or DEFAULT_HORIZONS:
        try:
            h = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= h <= 100 and h not in values:
            values.append(h)
    if not values:
        return DEFAULT_HORIZONS
    return tuple(sorted(values)[:6])


def _median_or_none(values: list[float]) -> float | None:
    clean = [float(v) for v in values if v is not None and np.isfinite(float(v))]
    if not clean:
        return None
    return float(np.median(clean))


# ==================== ЗОНЫ ЛОВУШКИ ====================


@dataclass
class _TrapZone:
    side: str
    price_low: float
    price_high: float
    start_index: int
    anchor_index: int
    source: str  # "build" | "absorption"
    regime_keys: tuple[str, ...]
    mitigated_at: int | None = None
    retest_at: int | None = None


def _zone_source(regime_key: str) -> str:
    return "build" if regime_key in ("LONG_BUILD", "SHORT_BUILD") else "absorption"


def _group_trap_zones(levels: list[Any], bars: list[CandleBar], params: Any) -> list[_TrapZone]:
    """Группирует перекрывающиеся/соседние уровни ловушек в зоны.

    Митигированные уровни НЕ отбрасываются: зона оценивается на истории
    целиком (иначе возникает ошибка выжившего).
    """
    merge_window = max(3, int(getattr(params, "multi_bar_window", 4)) * 2)
    ordered = sorted(levels, key=lambda lvl: (int(lvl.start_index), float(lvl.price_low)))
    zones: list[_TrapZone] = []
    for level in ordered:
        side = str(level.side)
        source = _zone_source(str(level.regime_key))
        low = float(level.price_low)
        high = float(level.price_high)
        if high < low:
            low, high = high, low
        last = zones[-1] if zones else None
        if (
            last is not None
            and last.side == side
            and last.source == source
            and low <= last.price_high + 1e-12
            and high >= last.price_low - 1e-12
            and int(level.start_index) - last.anchor_index <= merge_window
        ):
            last.price_low = min(last.price_low, low)
            last.price_high = max(last.price_high, high)
            last.anchor_index = max(last.anchor_index, int(level.start_index))
            last.regime_keys = last.regime_keys + (str(level.regime_key),)
            continue
        zones.append(
            _TrapZone(
                side=side,
                price_low=low,
                price_high=high,
                start_index=int(level.start_index),
                anchor_index=int(level.start_index),
                source=source,
                regime_keys=(str(level.regime_key),),
            )
        )
    _annotate_zones(zones, bars)
    return zones


def _annotate_zones(zones: list[_TrapZone], bars: list[CandleBar]) -> None:
    """Считает митигацию зоны (по close) и первый ретест до митигации."""
    total = len(bars)
    closed_positions = [idx for idx, bar in enumerate(bars) if not bar.is_live]
    if not closed_positions:
        return
    closed_last = closed_positions[-1]
    closes = np.array([float(bar.close) for bar in bars], dtype=np.float64)
    eps = 1e-12
    for zone in zones:
        anchor = zone.anchor_index
        if anchor >= total - 1:
            continue
        tail_end = closed_last + 1
        if tail_end <= anchor + 1:
            continue
        tail_close = closes[anchor + 1 : tail_end]
        if zone.side == "SUPPORT":
            hits = np.flatnonzero(tail_close < zone.price_low - eps)
        else:
            hits = np.flatnonzero(tail_close > zone.price_high + eps)
        zone.mitigated_at = int(anchor + 1 + hits[0]) if hits.size else None
        stop = zone.mitigated_at if zone.mitigated_at is not None else tail_end
        zone.retest_at = _find_retest(zone, bars, anchor + 1, stop)


def _find_retest(zone: _TrapZone, bars: list[CandleBar], start: int, stop_exclusive: int) -> int | None:
    """Первый возврат цены в диапазон ещё немитигированной зоны (защита зоны)."""
    upper = min(stop_exclusive, len(bars))
    for idx in range(max(0, start), upper):
        bar = bars[idx]
        if bar.is_live:
            break
        touched = float(bar.low) <= zone.price_high + 1e-12 and float(bar.high) >= zone.price_low - 1e-12
        if not touched:
            continue
        if zone.side == "SUPPORT":
            if float(bar.close) >= zone.price_low - 1e-12:
                return idx
        else:
            if float(bar.close) <= zone.price_high + 1e-12:
                return idx
    return None


# ==================== АГРЕГАЦИЯ ====================


@dataclass
class _Group:
    section: str
    key: str
    label: str
    side: str
    setups: list[tuple[int, str, str | None]]


def _get_group(
    groups: dict[str, _Group], section: str, key: str, label: str, side: str
) -> _Group:
    group = groups.get(key)
    if group is None:
        group = _Group(section=section, key=key, label=label, side=side, setups=[])
        groups[key] = group
    return group


def _evaluate_entries(
    bars: list[CandleBar],
    setups: list[tuple[int, str, str | None]],
    horizons: tuple[int, ...],
    *,
    key: str,
    label: str | None = None,
) -> list[SetupEntry]:
    """Считает исходы по каждому сетапу группы (MFE/MAE/Close и R:R)."""
    max_horizon = max(horizons)
    total = len(bars)
    entries: list[SetupEntry] = []
    for pos, side, subtype in setups:
        if pos < 0 or pos >= total:
            continue
        anchor = bars[pos]
        if anchor.close is None or float(anchor.close) <= 0:
            continue
        entry_price = float(anchor.close)
        outcomes: dict[int, tuple[float | None, float | None, float | None]] = {}
        for horizon in horizons:
            if pos + horizon >= total:
                continue
            window = bars[pos + 1 : pos + horizon + 1]
            if len(window) < horizon or any(bar.is_live for bar in window):
                continue
            tri = trade_extremes(
                entry_price,
                side,
                max(float(bar.high) for bar in window),
                min(float(bar.low) for bar in window),
                float(window[-1].close),
            )
            if tri is not None:
                outcomes[horizon] = tri
        rr_values: dict[float, tuple[str, float] | None] = {}
        for target in RR_TARGETS:
            rr_values[target] = evaluate_rr(bars, pos, side, target, max_horizon)
        rr15 = rr_values.get(1.5)
        rr20 = rr_values.get(2.0)
        anchor_ms = int(anchor.open_time_ms)
        setup_id = f"{key}:{anchor_ms}:{side}" + (f":{subtype}" if subtype else "")
        entries.append(
            SetupEntry(
                setup_id=setup_id,
                kind=key,
                label=label or key,
                direction=side,
                anchor_time_ms=anchor_ms,
                entry_price=entry_price,
                atr14=(float(anchor.atr14) if anchor.atr14 is not None else None),
                subtype=subtype,
                outcomes=outcomes,
                rr15_outcome=rr15[0] if rr15 is not None else None,
                rr15_r=(float(rr15[1]) if rr15 is not None else None),
                rr20_outcome=rr20[0] if rr20 is not None else None,
                rr20_r=(float(rr20[1]) if rr20 is not None else None),
            )
        )
    return entries


def _rr_metric(entries: list[SetupEntry], target: float) -> RrMetric:
    """Hit TP% и Expectancy (R) по исходам фиксированного R:R."""
    tp = sl = open_count = 0
    open_rs: list[float] = []
    for entry in entries:
        outcome = entry.rr15_outcome if target == 1.5 else entry.rr20_outcome
        r_value = entry.rr15_r if target == 1.5 else entry.rr20_r
        if outcome is None:
            continue
        if outcome == "tp":
            tp += 1
        elif outcome == "sl":
            sl += 1
        else:
            open_count += 1
            if r_value is not None and np.isfinite(r_value):
                open_rs.append(float(r_value))
    n = tp + sl + open_count
    if n == 0:
        return RrMetric(rr=float(target))
    hit_tp_pct = tp / n * 100.0
    mean_open_r = float(np.mean(open_rs)) if open_rs else 0.0
    expectancy = (
        (tp / n) * float(target) - (sl / n) * 1.0 + (open_count / n) * mean_open_r
    )
    return RrMetric(
        rr=float(target),
        n=n,
        tp=tp,
        sl=sl,
        open=open_count,
        hit_tp_pct=hit_tp_pct,
        expectancy_r=expectancy,
    )


def _aggregate_group(
    bars: list[CandleBar], group: _Group, horizons: tuple[int, ...]
) -> tuple[SetupStatRow, list[SetupEntry]]:
    """Строка статистики + детальные записи по каждому сетапу группы."""
    entries = _evaluate_entries(
        bars, group.setups, horizons, key=group.key, label=group.label
    )
    horizon_rows: list[OutcomeHorizonRow] = []
    for horizon in horizons:
        mfe: list[float] = []
        mae: list[float] = []
        closes: list[float] = []
        for entry in entries:
            tri = entry.outcomes.get(horizon)
            if tri is None:
                continue
            if tri[0] is not None:
                mfe.append(float(tri[0]))
            if tri[1] is not None:
                mae.append(float(tri[1]))
            if tri[2] is not None:
                closes.append(float(tri[2]))
        horizon_rows.append(
            OutcomeHorizonRow(
                horizon=int(horizon),
                n=len(mfe),
                mfe_pct=_median_or_none(mfe),
                mae_pct=_median_or_none(mae),
                close_pct=_median_or_none(closes),
            )
        )
    rr_metrics = [_rr_metric(entries, target) for target in RR_TARGETS]
    row = SetupStatRow(
        section=group.section,
        key=group.key,
        label=group.label,
        side=group.side,
        count=len(group.setups),
        horizons=horizon_rows,
        rr=rr_metrics,
        low_sample=len(group.setups) < MIN_SAMPLE,
    )
    return row, entries


_SECTION_ORDER: dict[str, int] = {
    "regime": 0,
    "absorption": 1,
    "trap_formation": 2,
    "trap_retest": 3,
    "multi_bar": 4,
    "multi_subtype": 5,
}
_REGIME_KEY_ORDER: dict[str, int] = {
    "regime_LONG_BUILD": 0,
    "regime_LONG_CLOSE": 1,
    "regime_SHORT_BUILD": 2,
    "regime_SHORT_CLOSE": 3,
    "absorption_SHORT_TRAP": 4,
    "absorption_LONG_TRAP": 5,
}


def _row_sort_key(row: SetupStatRow) -> tuple[Any, ...]:
    rank = _SECTION_ORDER.get(row.section, 99)
    if row.section == "multi_subtype":
        parts = row.key.split("_")
        subtype = parts[1] if len(parts) > 1 else ""
        mode = parts[2] if len(parts) > 2 else ""
        slice_part = "_".join(parts[3:]) if len(parts) > 3 else ""
        if slice_part == "":
            slice_rank = 0
        elif slice_part == "spot_confirmed":
            slice_rank = 1
        elif slice_part == "spot_divergent":
            slice_rank = 2
        else:
            slice_rank = 3
        return (
            rank,
            _SUBTYPE_ORDER.index(subtype) if subtype in _SUBTYPE_ORDER else 9,
            0 if mode == "trend" else 1,
            slice_rank,
            row.key,
        )
    return (rank, _REGIME_KEY_ORDER.get(row.key, 50), 0, 0, row.key)


def _spot_confirms_zone(
    bar_list: list[CandleBar], zone: Any, side: str
) -> bool | None:
    """Подтверждает ли спот направление набора внутри зоны (большинство баров).

    Возвращает ``True`` — спот подтверждён, ``False`` — дивергенция/слабый спот,
    ``None`` — в зоне нет спотовых данных (срез не строится).
    """
    start = max(0, int(getattr(zone, "start_index", 0)))
    end = min(len(bar_list) - 1, int(getattr(zone, "end_index", -1)))
    if start > end:
        return None
    votes = 0
    total = 0
    for index in range(start, end + 1):
        bar = bar_list[index]
        value = bar.spot_delta
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(number) or number == 0.0:
            continue
        total += 1
        if (side == "LONG" and number > 0) or (side == "SHORT" and number < 0):
            votes += 1
    if total == 0:
        return None
    return votes > total / 2.0


def compute_setup_stats(
    bars: list[CandleBar],
    params: Any = None,
    horizons: Iterable[Any] | None = None,
) -> SetupStats:
    """Полная статистика сетапов по всей накопленной истории (только бары с OI)."""
    from app.services.oi_regime.engine import (  # локальный импорт: разрыв цикла
        multi_bar_zones_all,
        trap_level_candidates,
    )

    bar_list = [bar for bar in bars if bar is not None]
    horizons_clean = _normalize_horizons(
        horizons
        if horizons is not None
        else getattr(params, "outcome_horizons", None)
    )
    stats = SetupStats(generated_bars=len(bar_list))
    oi_timestamps = [
        int(bar.open_time_ms) for bar in bar_list if not bar.is_live and bar.has_oi
    ]
    stats.oi_bars = len(oi_timestamps)
    if oi_timestamps:
        stats.first_oi_ts_ms = min(oi_timestamps)
        stats.last_oi_ts_ms = max(oi_timestamps)

    groups: dict[str, _Group] = {}

    # ---- 1. Режимы и поглощение ----
    for key in ("LONG_BUILD", "LONG_CLOSE", "SHORT_BUILD", "SHORT_CLOSE"):
        side = REGIME_SIDE[key]
        _get_group(
            groups,
            "regime",
            f"regime_{key}",
            f"{REGIME_LABELS[key]} ({side})",
            side,
        )
    for key in ("SHORT_TRAP", "LONG_TRAP"):
        side = ABSORPTION_SIDE[key]
        _get_group(
            groups,
            "absorption",
            f"absorption_{key}",
            f"{ABSORPTION_LABELS[key]} ({side})",
            side,
        )

    for pos, bar in enumerate(bar_list):
        if not _valid_anchor(bar):
            continue
        if bar.is_anomaly and bar.regime_key in REGIME_SIDE:
            side = REGIME_SIDE[bar.regime_key]
            group = groups[f"regime_{bar.regime_key}"]
            group.setups.append((pos, side, None))
        if bar.is_absorption and bar.absorption_side in ABSORPTION_SIDE:
            side = ABSORPTION_SIDE[bar.absorption_side]
            group = groups[f"absorption_{bar.absorption_side}"]
            group.setups.append((pos, side, None))

    # ---- 2. Зоны ловушек: формирование (все зоны) и ретест ----
    if params is not None:
        levels = trap_level_candidates(bar_list, params)
        zones = _group_trap_zones(levels, bar_list, params) if levels else []
        for zone in zones:
            direction = SIDE_BY_TRAP_SIDE[zone.side]
            side_label = "поддержка" if zone.side == "SUPPORT" else "сопротивление"
            src_label = "набор" if zone.source == "build" else "поглощение"
            key = f"trap_form_{zone.source}_{zone.side.lower()}"
            label = f"Формирование: {src_label} · {side_label} ({direction})"
            group = _get_group(groups, "trap_formation", key, label, direction)
            anchor = int(zone.anchor_index)
            if 0 <= anchor < len(bar_list) and _valid_anchor(bar_list[anchor]):
                group.setups.append((anchor, direction, None))
            if zone.retest_at is not None:
                rpos = int(zone.retest_at)
                rkey = f"trap_retest_{zone.side.lower()}"
                rlabel = f"Ретест зоны: {side_label} ({direction})"
                rgroup = _get_group(groups, "trap_retest", rkey, rlabel, direction)
                if 0 <= rpos < len(bar_list) and _valid_anchor(bar_list[rpos]):
                    rgroup.setups.append((rpos, direction, None))

    # ---- 3-4. «М-бар +» в двух направлениях и подтипы ----
    if params is not None:
        mb_zones = multi_bar_zones_all(bar_list, params)
        trend_group = _get_group(
            groups,
            "multi_bar",
            "multi_trend",
            "М-бар + по направлению (продолжение: L+→LONG, S+→SHORT)",
            "MIXED",
        )
        reversal_group = _get_group(
            groups,
            "multi_bar",
            "multi_reversal",
            "М-бар + в разворот (ловушка: L+→SHORT, S+→LONG)",
            "MIXED",
        )
        spot_any = any(
            bar.spot_delta is not None for bar in bar_list if not bar.is_live
        )
        for zone in mb_zones:
            if zone.regime_key not in ("LONG_BUILD", "SHORT_BUILD"):
                continue
            pos = int(zone.end_index)
            if not (0 <= pos < len(bar_list)):
                continue
            anchor = bar_list[pos]
            if not _valid_anchor(anchor):
                continue
            base_side = "LONG" if zone.regime_key == "LONG_BUILD" else "SHORT"
            reversal_side = _opposite(base_side)
            subtype = zone.subtype
            trend_group.setups.append((pos, base_side, subtype))
            reversal_group.setups.append((pos, reversal_side, subtype))
            if subtype not in _SUBTYPE_ORDER:
                continue
            title = _SUBTYPE_TITLES[subtype]
            mode_defs = (
                ("trend", base_side, "по направлению"),
                ("reversal", reversal_side, "в разворот"),
            )
            for mode, side_dir, mode_label in mode_defs:
                key = f"subtype_{subtype}_{mode}"
                label = f"{title} ({subtype}) · {mode_label}"
                group = _get_group(groups, "multi_subtype", key, label, "MIXED")
                group.setups.append((pos, side_dir, subtype))
                if not spot_any:
                    continue
                confirmed = _spot_confirms_zone(bar_list, zone, side_dir)
                if confirmed is None:
                    continue
                slice_part = "spot_confirmed" if confirmed else "spot_divergent"
                slice_label = (
                    "спот подтверждён" if confirmed else "дивергенция спота"
                )
                skey = f"subtype_{subtype}_{mode}_{slice_part}"
                slabel = f"{label} · {slice_label}"
                sgroup = _get_group(groups, "multi_subtype", skey, slabel, "MIXED")
                sgroup.setups.append((pos, side_dir, subtype))

    rows: list[SetupStatRow] = []
    entries: list[SetupEntry] = []
    for group in groups.values():
        if not group.setups:
            continue
        row, group_entries = _aggregate_group(bar_list, group, horizons_clean)
        rows.append(row)
        entries.extend(group_entries)
    rows.sort(key=_row_sort_key)
    stats.rows = rows
    stats.entries = entries
    return stats
