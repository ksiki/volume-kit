"""Тесты математики Calibrator: округление масштаба, ATR, веса, перцентили, конфиг."""

from __future__ import annotations

import copy
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.core.config import (
    DEFAULT_CONFIG,
    AppSettings,
    _load_or_create_config,
    normalize_config,
)
from app.services.analytics.models import TimeframeAnalysis
from app.services.analytics.timeframe import analyze_timeframe, get_value_at_percent
from app.services.analytics.weighting import (
    _compute_day_damping_weights,
    _get_half_life_days,
)
from app.services.calibration import MARKETS, _build_row, _format_atr, _format_step
from app.services.market_data import scale as scale_mod
from app.services.market_data.atr import (
    calc_robust_atr,
    compute_winsor_cap,
    get_atr_lookback_days,
    weekend_filter_mask,
)
from app.services.market_data.models import MarketScaleInfo
from app.services.market_data.scale import compute_scale_info, round_scale


def make_settings(**overrides: object) -> AppSettings:
    """Снимок настроек из дефолтов с точечными переопределениями."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return AppSettings.from_raw(cfg, Path("test_config.json"))


# ==================== 1. round_scale: округление половины вверх ====================


def test_round_scale_half_up_on_half_points() -> None:
    st = make_settings()
    # Банковское округление давало 14*500=7000; классическое «вверх» -> 7500.
    assert round_scale(7250.0, st) == 7500
    assert round_scale(12.5, st) == 13
    # Симметрия на полу-точках (раньше 13.5 -> 14, а 12.5 -> 12).
    assert round_scale(13.5, st) == 14
    assert round_scale(2.5, st) == 3
    assert round_scale(2501.0, st) == 2500
    assert round_scale(5010.0, st) == 5000


def test_round_scale_ladder_boundaries() -> None:
    st = make_settings()
    assert round_scale(20.0, st) == 20
    assert round_scale(20.5, st) == 20  # (50, 2): 10.25 -> 10
    assert round_scale(21.0, st) == 22  # (50, 2): 10.5 -> 11 (half-up)
    assert round_scale(50.0, st) == 50
    assert round_scale(51.0, st) == 50  # (100, 5): 10.2 -> 10
    assert round_scale(250.0, st) == 250
    assert round_scale(251.0, st) == 250  # (500, 25): 10.04 -> 10
    assert round_scale(501.0, st) == 500  # (1000, 50): 10.02 -> 10
    assert round_scale(1000.0, st) == 1000
    assert round_scale(1001.0, st) == 1000  # (2500, 100): 10.01 -> 10
    assert round_scale(2500.0, st) == 2500
    assert round_scale(5000.0, st) == 5000
    assert round_scale(5001.0, st) == 5000  # (inf, 500): 10.002 -> 10


def test_round_scale_minimum_and_invalid() -> None:
    st = make_settings()
    assert round_scale(0.4, st) == 1
    assert round_scale(0.0, st) == 1
    assert round_scale(-10.0, st) == 1
    assert round_scale(float("inf"), st) == 1
    assert round_scale(float("nan"), st) == 1


# ==================== 2. compute_scale_info: Spot vs Futures + форматирование ====================


def _flat_klines(
    tf_min: int,
    n_bars: int,
    *,
    price: float = 100.0,
    tr: float = 2.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Плоский ряд: TR каждой свечи = tr, close = price (ATR == tr)."""
    start_ms = int(datetime(2026, 1, 5, tzinfo=UTC).timestamp() * 1000)  # понедельник
    ts = start_ms + np.arange(n_bars, dtype=np.int64) * tf_min * 60_000
    closes = np.full(n_bars, price, dtype=np.float64)
    highs = np.full(n_bars, price + tr / 2.0, dtype=np.float64)
    lows = np.full(n_bars, price - tr / 2.0, dtype=np.float64)
    return ts, highs, lows, closes


