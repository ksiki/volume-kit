"""Регресс-тесты исправлений OI & Delta Regime (геометрия ловушек, v2, спот, фильтры)."""

from __future__ import annotations

import csv

import pandas as pd
import pytest

from app.services.oi_regime.archive import AnalyticsCache, analyze_archive
from app.services.oi_regime.engine import (
    _absorption,
    _absorption_activity_ok,
    _absorption_v2,
    _pair_activity_ok,
    trap_level_candidates,
)
from app.services.oi_regime.fetcher import AlignedRegimeData
from app.services.oi_regime.models import (
    SPOT_STATUS_DIV,
    SPOT_STATUS_NEUTRAL,
    SPOT_STATUS_SYNC,
    CandleBar,
    RegimeParams,
    SetupEntry,
)
from app.services.oi_regime.setups import (
    _group_trap_zones,
    compute_setup_stats,
)
from app.tools.oi_regime.stats_dialog import CSV_FIELDS, export_entries_csv

_STEP_MS = 3_600_000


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
    absorption_kind: str | None = None,
    is_standalone_absorption: bool = False,
    spot_delta: float | None = None,
    spot_status: str = "UNAVAILABLE",
    multi_regime_key: str | None = None,
    atr14: float | None = 1.0,
    is_live: bool = False,
) -> CandleBar:
    open_time = 1_700_000_000_000 + index * _STEP_MS
    return CandleBar(
        open_time_ms=open_time,
        close_time_ms=open_time + _STEP_MS - 1,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume_base=1000.0,
        taker_buy_base=500.0,
        fut_delta=10.0,
        spot_available=spot_delta is not None,
        spot_delta=spot_delta,
        delta_oi_total=100.0,
        is_live=is_live,
        live_start_estimated=False,
        is_warmup=False,
        has_oi=True,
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
        spot_status=spot_status,
        delta_oi_pct=0.1,
        is_standalone_absorption=is_standalone_absorption,
        absorption_kind=absorption_kind,
        multi_regime_key=multi_regime_key,
        atr14=atr14,
    )


# ==================== 1. ГЕОМЕТРИЯ / МИТИГАЦИЯ / РЕТЕСТ ====================


def test_trap_level_geometry_b_absorption_support_boundary() -> None:
    """Погл. поддержка с длинной нижней тенью: зона [low, high], линия = low."""
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            open_=100.0,
            high=101.0,
            low=90.0,
            close=100.5,
            z_doi=3.0,
            z_fut=3.0,
            is_anomaly=True,
            is_absorption=True,
            absorption_side="SHORT_TRAP",
            absorption_kind="single",
        ),
        # Закрытие ниже тела, но ВЫШЕ защитной границы low=90 — не снимает уровень
        make_bar(1, open_=100.0, high=100.5, low=91.0, close=91.5),
        # Закрытие строго ниже low зоны — снимает уровень
        make_bar(2, open_=91.5, high=92.0, low=89.0, close=89.5),
        make_bar(3, open_=89.5, high=90.5, low=89.0, close=90.0),
    ]
    levels = trap_level_candidates(bars, params)
    assert len(levels) == 1
    level = levels[0]
    assert level.side == "SUPPORT"
    assert level.regime_key == "ABSORPTION_SUPPORT"
    assert level.absorption_kind == "single"
    # Геометрия B: полный диапазон свечи, линия = защитная граница (low для поддержки)
    assert level.price_low == pytest.approx(90.0)
    assert level.price_high == pytest.approx(101.0)
    assert level.price_mid == pytest.approx(90.0)
    assert level.price_low <= level.price_mid <= level.price_high
    # Митигация строго по защитной границе (close 89.5 < 90)
    assert level.is_mitigated is True
    assert level.mitigated_at_index == 2


