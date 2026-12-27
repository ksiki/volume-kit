"""Тесты математики движка OI & Delta Regime (без Qt)."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from app.services.oi_regime.engine import (
    _classify_zone_subtype,
    _multi_bar_zones,
    _rolling_robust_z,
    _trap_levels,
)
from app.services.oi_regime.models import CandleBar, RegimeParams


def make_bar(
    index: int = 0,
    *,
    open_: float = 100.0,
    high: float = 102.0,
    low: float = 98.0,
    close: float = 101.0,
    z_doi: float | None = 0.0,
    z_fut: float | None = 0.0,
    is_anomaly: bool = False,
    regime_key: str | None = None,
    is_absorption: bool = False,
    absorption_side: str | None = None,
    multi_regime_key: str | None = None,
    has_oi: bool = True,
    is_live: bool = False,
    delta_oi_total: float | None = 100.0,
    delta_oi_pct: float | None = 0.1,
    fut_delta: float = 10.0,
) -> CandleBar:
    open_time = 1_700_000_000_000 + index * 3_600_000
    return CandleBar(
        open_time_ms=open_time,
        close_time_ms=open_time + 3_600_000 - 1,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume_base=1000.0,
        taker_buy_base=500.0,
        fut_delta=fut_delta,
        spot_available=False,
        spot_delta=None,
        delta_oi_total=delta_oi_total,
        is_live=is_live,
        live_start_estimated=False,
        is_warmup=False,
        has_oi=has_oi,
        z_doi=z_doi,
        z_fut_delta=z_fut,
        z_spot_delta=None,
        regime_key=regime_key,
        regime_label=regime_key,
        marker=None,
        color="#10B981" if regime_key else None,
        is_anomaly=is_anomaly,
        is_absorption=is_absorption,
        absorption_side=absorption_side,
        absorption_reason="тест" if is_absorption else None,
        spot_status="UNAVAILABLE",
        delta_oi_pct=delta_oi_pct,
        multi_regime_key=multi_regime_key,
    )


# ==================== ROBUST Z + MAD FLOOR ====================


def test_robust_z_plain_matches_manual_robust_z() -> None:
    series = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    z, warmup = _rolling_robust_z(series, window=4, shift=1, floor_frac=0.15)
    # Первые window значений — warmup (нет полного окна предыдущих баров).
    assert list(warmup[:4]) == [True, True, True, True]
    assert not bool(warmup.iloc[4])
    # Окно для i=4: [1,2,3,4], median=2.5, MAD=1.0, mean_abs=2.5
    # scale = max(1/0.6745, 0.15*2.5)=1.48258; z=(5-2.5)/1.48258
    expected = (5.0 - 2.5) / (1.0 / 0.6745)
    assert z.iloc[4] == pytest.approx(expected, rel=1e-6)


def test_robust_z_mad_floor_protects_flat_window() -> None:
    series = pd.Series([1.0] * 30 + [10.0])
    z_floor, _ = _rolling_robust_z(series, window=10, shift=1, floor_frac=0.15)
    # Окно из одинаковых единиц: MAD=0, mean(|x|)=1 -> scale=0.15
    assert z_floor.iloc[-1] == pytest.approx((10.0 - 1.0) / 0.15, rel=1e-6)

    z_legacy, _ = _rolling_robust_z(series, window=10, shift=1, floor_frac=0.0)
    # Без floor плоское окно деградирует в 0 (MAD=0 и MeanAD=0).
    assert z_legacy.iloc[-1] == pytest.approx(0.0)


def test_robust_z_short_series_is_all_warmup() -> None:
    series = pd.Series([1.0, 2.0, 3.0])
    z, warmup = _rolling_robust_z(series, window=10, shift=1)
    assert bool(warmup.all())
    assert all(math.isnan(v) for v in z)


# ==================== УРОВНИ ЛОВУШЕК ====================


def test_trap_levels_side_mapping_and_mitigation_filter() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        # Сильный набор лонгов -> поддержка (SUPPORT)
        make_bar(0, regime_key="LONG_BUILD", is_anomaly=True, z_doi=3.5, z_fut=1.0),
        # Сильный набор шортов -> сопротивление (RESISTANCE)
        make_bar(1, regime_key="SHORT_BUILD", is_anomaly=True, z_doi=-3.2, z_fut=-1.0),
        # Поглощение LONG_TRAP с подтверждением OI (is_anomaly) -> сопротивление
        make_bar(
            2,
            is_absorption=True,
            is_anomaly=True,
            absorption_side="LONG_TRAP",
            z_doi=-3.0,
            z_fut=-3.0,
            regime_key=None,
        ),
        # Поглощение SHORT_TRAP с подтверждением OI (is_anomaly) -> поддержка
        make_bar(
            3,
            is_absorption=True,
            is_anomaly=True,
            absorption_side="SHORT_TRAP",
            z_doi=3.0,
            z_fut=3.0,
            regime_key=None,
        ),
        # Слабый бар — уровня не создаёт
        make_bar(4, regime_key="LONG_BUILD", is_anomaly=False, z_doi=0.5, z_fut=0.2),
    ]
    levels = _trap_levels(bars, params)
    by_index = {level.start_index: level for level in levels}
    assert by_index[0].side == "SUPPORT"
    assert by_index[1].side == "RESISTANCE"
    assert by_index[2].side == "RESISTANCE"
    assert by_index[3].side == "SUPPORT"
    assert 4 not in by_index
    assert by_index[2].regime_key == "ABSORPTION_RESISTANCE"
    assert by_index[3].regime_key == "ABSORPTION_SUPPORT"
    assert by_index[2].absorption_kind == "single"
    assert by_index[3].absorption_kind == "single"
    assert by_index[0].absorption_kind is None


def test_trap_levels_drops_mitigated_levels() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(0, regime_key="LONG_BUILD", is_anomaly=True, z_doi=4.0, low=98.0),
        # Закрытие ниже low снимает уровень поддержки (митигирован)
        make_bar(1, open_=98.0, high=98.5, low=90.0, close=91.0),
    ]
    assert _trap_levels(bars, params) == []


def test_trap_levels_keeps_recent_active_limit() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(i, regime_key="LONG_BUILD", is_anomaly=True, z_doi=3.0 + i * 0.1)
        for i in range(12)
    ]
    levels = _trap_levels(bars, params)
    assert len(levels) <= 8
    assert levels[-1].start_index == 11


# ==================== ПОДТИПЫ MULTI-BAR ЗОН ====================


def test_zone_subtype_flat_initiative_climax_and_none() -> None:
    params = RegimeParams()
    flat_segment = [make_bar(i) for i in range(4)]
    assert _classify_zone_subtype(flat_segment, "LONG_BUILD", params) == "flat"

    initiative = [make_bar(i) for i in range(4)]
    initiative[0] = make_bar(0, regime_key="LONG_BUILD", is_anomaly=True)
    assert _classify_zone_subtype(initiative, "LONG_BUILD", params) == "initiative"

    climax = [make_bar(i) for i in range(4)]
    climax[-1] = make_bar(3, regime_key="LONG_BUILD", is_anomaly=True)
    assert _classify_zone_subtype(climax, "LONG_BUILD", params) == "climax"

    # Зоны закрытия подтипа не имеют
    assert _classify_zone_subtype(climax, "LONG_CLOSE", params) is None
    assert _classify_zone_subtype(climax, "SHORT_CLOSE", params) is None
    # Пустой сегмент/неизвестный ключ
    assert _classify_zone_subtype([], "LONG_BUILD", params) is None


def test_multi_bar_zones_assigns_subtype_and_none_for_close() -> None:
    params = RegimeParams(multi_bar_window=4)
    build_bars = [make_bar(i, multi_regime_key="LONG_BUILD") for i in range(4)]
    zones = _multi_bar_zones(build_bars, 0, params)
    assert len(zones) == 1
    assert zones[0].regime_key == "LONG_BUILD"
    assert zones[0].subtype == "flat"

    close_bars = [make_bar(i, multi_regime_key="LONG_CLOSE") for i in range(4)]
    close_zones = _multi_bar_zones(close_bars, 0, params)
    assert len(close_zones) == 1
    assert close_zones[0].regime_key == "LONG_CLOSE"
    assert close_zones[0].subtype is None