def test_compute_scale_info_spot_vs_futures(monkeypatch: pytest.MonkeyPatch) -> None:
    st = make_settings()
    calls: dict[str, tuple] = {}

    def fake_binance(symbol: str, interval: str, total_bars: int):
        calls["binance"] = (symbol, interval, total_bars)
        return _flat_klines(15, total_bars, tr=2.0)

    def fake_bybit(symbol: str, interval_min: int, total_bars: int):
        calls["bybit"] = (symbol, interval_min, total_bars)
        return _flat_klines(interval_min, total_bars, tr=2.0)

    monkeypatch.setattr(scale_mod, "_fetch_binance_spot_klines", fake_binance)
    monkeypatch.setattr(scale_mod, "_fetch_bybit_futures_klines", fake_bybit)

    spot = compute_scale_info("binance_spot", "BTCUSDT", "15m", 0.01, 15, st)
    fut = compute_scale_info("bybit_futures", "BTCUSDT", "15m", 0.10, 30, st)

    # Spot: raw = 2.0 / 0.01 / 15 = 13.33 -> 13 -> шаг 0.13
    assert spot.atr == pytest.approx(2.0)
    assert spot.target_clusters == 15
    assert spot.tick_size == pytest.approx(0.01)
    assert spot.price_scale == 13
    assert spot.price_step == pytest.approx(0.13)

    # Futures: raw = 2.0 / 0.10 / 30 = 0.67 -> минимум 1 -> шаг 0.1
    assert fut.atr == pytest.approx(2.0)
    assert fut.target_clusters == 30
    assert fut.tick_size == pytest.approx(0.1)
    assert fut.price_scale == 1
    assert fut.price_step == pytest.approx(0.1)

    # Кластеры не выравниваются (15 vs 30) и интервалы переданы корректно
    assert spot.price_scale != fut.price_scale
    assert calls["binance"][1] == "15m"
    assert calls["bybit"][1] == 15


def test_format_step_no_exponent() -> None:
    assert _format_step(1e-05) == "0.00001"
    assert _format_step(0.0001) == "0.0001"
    assert _format_step(32.5) == "32.5"
    assert _format_step(70.0) == "70"
    assert _format_step(0.13) == "0.13"
    assert _format_step(7500.0) == "7500"


def test_format_atr_two_decimals_below_one_without_exponent() -> None:
    # >= 1: строго два знака (раньше 104.1 печаталось как "104.1")
    assert _format_atr(104.1) == "104.10"
    assert _format_atr(1063.12) == "1063.12"
    assert _format_atr(16.0) == "16.00"
    assert _format_atr(1.0) == "1.00"
    # < 1: как шаг — без экспоненты и хвостовых нулей
    assert _format_atr(0.0007) == "0.0007"
    assert _format_atr(0.5) == "0.5"
    assert _format_atr(1e-05) == "0.00001"


def test_build_row_exposes_step_tick_and_atr_window() -> None:
    st = make_settings()
    market = MARKETS[0]  # binance_spot
    scale = MarketScaleInfo(
        exchange="binance_spot",
        timeframe="15m",
        tick_size=1e-05,
        atr=0.0007,
        target_clusters=15,
        raw_scale=4.6,
        price_scale=5,
        price_step=5e-05,
        reference_price=0.0002,
    )
    vol_df = pd.DataFrame(
        {
            "Time": ["01.01.2026 00:00:00", "01.01.2026 00:15:00"],
            "MaxVolume": [30.0, 10.0],
            "Weight": [0.7, 0.3],
            "Rank": [1, 2],
        }
    )
    delta_df = vol_df.rename(columns={"MaxVolume": "MaxDelta"}).assign(
        MaxDelta=[5.0, 1.0]
    )
    analysis = TimeframeAnalysis(
        exchange="binance_spot",
        timeframe="15m",
        days=30,
        price_scale=5,
        price_step=5e-05,
        reference_price=0.0002,
        half_life_days=7.0,
        total_bars=2,
        excluded_weekend_bars=0,
        total_trades=10,
        max_volume_sorted=vol_df,
        max_delta_sorted=delta_df,
    )

    row = _build_row(
        market,
        "15m",
        15,
        30,
        st,
        scale=scale,
        analysis=analysis,
        error=None,
        missing_days=0,
    )

    assert row["step_str"] == "0.00005"
    assert row["tick_str"] == "0.00001"
    assert row["atr_str"] == "0.0007"
    assert row["atr_days"] == 14
    assert row["scale"]["meta"] == "Шаг $0.00005 • ATR 0.0007 • tick 0.00001"
    assert "шаг $0.00005" in row["vol_1"]["meta"]
    assert row["vol_1"]["pos"] == "#1 / 2"
    assert row["vol_1"]["value"] == "30.00"