def test_trap_level_geometry_b_resistance_boundary() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            open_=100.0,
            high=110.0,
            low=99.0,
            close=100.5,
            z_doi=-3.0,
            z_fut=-3.0,
            is_anomaly=True,
            is_absorption=True,
            absorption_side="LONG_TRAP",
            absorption_kind="single",
        ),
        make_bar(1, open_=100.5, high=108.5, low=100.0, close=108.0),
        make_bar(2, open_=108.0, high=111.0, low=107.5, close=110.5),
        make_bar(3, open_=110.5, high=111.0, low=110.0, close=110.2),
    ]
    levels = trap_level_candidates(bars, params)
    assert len(levels) == 1
    level = levels[0]
    assert level.side == "RESISTANCE"
    assert level.price_low == pytest.approx(99.0)
    assert level.price_high == pytest.approx(110.0)
    assert level.price_mid == pytest.approx(110.0)
    assert level.is_mitigated is True
    assert level.mitigated_at_index == 2


def test_single_zone_mitigation_matches_engine_and_stats() -> None:
    """Для одиночной зоны (merged_count == 1) митигация графика и статистики совпадает."""
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.0,
            z_fut=2.0,
            low=98.0,
            high=102.0,
            close=101.0,
        ),
        # Закрытие ниже low зоны поддержки — снимает и уровень, и зону статистики
        make_bar(1, open_=101.0, high=101.5, low=96.0, close=97.0),
        make_bar(2, open_=97.0, high=98.0, low=96.5, close=97.5),
    ]
    levels = trap_level_candidates(bars, params)
    assert len(levels) == 1 and levels[0].is_mitigated is True
    zones = _group_trap_zones(levels, bars, params)
    assert len(zones) == 1
    assert zones[0].merged_count == 1
    assert zones[0].price_low == pytest.approx(levels[0].price_low)
    assert zones[0].price_high == pytest.approx(levels[0].price_high)
    assert zones[0].line_price == pytest.approx(levels[0].price_mid)
    assert zones[0].mitigated_at == levels[0].mitigated_at_index == 1


def test_merged_zone_mitigation_uses_external_protection_boundary() -> None:
    """Объединённая зона митигируется по внешней границе min(price_low) для SUPPORT."""
    params = RegimeParams(trap_level_min_z=2.5, multi_bar_window=4)
    bars = [
        make_bar(
            0,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.0,
            z_fut=2.0,
            low=95.0,
            high=100.0,
            close=98.0,
        ),
        make_bar(1, open_=98.0, high=99.0, low=96.0, close=98.5),
        make_bar(
            2,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.2,
            z_fut=2.0,
            low=90.0,
            high=96.0,
            close=92.0,
        ),
        # Закрытие ниже 95 (граница первого уровня), но выше 90 (внешняя граница зоны)
        make_bar(3, open_=92.0, high=93.0, low=91.0, close=92.5),
        make_bar(4, open_=92.5, high=93.5, low=92.0, close=93.0),
    ]
    levels = trap_level_candidates(bars, params)
    assert len(levels) == 2
    by_index = {lvl.start_index: lvl for lvl in levels}
    assert by_index[0].is_mitigated is True
    assert by_index[2].is_mitigated is False

    zones = _group_trap_zones(levels, bars, params)
    assert len(zones) == 1
    zone = zones[0]
    assert zone.merged_count == 2
    assert zone.price_low == pytest.approx(90.0)
    assert zone.price_high == pytest.approx(100.0)
    assert zone.line_price == pytest.approx(90.0)
    # Внешняя защитная граница 90 не пробита закрытием 92.5 — зона не митигирована
    assert zone.mitigated_at is None

    stats = compute_setup_stats(bars, params, horizons=(1,))
    form = [e for e in stats.entries if e.kind == "trap_form_build_support"]
    assert len(form) == 1
    entry = form[0]
    assert entry.merged_count == 2
    assert entry.zone_low == pytest.approx(90.0)
    assert entry.zone_high == pytest.approx(100.0)
    assert entry.line_price == pytest.approx(90.0)
    assert entry.absorption_kind is None


def test_retest_requires_departure_no_instant_false_retest() -> None:
    """Касание зоны на баре anchor+1 без отхода — не ретест; ретест после отхода."""
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.0,
            z_fut=2.0,
            open_=100.0,
            high=102.0,
            low=98.0,
            close=101.0,
        ),
        # Продолжает находиться внутри зоны [98,102] — это НЕ ретест
        make_bar(1, open_=100.0, high=101.5, low=99.0, close=100.5),
        make_bar(2, open_=100.5, high=102.0, low=100.0, close=101.8),
        # Отход: закрытие выше зоны
        make_bar(3, open_=102.0, high=106.0, low=102.0, close=105.0),
        # Возврат к зоне после отхода — ретест
        make_bar(4, open_=104.0, high=105.0, low=101.0, close=102.5),
        make_bar(5, open_=102.5, high=103.5, low=102.0, close=103.0),
    ]
    stats = compute_setup_stats(bars, params, horizons=(1,))
    retests = [e for e in stats.entries if e.kind == "trap_retest_support"]
    assert len(retests) == 1
    retest_times = {entry.anchor_time_ms for entry in retests}
    assert bars[4].open_time_ms in retest_times
    assert bars[1].open_time_ms not in retest_times


def test_retest_departure_allows_non_touching_bar() -> None:
    """Отход засчитывается и баром, который вообще не касается диапазона зоны."""
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.0,
            z_fut=2.0,
            open_=100.0,
            high=102.0,
            low=98.0,
            close=101.0,
        ),
        # Гэп вверх: бар вне зоны (low=103 > 102) — отход
        make_bar(1, open_=105.0, high=106.0, low=103.0, close=105.0),
        # Возврат к зоне — ретест
        make_bar(2, open_=104.0, high=105.0, low=101.0, close=102.5),
        make_bar(3, open_=102.5, high=103.5, low=102.0, close=103.0),
    ]
    stats = compute_setup_stats(bars, params, horizons=(1,))
    retests = [e for e in stats.entries if e.kind == "trap_retest_support"]
    assert len(retests) == 1
    assert retests[0].anchor_time_ms == bars[2].open_time_ms


# ==================== 2. STANDALONE / 2-БАРНЫЕ v2 ====================


def test_standalone_absorption_creates_no_trap_level() -> None:
    """«Поглощение без OI» не создаёт уровень «Погл.» и зону статистики."""
    params = RegimeParams(trap_level_min_z=2.5)
    bars = [
        make_bar(
            0,
            open_=100.0,
            high=101.0,
            low=90.0,
            close=100.5,
            z_doi=0.0,
            z_fut=4.0,
            is_anomaly=False,
            is_absorption=True,
            is_standalone_absorption=True,
            absorption_side="SHORT_TRAP",
            absorption_kind="single",
        ),
        make_bar(1, open_=100.5, high=101.0, low=99.0, close=100.0),
    ]
    assert trap_level_candidates(bars, params) == []
    stats = compute_setup_stats(bars, params, horizons=(1,))
    assert stats.rows_for("trap_formation") == []


def test_two_bar_absorption_requires_oi_and_records_kind() -> None:
    """2-барный v2 уровень создаётся только при подтверждении OI (is_anomaly)."""
    params = RegimeParams(trap_level_min_z=2.5, absorption_mode="v2")
    base = dict(
        open_=97.0,
        high=101.0,
        low=95.0,
        close=100.0,
        z_doi=3.0,
        z_fut=3.0,
        is_anomaly=True,
        is_absorption=True,
        absorption_side="SHORT_TRAP",
    )
    bars_confirmed = [
        make_bar(0, absorption_kind="two_bar", **base),
        make_bar(1, open_=100.0, high=101.0, low=99.0, close=100.0),
    ]
    levels = trap_level_candidates(bars_confirmed, params)
    assert len(levels) == 1
    assert levels[0].absorption_kind == "two_bar"
    assert levels[0].regime_key == "ABSORPTION_SUPPORT"

    # Тот же бар, но без подтверждения OI (standalone) — уровня нет
    bars_standalone = [
        make_bar(
            0,
            absorption_kind="two_bar",
            **{
                **base,
                "z_doi": 0.0,
                "is_anomaly": False,
                "is_standalone_absorption": True,
            },
        ),
        make_bar(1, open_=100.0, high=101.0, low=99.0, close=100.0),
    ]
    assert trap_level_candidates(bars_standalone, params) == []