def test_build_row_atr_meta_keeps_two_decimals() -> None:
    """Регрессия формата: ATR=104.1 должен печататься как "104.10"."""
    st = make_settings()
    market = MARKETS[0]
    scale = MarketScaleInfo(
        exchange="binance_spot",
        timeframe="5m",
        tick_size=0.01,
        atr=104.1,
        target_clusters=15,
        raw_scale=693.99,
        price_scale=700,
        price_step=7.0,
        reference_price=48000.0,
    )
    vol_df = pd.DataFrame(
        {
            "Time": ["01.01.2026 00:00:00"],
            "MaxVolume": [10.0],
            "Weight": [1.0],
            "Rank": [1],
        }
    )
    analysis = TimeframeAnalysis(
        exchange="binance_spot",
        timeframe="5m",
        days=7,
        price_scale=700,
        price_step=7.0,
        reference_price=48000.0,
        half_life_days=2.0,
        total_bars=1,
        excluded_weekend_bars=0,
        total_trades=1,
        max_volume_sorted=vol_df,
        max_delta_sorted=vol_df.rename(columns={"MaxVolume": "MaxDelta"}),
    )
    row = _build_row(
        market,
        "5m",
        5,
        7,
        st,
        scale=scale,
        analysis=analysis,
        error=None,
        missing_days=0,
    )
    assert row["atr_str"] == "104.10"
    assert row["scale"]["meta"] == "Шаг $7 • ATR 104.10 • tick 0.01"


def test_calibrator_columns_have_no_step_or_atr_columns() -> None:
    """Шаг и ATR показываются только в meta под пилюлей «МАСШТАБ (тики)»."""
    from app.tools.calibrator.page import FUTURES_COLUMNS, SPOT_COLUMNS

    spot_headers = [c[0] for c in SPOT_COLUMNS]
    fut_headers = [c[0] for c in FUTURES_COLUMNS]
    assert spot_headers == [
        "ТФ / ГЛУБИНА",
        "МАСШТАБ (тики)",
        "MAXVOLUME (1%)",
        "MAXVOLUME (3%)",
        "MAXDELTA (1%)",
    ]
    assert fut_headers == [
        "ТФ / ГЛУБИНА",
        "МАСШТАБ (тики)",
        "MAXVOLUME (3%)",
    ]
    assert "step_str" not in [c[4] for c in SPOT_COLUMNS + FUTURES_COLUMNS]
    assert "atr_str" not in [c[4] for c in SPOT_COLUMNS + FUTURES_COLUMNS]
    # Колонка МАСШТАБ (тики) — самая широкая, чтобы meta не обрезалась
    for columns in (SPOT_COLUMNS, FUTURES_COLUMNS):
        scale_col = next(c for c in columns if c[4] == "scale")
        assert scale_col[1] >= max(c[1] for c in columns)


# ==================== 3. calc_robust_atr: выходные, MAD-потолок, сквиз ====================


def _weekday_timestamps(n_bars: int, tf_min: int, start: datetime) -> np.ndarray:
    """Таймстемпы только будних баров (Пн–Пт UTC), возрастающие."""
    step_ms = tf_min * 60_000
    out: list[int] = []
    cursor = start
    while len(out) < n_bars:
        if cursor.weekday() < 5:
            out.append(int(cursor.timestamp() * 1000))
        cursor += timedelta(milliseconds=step_ms)
    return np.asarray(out, dtype=np.int64)


def test_weekend_filter_unified_for_4h() -> None:
    st = make_settings()  # WEEKEND_FILTER_MAX_TF = 240
    start = datetime(2026, 1, 5, tzinfo=UTC)  # понедельник
    n_bars = 30 * 6  # 30 дней по 4h
    ts = int(start.timestamp() * 1000) + np.arange(n_bars, dtype=np.int64) * 240 * 60_000
    weekdays = pd.to_datetime(ts, unit="ms", utc=True).day_of_week.to_numpy()
    tr = np.where(weekdays < 5, 2.0, 0.2)
    price = 100.0
    highs = price + tr / 2.0
    lows = price - tr / 2.0
    closes = np.full(n_bars, price, dtype=np.float64)

    atr_filtered = calc_robust_atr(ts, highs, lows, closes, 240, st)
    assert atr_filtered == pytest.approx(2.0)

    st_off = make_settings(WEEKEND_FILTER_MAX_TF=60)
    atr_unfiltered = calc_robust_atr(ts, highs, lows, closes, 240, st_off)
    # Выходные с низким TR заметно утягивают среднее
    assert 1.3 < atr_unfiltered < 1.6
    assert atr_unfiltered < atr_filtered - 0.3

    # Маска единого правила
    mask_default = weekend_filter_mask(ts, 240, st)
    assert int((~mask_default).sum()) == int((weekdays >= 5).sum())
    assert bool(weekend_filter_mask(ts, 240, st_off).all())