# ==================== 3. ФИЛЬТР АКТИВНОСТИ v2 (AND + ПАРА) ====================


def test_absorption_activity_ok_is_and() -> None:
    params = RegimeParams(threshold_oi=2.0)
    # Только объём — недостаточно (раньше OR пропускал)
    assert _absorption_activity_ok(0.1, 2.0, params) is False
    # Только |z_doi| — недостаточно
    assert _absorption_activity_ok(1.5, 0.5, params) is False
    # Оба условия выполнены
    assert _absorption_activity_ok(1.0, 0.8, params) is True


def test_pair_activity_uses_max_over_both_bars() -> None:
    params = RegimeParams(threshold_oi=2.0)
    # Всплеск был на первом баре пары — пара активна
    assert _pair_activity_ok(0.0, 1.2, 0.5, 1.1, params) is True
    # Нет ни z, ни объёма по паре
    assert _pair_activity_ok(0.0, 0.0, 1.5, 1.5, params) is False


def test_absorption_v2_two_bar_branch_uses_pair_activity_and_kind() -> None:
    params = RegimeParams(absorption_mode="v2")
    args = dict(
        bar_open=99.0,
        bar_close=99.5,
        bar_high=99.7,
        bar_low=98.8,
        z_fut=0.2,
        z_doi=0.0,
        range_atr=0.4,
        atr14=1.0,
        regime_key="SHORT_CLOSE",
        params=params,
        vol_ratio=0.5,
        is_live=False,
        prev_open=100.0,
        prev_close=99.0,
        prev_live=False,
        delta2=5.0,
        z_delta2=2.0,
        prev_z_fut=2.0,
        prev_z_doi=1.5,
        prev_vol_ratio=1.2,
    )
    is_abs, side, _reason, kind = _absorption_v2(**args)
    assert is_abs is True
    assert side == "LONG_TRAP"
    assert kind == "two_bar"

    # Если у пары нет подтверждения |z_doi|, 2-барная ветка не срабатывает
    args_weak = dict(args)
    args_weak["prev_z_doi"] = 0.0
    is_abs2, _side2, _reason2, kind2 = _absorption_v2(**args_weak)
    assert is_abs2 is False
    assert kind2 is None


def test_absorption_v1_returns_single_kind() -> None:
    params = RegimeParams()
    is_abs, side, _reason, kind = _absorption(
        100.0, 100.5, 101.0, 99.5, -3.0, 0.5, None, params
    )
    assert is_abs is True and side == "SHORT_TRAP" and kind == "single"


# ==================== 4. НИЧЬИ / НЕЙТРАЛЬНЫЙ СПОТ В «ПОДТИПЫ» ====================


def _append_zone(
    bars: list[CandleBar],
    subtype: str,
    spot_specs: list[tuple[float | None, str]],
) -> None:
    """Добавляет зону из 4 ключевых баров вместе с 4 барами-префиксами.

    Первые ``k - 1 = 3`` бара окна мульти-режима попадают в начало зоны
    (``window_start = index - k + 1``), поэтому префиксные бары входят в
    сегмент классификации подтипа: для ``initiative`` экстремальный бар ставим
    на второй префиксный бар (``F - 3``), для ``climax`` — на последний ключевой.
    """
    base = len(bars)
    for offset in range(4):
        index = base + offset
        anomaly = subtype == "initiative" and offset == 1
        bars.append(
            make_bar(
                index,
                z_doi=3.0 if anomaly else 0.0,
                z_fut=2.0 if anomaly else 0.0,
                is_anomaly=anomaly,
                regime_key="LONG_BUILD" if anomaly else None,
                multi_regime_key=None,
                spot_status="UNAVAILABLE",
            )
        )
    zone_start = base + 4
    for offset in range(4):
        index = zone_start + offset
        spot_delta, spot_status = spot_specs[offset]
        anomaly = subtype == "climax" and offset == 3
        bars.append(
            make_bar(
                index,
                open_=100.0,
                high=102.0,
                low=98.0,
                close=101.0,
                z_doi=3.0 if anomaly else 0.0,
                z_fut=2.0 if anomaly else 0.0,
                is_anomaly=anomaly,
                regime_key="LONG_BUILD" if anomaly else None,
                spot_delta=spot_delta,
                spot_status=spot_status,
                multi_regime_key="LONG_BUILD",
                atr14=1.0,
            )
        )


def _build_subtype_bars() -> list[CandleBar]:
    bars: list[CandleBar] = []
    specs = {
        "plus": [(5.0, SPOT_STATUS_SYNC)] * 4,
        "minus": [(-5.0, SPOT_STATUS_DIV)] * 4,
        "tie": [
            (5.0, SPOT_STATUS_SYNC),
            (-5.0, SPOT_STATUS_DIV),
            (5.0, SPOT_STATUS_SYNC),
            (-5.0, SPOT_STATUS_DIV),
        ],
        "weak": [(5.0, SPOT_STATUS_NEUTRAL)] * 4,
    }
    # Префикс до первой зоны (4 бара-разрыва)
    for _ in range(4):
        bars.append(
            make_bar(len(bars), multi_regime_key=None, spot_status="UNAVAILABLE")
        )
    for subtype in ("flat", "initiative", "climax"):
        for name in ("plus", "minus", "tie", "weak"):
            _append_zone(bars, subtype, specs[name])
    for _ in range(3):
        bars.append(
            make_bar(len(bars), multi_regime_key=None, spot_status="UNAVAILABLE")
        )
    return bars


def test_subtype_spot_slices_mirror_for_all_subtypes_with_neutral() -> None:
    params = RegimeParams(multi_bar_window=4)
    bars = _build_subtype_bars()
    stats = compute_setup_stats(bars, params, horizons=(1,))
    rows = stats.rows_for("multi_subtype")

    def count(label_suffix: str, subtype: str, mode: str) -> int:
        titles = {
            "flat": "Ровный набор",
            "initiative": "Инициатива",
            "climax": "Кульминация",
        }
        mode_text = "по направлению" if mode == "trend" else "в разворот"
        target = f"{titles[subtype]} ({subtype}) · {mode_text} · {label_suffix}"
        for row in rows:
            if row.label == target:
                return row.count
        return 0

    for subtype in ("flat", "initiative", "climax"):
        assert count("спот подтверждён", subtype, "trend") == 1
        assert count("дивергенция спота", subtype, "trend") == 1
        assert count("нейтральный спот", subtype, "trend") == 2
        assert count("спот подтверждён", subtype, "reversal") == 1
        assert count("дивергенция спота", subtype, "reversal") == 1
        assert count("нейтральный спот", subtype, "reversal") == 2
        # Обязательный инвариант зеркальности
        assert count("спот подтверждён", subtype, "trend") == count(
            "дивергенция спота", subtype, "reversal"
        )
        assert count("спот подтверждён", subtype, "reversal") == count(
            "дивергенция спота", subtype, "trend"
        )
        assert count("нейтральный спот", subtype, "trend") == count(
            "нейтральный спот", subtype, "reversal"
        )
    # Ничьи и слабый спот не должны попадать в «дивергенцию спота»
    for row in rows:
        if "· нейтральный спот" in row.label:
            assert row.count == 2


# ==================== 5. UI-ФИЛЬТРЫ В СТАТИСТИКЕ / CSV ====================