def test_atr_single_squeeze_is_capped() -> None:
    st = make_settings()
    ts = _weekday_timestamps(400, 60, datetime(2026, 1, 5, tzinfo=UTC))
    price = 100.0
    highs = np.full(400, price + 1.0)
    lows = np.full(400, price - 1.0)
    closes = np.full(400, price, dtype=np.float64)
    base = calc_robust_atr(ts, highs, lows, closes, 60, st)
    assert base == pytest.approx(2.0)

    # Сквиз на последней свече: диапазон ±5% (TR = 10 вместо 2)
    highs_sq = highs.copy()
    lows_sq = lows.copy()
    highs_sq[-1] = price * 1.05
    lows_sq[-1] = price * 0.95
    squeezed = calc_robust_atr(ts, highs_sq, lows_sq, closes, 60, st)
    assert squeezed == pytest.approx(base)  # полностью срезано потолком p95/MAD


def test_atr_prolonged_stress_uses_mad_cap() -> None:
    st = make_settings()
    n_bars = 400
    ts = _weekday_timestamps(n_bars, 60, datetime(2026, 1, 5, tzinfo=UTC))
    price = 100.0
    # 90% баров: TR 1.0..2.2 (разброс, чтобы MAD > 0); каждый 10-й бар: TR 10 (стресс)
    tr = 1.0 + (np.arange(n_bars) % 7) * 0.2
    stress_idx = np.arange(0, n_bars, 10)
    tr[stress_idx] = 10.0
    highs = price + tr / 2.0
    lows = price - tr / 2.0
    closes = np.full(n_bars, price, dtype=np.float64)

    tr_pct = tr[1:] / price  # первая свеча не даёт TR
    p95 = float(np.percentile(tr_pct, st.atr_winsor_pct))
    cap = compute_winsor_cap(tr_pct, st)
    median = float(np.median(tr_pct))
    mad = float(np.median(np.abs(tr_pct - median)))
    assert mad > 0.0
    mad_cap = median + st.atr_mad_cap_k * 1.4826 * mad
    assert cap == pytest.approx(min(p95, mad_cap))
    assert cap < p95  # MAD-потолок жёстче p95 на затяжном стрессе

    # Ручной расчёт с потолком cap (time-decay на 400 барах)
    age_days = (ts[1:].max() - ts[1:]) / 86_400_000.0
    weights = np.power(0.5, age_days / st.half_life_days[60])
    expected = float(np.average(np.minimum(tr_pct, cap), weights=weights)) * price
    assert calc_robust_atr(ts, highs, lows, closes, 60, st) == pytest.approx(expected)

    # Без MAD-потолка (только p95) ATR был бы заметно выше
    st_no_mad = dataclasses.replace(st, atr_mad_cap_k=1e6)
    assert compute_winsor_cap(tr_pct, st_no_mad) == pytest.approx(p95)
    no_mad_cap = calc_robust_atr(ts, highs, lows, closes, 60, st_no_mad)
    assert no_mad_cap > expected


def test_atr_short_and_invalid_series() -> None:
    st = make_settings()
    ts = _weekday_timestamps(10, 60, datetime(2026, 1, 5, tzinfo=UTC))
    closes = np.full(10, 100.0)
    with pytest.raises(ValueError, match="Недостаточно свечей"):
        calc_robust_atr(ts, closes + 1.0, closes - 1.0, closes, 60, st)

    # Все prev_close <= 0 -> нет валидных TR
    ts2 = _weekday_timestamps(25, 60, datetime(2026, 1, 5, tzinfo=UTC))
    bad_closes = np.zeros(25)
    with pytest.raises(ValueError, match="Недостаточно валидных свечей"):
        calc_robust_atr(ts2, bad_closes + 1.0, bad_closes - 1.0, bad_closes, 60, st)


def test_get_atr_lookback_days() -> None:
    st = make_settings()
    assert get_atr_lookback_days(240, st) == 45
    assert get_atr_lookback_days(60, st) == 21
    assert get_atr_lookback_days(15, st) == 14
    assert get_atr_lookback_days(5, st) == 7
    assert get_atr_lookback_days(120, st) == 21  # ближайший ТФ -> 60 -> 21д