def _filter_bars() -> list[CandleBar]:
    return [
        # Сильный набор с подтверждённым спотом
        make_bar(
            0,
            regime_key="LONG_BUILD",
            is_anomaly=True,
            z_doi=4.0,
            z_fut=2.0,
            spot_delta=5.0,
            spot_status=SPOT_STATUS_SYNC,
        ),
        # Закрытие лонгов со слабым спотом
        make_bar(
            1,
            regime_key="LONG_CLOSE",
            is_anomaly=True,
            z_doi=-4.0,
            z_fut=-2.0,
            spot_delta=-1.0,
            spot_status=SPOT_STATUS_NEUTRAL,
        ),
        # Поглощение у поддержки (является закрытием шортов)
        make_bar(
            2,
            open_=97.0,
            high=101.0,
            low=95.0,
            close=100.0,
            regime_key="SHORT_CLOSE",
            is_anomaly=True,
            z_doi=-3.0,
            z_fut=3.0,
            is_absorption=True,
            absorption_side="SHORT_TRAP",
            absorption_kind="single",
            spot_status="UNAVAILABLE",
        ),
        make_bar(3, open_=100.0, high=101.0, low=99.0, close=100.5),
        make_bar(4, open_=100.5, high=101.5, low=100.0, close=101.0),
        make_bar(5, open_=101.0, high=102.0, low=100.5, close=101.5),
    ]


def _row_count(stats, section: str, key: str) -> int:
    for row in stats.rows_for(section):
        if row.key == key:
            return row.count
    return 0


def test_ui_filters_applied_to_setup_stats() -> None:
    params = RegimeParams(trap_level_min_z=2.5)
    bars = _filter_bars()

    full = compute_setup_stats(bars, params, horizons=(1,))
    assert full.filters == (False, False, False)
    assert _row_count(full, "regime", "regime_LONG_BUILD") == 1
    assert _row_count(full, "regime", "regime_LONG_CLOSE") == 1
    assert _row_count(full, "regime", "regime_SHORT_CLOSE") == 1
    assert _row_count(full, "absorption", "absorption_SHORT_TRAP") == 1
    assert _row_count(full, "trap_formation", "trap_form_build_support") == 1
    assert _row_count(full, "trap_formation", "trap_form_absorption_support") == 1

    # only_absorption: остаются только события с тегом поглощения
    only_abs = compute_setup_stats(bars, params, horizons=(1,), only_absorption=True)
    assert only_abs.filters == (True, False, False)
    assert _row_count(only_abs, "regime", "regime_LONG_BUILD") == 0
    assert _row_count(only_abs, "regime", "regime_SHORT_CLOSE") == 1
    assert _row_count(only_abs, "trap_formation", "trap_form_build_support") == 0
    assert _row_count(only_abs, "trap_formation", "trap_form_absorption_support") == 1
    trap_entries = [e for e in only_abs.entries if e.kind.startswith("trap_")]
    assert trap_entries and all(e.absorption_kind == "single" for e in trap_entries)

    # hide_closes: убирает события/зоны закрытий (−Лонг / −Шорт)
    no_closes = compute_setup_stats(bars, params, horizons=(1,), hide_closes=True)
    assert _row_count(no_closes, "regime", "regime_LONG_CLOSE") == 0
    assert _row_count(no_closes, "regime", "regime_SHORT_CLOSE") == 0
    assert _row_count(no_closes, "regime", "regime_LONG_BUILD") == 1
    assert _row_count(no_closes, "absorption", "absorption_SHORT_TRAP") == 0

    # hide_weak_spot: остаются только бары со статусом SYNC / DIV
    strong = compute_setup_stats(bars, params, horizons=(1,), hide_weak_spot=True)
    assert _row_count(strong, "regime", "regime_LONG_BUILD") == 1
    assert _row_count(strong, "regime", "regime_LONG_CLOSE") == 0
    assert _row_count(strong, "regime", "regime_SHORT_CLOSE") == 0