# ==================== 4. weighting.py ====================


def test_half_life_guard_against_non_positive() -> None:
    st = make_settings()
    assert _get_half_life_days(60, 30, st) == pytest.approx(14.0)
    # Явный мусор в настройках (в обход нормализации) не должен ломать веса
    broken = dataclasses.replace(st, half_life_days={60: 0.0})
    assert _get_half_life_days(60, 30, broken) == pytest.approx(10.0)
    negative = dataclasses.replace(st, half_life_days={60: -5.0})
    assert _get_half_life_days(60, 30, negative) == pytest.approx(10.0)
    # Отсутствующий ключ -> фолбэк max(2, days/3)
    missing = dataclasses.replace(st, half_life_days={5: 2.0})
    assert _get_half_life_days(15, 7, missing) == pytest.approx(2.333, rel=1e-3)


def test_day_damping_penalizes_anomalous_day() -> None:
    st = make_settings()
    dates = pd.Series(
        ["2026-01-05"] * 10
        + ["2026-01-06"] * 10
        + ["2026-01-07"] * 10
        + ["2026-01-08"] * 10
    )
    values = np.concatenate(
        [
            np.full(10, 10.0),
            np.full(10, 10.0),
            np.full(10, 10.0),
            np.full(10, 100.0),
        ]
    )
    weights = _compute_day_damping_weights(
        dates, values, "MaxVolume", "binance_spot", "15m", st
    )
    assert len(weights) == 40
    assert np.allclose(weights[:30], 1.0)
    # threshold = 10*2.5 = 25; factor = max(0.15, 25/100) = 0.25
    assert np.allclose(weights[30:], 0.25)


# ==================== 5. timeframe.py ====================


def test_get_value_at_percent_rank_and_cum_weight() -> None:
    df = pd.DataFrame(
        {
            "MaxVolume": [40.0, 30.0, 20.0, 10.0],
            "Weight": [0.50, 0.20, 0.20, 0.10],
        }
    )
    low = get_value_at_percent(df, "MaxVolume", 1.0)
    assert (low.value, low.row_num, low.total_rows) == (40.0, 1, 4)

    mid = get_value_at_percent(df, "MaxVolume", 51.0)
    assert (mid.value, mid.row_num) == (30.0, 2)

    tail = get_value_at_percent(df, "MaxVolume", 95.0)
    assert (tail.value, tail.row_num) == (10.0, 4)

    empty = get_value_at_percent(df.iloc[0:0], "MaxVolume", 1.0)
    assert (empty.value, empty.row_num, empty.total_rows) == (0.0, 0, 0)


def _write_trade_day(path: Path, day_start: datetime, hours: list[int]) -> None:
    ts_ms = [
        int((day_start + timedelta(hours=h)).timestamp() * 1000) for h in hours
    ]
    df = pd.DataFrame(
        {
            "ts_ms": np.asarray(ts_ms, dtype=np.int64),
            "price": np.full(len(ts_ms), 100.0),
            "qty": np.ones(len(ts_ms)),
            "is_ask": np.ones(len(ts_ms), dtype=bool),
        }
    )
    df.to_parquet(path, index=False)


def test_get_reference_price_fallback(tmp_path: Path) -> None:
    """Явный fallback: медиана последних 1000 сделок самого свежего дня."""
    from app.services.analytics.bars import _get_reference_price

    older = tmp_path / "older.parquet"
    newest = tmp_path / "newest.parquet"
    _write_trade_day(older, datetime(2026, 1, 5, tzinfo=UTC), [0])
    # Свежий день: 1500 сделок, последние 1000 — по цене 105
    ts = np.full(1500, int(datetime(2026, 1, 6, tzinfo=UTC).timestamp() * 1000), dtype=np.int64)
    prices = np.concatenate([np.full(500, 95.0), np.full(1000, 105.0)])
    pd.DataFrame(
        {
            "ts_ms": ts,
            "price": prices,
            "qty": np.ones(1500),
            "is_ask": np.ones(1500, dtype=bool),
        }
    ).to_parquet(newest, index=False)

    assert _get_reference_price([older, newest]) == pytest.approx(105.0)
    assert _get_reference_price([older]) == pytest.approx(100.0)
    with pytest.raises(RuntimeError, match="опорную цену"):
        empty = tmp_path / "empty.parquet"
        pd.DataFrame(
            {
                "ts_ms": np.asarray([], dtype=np.int64),
                "price": np.asarray([], dtype=np.float64),
                "qty": np.asarray([], dtype=np.float64),
                "is_ask": np.asarray([], dtype=bool),
            }
        ).to_parquet(empty, index=False)
        _get_reference_price([empty])


def test_analyze_timeframe_excludes_weekend_bars_on_4h(tmp_path: Path) -> None:
    st = make_settings()
    start = datetime(2026, 1, 5, tzinfo=UTC)  # понедельник
    paths: list[Path] = []
    for day in range(14):  # Пн 05.01 .. Вс 18.01.2026
        day_start = start + timedelta(days=day)
        path = tmp_path / f"day_{day:02d}.parquet"
        _write_trade_day(path, day_start, [0, 4, 8, 12, 16, 20])
        paths.append(path)

    analysis = analyze_timeframe(
        "binance_spot",
        "TESTUSDT",
        "4h",
        240,
        14,
        paths,
        1000,
        10.0,
        reference_price=100.0,
        settings=st,
    )
    # 14 дней * 6 баров = 84; выходные (4 дня * 6) = 24 исключено, остаётся 60 будних
    assert analysis.excluded_weekend_bars == 24
    assert analysis.total_bars == 60
    assert analysis.price_step == pytest.approx(10.0)


# ==================== 6. config.py ====================


def test_normalize_config_half_life_and_atr_keys() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["HALF_LIFE_DAYS"] = {"5": 2.0, "15": 0, "60": -5, "240": "abc"}
    clean = normalize_config(raw)

    assert clean["HALF_LIFE_DAYS"]["5"] == pytest.approx(2.0)
    assert clean["HALF_LIFE_DAYS"]["15"] == pytest.approx(7.0)  # дефолт вместо 0
    assert clean["HALF_LIFE_DAYS"]["60"] == pytest.approx(14.0)  # дефолт вместо -5
    assert clean["HALF_LIFE_DAYS"]["240"] == pytest.approx(30.0)  # дефолт вместо 'abc'
    assert all(v > 0 for v in clean["HALF_LIFE_DAYS"].values())

    assert clean["WEEKEND_FILTER_MAX_TF"] == 240
    assert clean["ATR_MAD_CAP_K"] == pytest.approx(3.0)


def test_normalize_config_weekend_and_mad_clamps() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["WEEKEND_FILTER_MAX_TF"] = 60
    raw["ATR_MAD_CAP_K"] = 2.5
    clean = normalize_config(raw)
    assert clean["WEEKEND_FILTER_MAX_TF"] == 60
    assert clean["ATR_MAD_CAP_K"] == pytest.approx(2.5)

    raw["WEEKEND_FILTER_MAX_TF"] = -10
    raw["ATR_MAD_CAP_K"] = 0
    clean = normalize_config(raw)
    assert clean["WEEKEND_FILTER_MAX_TF"] == 240
    assert clean["ATR_MAD_CAP_K"] == pytest.approx(3.0)

    raw["WEEKEND_FILTER_MAX_TF"] = 99999
    assert normalize_config(raw)["WEEKEND_FILTER_MAX_TF"] == 1440


def test_cluster_mode_validation_and_load_sanitization(tmp_path: Path) -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["CLUSTER_MODE"] = "ceil"
    with pytest.raises(ValueError, match="CLUSTER_MODE"):
        normalize_config(raw)

    # from_raw не падает и приводит мёртвый режим к 'round'
    settings = AppSettings.from_raw(raw, Path("memory.json"))
    assert settings.cluster_mode == "round"

    # Загрузка файла с 'ceil' — санитизация и перезапись на диск
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    loaded = _load_or_create_config(config_path)
    assert loaded["CLUSTER_MODE"] == "round"
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["CLUSTER_MODE"] == "round"
    # Новые ключи с безопасными дефолтами дописаны в старый конфиг
    assert on_disk["ATR_MAD_CAP_K"] == pytest.approx(3.0)
    assert on_disk["WEEKEND_FILTER_MAX_TF"] == 240


def test_cluster_asymmetry_is_preserved() -> None:
    """15/30 — осознанное требование стратегии; тест фиксирует контракт."""
    st = make_settings()
    assert st.spot_clusters == 15
    assert st.futures_clusters == 30
    assert DEFAULT_CONFIG["SPOT_CLUSTERS"] == 15
    assert DEFAULT_CONFIG["FUTURES_CLUSTERS"] == 30