def test_csv_export_includes_absorption_kind_and_zone_geometry(tmp_path) -> None:
    entry = SetupEntry(
        setup_id="trap_form_absorption_support:1:LONG",
        kind="trap_form_absorption_support",
        label="Формирование: поглощение · поддержка (LONG)",
        direction="LONG",
        anchor_time_ms=1_700_000_000_000,
        entry_price=100.0,
        atr14=1.0,
        absorption_kind="two_bar",
        zone_low=95.0,
        zone_high=101.0,
        line_price=95.0,
        merged_count=2,
        outcomes={1: (1.0, -0.5, 0.5)},
    )
    assert "absorption_kind" in CSV_FIELDS
    assert "zone_low" in CSV_FIELDS and "zone_high" in CSV_FIELDS
    assert "line_price" in CSV_FIELDS and "merged_count" in CSV_FIELDS
    path = export_entries_csv(
        tmp_path / "out.csv", [entry], symbol="BTCUSDT", timeframe="15m"
    )
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["absorption_kind"] == "two_bar"
    assert float(rows[0]["zone_low"]) == pytest.approx(95.0)
    assert float(rows[0]["zone_high"]) == pytest.approx(101.0)
    assert float(rows[0]["line_price"]) == pytest.approx(95.0)
    assert int(rows[0]["merged_count"]) == 2


# ==================== 6. КЭШ АРХИВА: ФИЛЬТРЫ НЕ ПОРТЯТ СНИМОК ====================


def _aligned_frame(n: int = 40) -> pd.DataFrame:
    index = [1_700_000_000_000 + i * _STEP_MS for i in range(n)]
    open_ = [100.0 + (i % 3) for i in range(n)]
    close = [open_[i] + (0.5 if i % 2 == 0 else -0.5) for i in range(n)]
    high = [max(open_[i], close[i]) + 0.4 for i in range(n)]
    low = [min(open_[i], close[i]) - 0.4 for i in range(n)]
    doi = [10.0 + (i % 5) for i in range(n)]
    doi[20] = 900.0
    doi[21] = 850.0
    fut = [1.0 + (i % 4) for i in range(n)]
    fut[20] = 500.0
    fut[21] = 400.0
    data = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": [1000.0] * n,
        "taker_buy": [500.0] * n,
        "fut_delta": fut,
        "delta_oi_total": doi,
        "oi_binance_start": [10000.0] * n,
        "oi_binance_end": [10000.0 + doi[i] for i in range(n)],
        "spot_delta": [20.0 if i % 2 == 0 else -20.0 for i in range(n)],
        "spot_available": [True] * n,
        "is_live": [False] * n,
        "close_time_ms": [ts + _STEP_MS - 1 for ts in index],
    }
    return pd.DataFrame(data, index=pd.Index(index, name="open_time_ms"))


def test_archive_cache_reuses_snapshot_across_filter_combinations() -> None:
    frame = _aligned_frame()
    aligned = AlignedRegimeData(
        frame=frame, spot_available=True, active_exchanges=["binance"]
    )
    params = RegimeParams(
        timeframe="1h",
        z_window=6,
        visible_bars=100,
        outcome_horizons=(1,),
        multi_bar_window=4,
    )
    cache = AnalyticsCache(max_entries=4)
    args = dict(
        fetched_at_ms=int(frame.index[-1]) + _STEP_MS,
        step_ms=_STEP_MS,
        cache=cache,
    )

    raw_bundle, hit0 = analyze_archive(aligned, params, "BTCUSDT", **args)
    assert hit0 is False
    assert raw_bundle.stats_filters == (False, False, False)
    assert raw_bundle.setup_stats.filters == (False, False, False)
    assert raw_bundle.setup_stats_raw is not None
    raw_entry_count = len(raw_bundle.setup_stats.entries)
    assert len(cache) == 1

    filtered_bundle, hit1 = analyze_archive(
        aligned,
        params,
        "BTCUSDT",
        stats_filters=(True, False, False),
        **args,
    )
    assert hit1 is True
    assert len(cache) == 1
    assert filtered_bundle.stats_filters == (True, False, False)
    assert filtered_bundle.setup_stats.filters == (True, False, False)
    # Сырой снэпшот статистики не изменяется фильтрами
    assert filtered_bundle.setup_stats_raw is not None
    assert len(filtered_bundle.setup_stats_raw.entries) == raw_entry_count

    closes_bundle, hit2 = analyze_archive(
        aligned,
        params,
        "BTCUSDT",
        stats_filters=(False, False, True),
        **args,
    )
    assert hit2 is True
    assert len(cache) == 1
    assert closes_bundle.setup_stats.filters == (False, False, True)





