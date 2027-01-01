"""Тесты движка Altseason: breadth, объём, режимы, деривативы, композит, строки."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.altseason.engine import (
    BASE_WEIGHTS,
    build_altseason_bundle,
    classify_derivatives_heat,
    classify_quadrant,
    classify_regime_point,
)
from app.services.altseason.models import (
    AltseasonParams,
    AltseasonRaw,
    DerivativesHeat,
    DerivSnapshot,
    Quadrant,
    Regime,
    UniverseCoin,
)

DAY_MS = 86_400_000
START = (1_700_000_000_000 // DAY_MS) * DAY_MS


def _frame(closes: np.ndarray, qv: np.ndarray) -> pd.DataFrame:
    n = len(closes)
    idx = np.array([START + i * DAY_MS for i in range(n)], dtype=np.int64)
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "quote_volume": qv,
        },
        index=idx,
    )


def make_raw(
    alt_specs: list[tuple[str, str, float, float, int | None]],
    *,
    days: int = 200,
    btc_qv: float = 5e8,
    alt_fut: bool = True,
    deriv: DerivSnapshot | None = None,
    window_days: int = 180,
    volume_basis: str = "both",
) -> AltseasonRaw:
    """alt_specs: (base, tier, growth_per_day, qv_per_day, listing_day|None)."""
    t = np.arange(days)
    btc_close = np.full(days, 30000.0)
    spot = {"BTCUSDT": _frame(btc_close, np.full(days, btc_qv))}
    fut = {"BTCUSDT": _frame(btc_close, np.full(days, btc_qv))} if alt_fut else {}
    universe = [
        UniverseCoin(
            symbol="BTCUSDT",
            base_asset="BTC",
            rank=0,
            tier="benchmark",
            market_cap_usd=1e12,
            quote_volume_24h_usd=btc_qv,
            has_spot=True,
            has_futures=alt_fut,
            rank_source="coingecko",
        )
    ]
    for position, (base, tier, growth, qv, listing) in enumerate(alt_specs, start=1):
        closes = 10.0 * np.exp(growth * t)
        qvs = np.full(days, qv)
        frame = _frame(closes, qvs)
        if listing is not None:
            mask = np.arange(days) >= listing
            frame = frame.iloc[mask]
        symbol = f"{base}USDT"
        spot[symbol] = frame
        if alt_fut:
            fut[symbol] = frame
        universe.append(
            UniverseCoin(
                symbol=symbol,
                base_asset=base,
                rank=position,
                tier=tier,
                market_cap_usd=1e9,
                quote_volume_24h_usd=qv,
                has_spot=True,
                has_futures=alt_fut,
                rank_source="coingecko",
            )
        )
    params = AltseasonParams(
        universe_size=max(1, len(alt_specs)),
        window_days=window_days,
        volume_basis=volume_basis,
    )
    return AltseasonRaw(
        params=params,
        universe=universe,
        spot_klines=spot,
        fut_klines=fut,
        deriv=deriv,
        macro=None,
        warnings=[],
        fetched_at_ms=START + days * DAY_MS,
        cache_info={"source": "test"},
    )


def _alts_four_up_two_down() -> list[tuple[str, str, float, float, int | None]]:
    specs: list[tuple[str, str, float, float, int | None]] = []
    for i in range(4):
        specs.append((f"UP{i}", "major" if i < 3 else "mid", 0.01, 1e8, None))
    for i in range(2):
        specs.append((f"DN{i}", "mid", -0.01, 1e8, None))
    return specs


def make_raw_paths(
    btc_close: np.ndarray,
    alt_paths: list[tuple[str, str, np.ndarray]],
    *,
    window_days: int = 180,
    btc_qv: float = 5e8,
    alt_qv: float = 1e8,
) -> AltseasonRaw:
    """Сырые данные из явных траекторий close (для тестов режимов/доходностей)."""
    days = len(btc_close)
    btc_arr = np.asarray(btc_close, dtype=float)
    spot = {"BTCUSDT": _frame(btc_arr, np.full(days, btc_qv))}
    fut = {"BTCUSDT": _frame(btc_arr, np.full(days, btc_qv))}
    universe = [
        UniverseCoin(
            symbol="BTCUSDT",
            base_asset="BTC",
            rank=0,
            tier="benchmark",
            market_cap_usd=1e12,
            quote_volume_24h_usd=btc_qv,
            has_spot=True,
            has_futures=True,
            rank_source="coingecko",
        )
    ]
    for position, (base, tier, closes) in enumerate(alt_paths, start=1):
        frame = _frame(np.asarray(closes, dtype=float), np.full(days, alt_qv))
        symbol = f"{base}USDT"
        spot[symbol] = frame
        fut[symbol] = frame
        universe.append(
            UniverseCoin(
                symbol=symbol,
                base_asset=base,
                rank=position,
                tier=tier,
                market_cap_usd=1e9,
                quote_volume_24h_usd=alt_qv,
                has_spot=True,
                has_futures=True,
                rank_source="coingecko",
            )
        )
    params = AltseasonParams(
        universe_size=max(1, len(alt_paths)), window_days=window_days
    )
    return AltseasonRaw(
        params=params,
        universe=universe,
        spot_klines=spot,
        fut_klines=fut,
        deriv=None,
        macro=None,
        warnings=[],
        fetched_at_ms=START + days * DAY_MS,
        cache_info={"source": "test"},
    )


def _linear_last30(days: int, change: float, start_value: float = 100.0) -> np.ndarray:
    """Плоская цена, затем равномерное изменение на последних 30 днях."""
    path = np.full(days, start_value, dtype=float)
    for i in range(1, 31):
        path[days - 30 + i - 1] = start_value * (1.0 + change * i / 30.0)
    return path


def test_asi_exactness() -> None:
    raw = make_raw(_alts_four_up_two_down())
    bundle = build_altseason_bundle(raw, raw.params)
    expected = pytest.approx(100.0 * 4.0 / 6.0, abs=1e-6)
    assert bundle.asi_90d == expected
    assert bundle.asi_30d == expected
    assert bundle.series.asi_90d[-1] == expected


def test_btc_volume_share_and_zero_std_zscore() -> None:
    raw = make_raw(_alts_four_up_two_down(), btc_qv=5e8)
    bundle = build_altseason_bundle(raw, raw.params)
    expected = pytest.approx(5.0 / 11.0 * 100.0, abs=1e-6)
    assert bundle.btc_vol_share_spot_7d == expected
    assert bundle.btc_vol_share_fut_7d == expected
    assert bundle.btc_vol_share_7d == expected
    assert bundle.alt_vol_share_zscore_60d == pytest.approx(0.0, abs=1e-9)


def test_blended_basis_falls_back_to_spot_without_futures() -> None:
    raw = make_raw(_alts_four_up_two_down(), alt_fut=False, volume_basis="both")
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.btc_vol_share_spot_7d is not None
    assert bundle.btc_vol_share_fut_7d is None
    assert bundle.btc_vol_share_7d == pytest.approx(
        bundle.btc_vol_share_spot_7d, abs=1e-9
    )


def test_new_listing_short_history_is_tolerated() -> None:
    specs = _alts_four_up_two_down() + [("NEW", "mid", 0.005, 5e7, 185)]
    raw = make_raw(specs, days=200)
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.asi_30d is not None
    rows = {row.base_asset: row for row in bundle.rows}
    assert "NEW" in rows
    new_row = rows["NEW"]
    assert new_row.ret_30d_usd is None
    assert new_row.ret_90d_usd is None
    assert new_row.quadrant == Quadrant.LAGGARD
    assert new_row.above_sma50 is None


def test_rows_exclude_btc_and_include_eth_as_major() -> None:
    specs = [
        ("ETH", "major", 0.002, 2e8, None),
        ("SOL", "major", 0.003, 1e8, None),
        ("ARB", "mid", 0.001, 5e7, None),
    ] + [(f"MID{i}", "mid", 0.001, 2e7, None) for i in range(4)]
    raw = make_raw(specs)
    bundle = build_altseason_bundle(raw, raw.params)
    bases = [row.base_asset for row in bundle.rows]
    assert "BTC" not in bases
    assert "ETH" in bases
    eth_row = next(row for row in bundle.rows if row.base_asset == "ETH")
    assert eth_row.tier == "major"
    assert bundle.btc_vol_share_spot_7d is not None
    assert bundle.btc_vol_share_spot_7d < 100.0
    assert np.isfinite(bundle.series.eth_btc_index[-1])


def test_volume_7d_is_plain_sum() -> None:
    specs = _alts_four_up_two_down()
    raw = make_raw(specs, volume_basis="both")
    bundle = build_altseason_bundle(raw, raw.params)
    row = bundle.rows[0]
    expected = 7 * (1e8 + 1e8)
    assert row.volume_7d_usd == pytest.approx(expected)
    assert row.volume_accel == pytest.approx(1.0)


def test_regime_classification_table() -> None:
    assert classify_regime_point(
        asi_90d=80.0, asi_30d=70.0, btc_ret_30d=0.1,
        alt_vol_share_zscore=1.0, majors_rs_30d=0.1, midcaps_rs_30d=0.1,
    ) == Regime.ALTSEASON
    assert classify_regime_point(
        asi_90d=50.0, asi_30d=60.0, btc_ret_30d=0.0,
        alt_vol_share_zscore=0.5, majors_rs_30d=0.05, midcaps_rs_30d=-0.01,
    ) == Regime.EARLY_ROTATION
    assert classify_regime_point(
        asi_90d=40.0, asi_30d=40.0, btc_ret_30d=0.12,
        alt_vol_share_zscore=-0.5, majors_rs_30d=-0.1, midcaps_rs_30d=-0.1,
    ) == Regime.BTC_SEASON
    assert classify_regime_point(
        asi_90d=30.0, asi_30d=30.0, btc_ret_30d=0.12,
        alt_vol_share_zscore=1.5, majors_rs_30d=-0.1, midcaps_rs_30d=-0.1,
    ) == Regime.BTC_SEASON
    assert classify_regime_point(
        asi_90d=20.0, asi_30d=20.0, btc_ret_30d=-0.2,
        alt_vol_share_zscore=-1.0, majors_rs_30d=-0.2, midcaps_rs_30d=-0.2,
    ) == Regime.RISK_OFF_DUMP
    assert classify_regime_point(
        asi_90d=None, asi_30d=None, btc_ret_30d=None,
        alt_vol_share_zscore=None, majors_rs_30d=None, midcaps_rs_30d=None,
    ) == Regime.NEUTRAL_CHOP


def test_derivatives_heat_table() -> None:
    assert classify_derivatives_heat(
        funding_spread_apr=30.0, high_funding_pct=60.0, alt_oi_share=0.4
    ) == DerivativesHeat.OVERHEATED_SQUEEZE_RISK
    assert classify_derivatives_heat(
        funding_spread_apr=18.0, high_funding_pct=10.0, alt_oi_share=0.6
    ) == DerivativesHeat.OVERHEATED_SQUEEZE_RISK
    assert classify_derivatives_heat(
        funding_spread_apr=12.0, high_funding_pct=10.0, alt_oi_share=0.3
    ) == DerivativesHeat.ELEVATED_LEVERAGE
    assert classify_derivatives_heat(
        funding_spread_apr=1.0, high_funding_pct=10.0, alt_oi_share=0.2
    ) == DerivativesHeat.HEALTHY_SPOT
    assert classify_derivatives_heat(
        funding_spread_apr=None, high_funding_pct=None, alt_oi_share=None
    ) is None


def test_quadrant_table() -> None:
    assert classify_quadrant(0.05, 0.10) == Quadrant.LEADER
    assert classify_quadrant(0.05, -0.10) == Quadrant.STRENGTHENING
    assert classify_quadrant(-0.05, 0.10) == Quadrant.WEAKENING
    assert classify_quadrant(-0.05, -0.10) == Quadrant.LAGGARD
    assert classify_quadrant(None, 0.10) == Quadrant.LAGGARD


def test_composite_renormalizes_without_macro_and_derivatives() -> None:
    raw = make_raw(_alts_four_up_two_down())
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.sub_scores["macro_deriv"] is None
    assert set(bundle.weights) <= {"breadth", "rs", "volume"}
    assert sum(bundle.weights.values()) == pytest.approx(1.0, abs=1e-5)
    assert bundle.composite_score is not None
    assert 0.0 <= bundle.composite_score <= 100.0
    finite = bundle.series.composite[np.isfinite(bundle.series.composite)]
    assert finite.size > 0
    assert np.all((finite >= 0.0) & (finite <= 100.0))
    assert np.isfinite(bundle.series.composite[-1])


def test_derivatives_from_snapshot_affect_heat_and_weights() -> None:
    specs = _alts_four_up_two_down()
    funding = {"BTCUSDT": 0.01}
    oi_usd = {"BTCUSDT": 1e9}
    for base, *_ in specs:
        funding[f"{base}USDT"] = 0.05  # APR ~54.75%
        oi_usd[f"{base}USDT"] = 5e8
    deriv = DerivSnapshot(
        funding_rate_pct=funding,
        mark_price={},
        open_interest={},
        open_interest_usd=oi_usd,
        fetched_at_ms=START,
    )
    raw = make_raw(specs, deriv=deriv)
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.derivatives_heat is not None
    assert bundle.alt_funding_apr_median == pytest.approx(0.05 * 3 * 365)
    assert bundle.btc_funding_apr == pytest.approx(0.01 * 3 * 365)
    assert bundle.alt_funding_spread_apr == pytest.approx((0.05 - 0.01) * 3 * 365)
    assert bundle.alt_oi_share == pytest.approx(3e9 / 4e9, abs=1e-6)
    assert "macro_deriv" in bundle.weights
    assert sum(bundle.weights.values()) == pytest.approx(1.0, abs=1e-5)
    if set(bundle.weights) == set(BASE_WEIGHTS):
        assert bundle.weights["macro_deriv"] == pytest.approx(
            BASE_WEIGHTS["macro_deriv"], abs=1e-6
        )


def test_bundle_is_deterministic() -> None:
    raw = make_raw(_alts_four_up_two_down())
    first = build_altseason_bundle(raw, raw.params)
    second = build_altseason_bundle(raw, raw.params)
    assert first.composite_score == second.composite_score
    assert np.array_equal(
        first.series.composite, second.series.composite, equal_nan=True
    )
    assert first.regime == second.regime
    assert [r.symbol for r in first.rows] == [r.symbol for r in second.rows]


def test_row_returns_are_percentage_points() -> None:
    """+25% ход цены -> ret_* == 25.0 (процентные пункты) и формат '+25.0%'."""
    from app.tools.altseason.format import fmt_pct

    days = 200
    raw = make_raw([("MOVE", "major", 0.0, 1e8, None)], days=days)
    # Плоская цена, кроме последнего дня: +25% за день
    frame = raw.spot_klines["MOVEUSDT"]
    closes = frame["close"].to_numpy(dtype=np.float64).copy()
    closes[-1] = closes[-2] * 1.25
    for _name, bucket in (("spot", raw.spot_klines), ("fut", raw.fut_klines)):
        src = bucket["MOVEUSDT"]
        fixed = pd.DataFrame(
            {
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "quote_volume": src["quote_volume"].to_numpy(dtype=np.float64),
            },
            index=src.index,
        )
        bucket["MOVEUSDT"] = fixed
    bundle = build_altseason_bundle(raw, raw.params)
    row = next(r for r in bundle.rows if r.base_asset == "MOVE")
    # BTC плоский -> относительный ход совпадает с USD-ходом
    assert row.ret_7d_usd == pytest.approx(25.0, abs=1e-6)
    assert row.ret_30d_usd == pytest.approx(25.0, abs=1e-6)
    assert row.ret_90d_usd == pytest.approx(25.0, abs=1e-6)
    assert row.ret_7d_btc == pytest.approx(25.0, abs=1e-6)
    assert row.ret_30d_btc == pytest.approx(25.0, abs=1e-6)
    assert row.ret_90d_btc == pytest.approx(25.0, abs=1e-6)
    assert fmt_pct(row.ret_30d_usd) == "+25.0%"
    assert fmt_pct(row.ret_30d_btc) == "+25.0%"


def test_median_basket_neutralizes_single_coin_outlier() -> None:
    """19 плоских mid-капов + 1 выброс +1000%: индекс ≈100, sub_rs ≈50."""
    specs: list[tuple[str, str, float, float, int | None]] = [
        ("ETH", "major", 0.0, 2e8, None)
    ]
    for i in range(19):
        specs.append((f"MID{i}", "mid", 0.0, 2e7, None))
    specs.append(("MAGMA", "mid", 0.0, 2e7, None))
    raw = make_raw(specs, days=200)
    # MAGMA делает +1000% на последнем дне (10x) — одиночный выброс
    for bucket_key in ("spot_klines", "fut_klines"):
        bucket = getattr(raw, bucket_key)
        frame = bucket["MAGMAUSDT"]
        closes = frame["close"].to_numpy(dtype=np.float64).copy()
        closes[-1] = closes[-2] * 11.0
        bucket["MAGMAUSDT"] = pd.DataFrame(
            {
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "quote_volume": frame["quote_volume"].to_numpy(dtype=np.float64),
            },
            index=frame.index,
        )
    bundle = build_altseason_bundle(raw, raw.params)
    # Арифметическое среднее дало бы ~+50% за день на последнем шаге (и ~1000% в индексе уровней)
    assert bundle.series.midcaps_btc_index[-1] == pytest.approx(100.0, abs=1.0)
    assert bundle.sub_scores["rs"] is not None
    assert bundle.sub_scores["rs"] == pytest.approx(50.0, abs=2.0)
    # ETH-корзина (один плоский ETH) тоже без искажений
    assert bundle.series.majors_btc_index[-1] == pytest.approx(100.0, abs=1e-6)
    assert bundle.series.eth_btc_index[-1] == pytest.approx(100.0, abs=1e-6)


def test_defensive_rotation_when_btc_drops_and_alts_outperform() -> None:
    """BTC -15% за 30D, альты -5% (обгоняют BTC) -> DEFENSIVE_ROTATION."""
    days = 200
    btc = _linear_last30(days, -0.15)
    alt_paths: list[tuple[str, str, np.ndarray]] = []
    for i in range(3):
        alt_paths.append((f"MAJ{i}", "major", _linear_last30(days, -0.05)))
    for i in range(3):
        alt_paths.append((f"MID{i}", "mid", _linear_last30(days, -0.05)))
    raw = make_raw_paths(btc, alt_paths)
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.asi_30d == pytest.approx(100.0)
    assert bundle.regime == Regime.DEFENSIVE_ROTATION
    assert Regime("defensive_rotation") == Regime.DEFENSIVE_ROTATION
    assert bundle.regime_label == "Защитная ротация (BTC падает)"


def test_early_rotation_when_btc_rises_and_alts_lead() -> None:
    """BTC +2% за 30D, 4 альта +12%, 2 альта -5% -> EARLY_ROTATION (не ALTSEASON)."""
    days = 200
    btc = _linear_last30(days, 0.02)
    alt_paths: list[tuple[str, str, np.ndarray]] = [
        ("MAJ0", "major", _linear_last30(days, 0.12)),
        ("MAJ1", "major", _linear_last30(days, 0.12)),
        ("MAJ2", "major", _linear_last30(days, 0.12)),
        ("MID0", "mid", _linear_last30(days, 0.12)),
        ("MID1", "mid", _linear_last30(days, -0.05)),
        ("MID2", "mid", _linear_last30(days, -0.05)),
    ]
    raw = make_raw_paths(btc, alt_paths)
    bundle = build_altseason_bundle(raw, raw.params)
    assert bundle.asi_30d is not None
    assert bundle.asi_30d >= 55.0
    assert bundle.asi_90d is not None and bundle.asi_90d < 75.0
    assert bundle.regime == Regime.EARLY_ROTATION


def test_defensive_rotation_label_and_color() -> None:
    from app.services.altseason.models import REGIME_LABELS
    from app.tools.altseason.format import REGIME_COLORS
    from app.ui.theme import PALETTE

    assert (
        REGIME_LABELS[Regime.DEFENSIVE_ROTATION]
        == "Защитная ротация (BTC падает)"
    )
    assert REGIME_COLORS[Regime.DEFENSIVE_ROTATION] == PALETTE["warn"]
    assert REGIME_COLORS[Regime.DEFENSIVE_ROTATION] != REGIME_COLORS[
        Regime.EARLY_ROTATION
    ]


def test_exact_multiplicative_alt_btc_returns() -> None:
    """Альт +100% в USD при BTC -20% -> точная доходность ALT/BTC = +150%."""
    days = 200
    btc = np.full(days, 100.0)
    btc[-1] = 80.0  # -20%
    alt = np.full(days, 100.0)
    alt[-1] = 200.0  # +100%
    raw = make_raw_paths(btc, [("ALPHA", "major", alt)])
    bundle = build_altseason_bundle(raw, raw.params)
    row = next(r for r in bundle.rows if r.base_asset == "ALPHA")
    assert row.ret_7d_usd == pytest.approx(100.0, abs=1e-6)
    assert row.ret_30d_usd == pytest.approx(100.0, abs=1e-6)
    assert row.ret_90d_usd == pytest.approx(100.0, abs=1e-6)
    # Точное: (2.0 / 0.8) - 1 = 1.5 -> 150.0; арифметическая разность дала бы 120.0
    assert row.ret_7d_btc == pytest.approx(150.0, abs=1e-6)
    assert row.ret_30d_btc == pytest.approx(150.0, abs=1e-6)
    assert row.ret_90d_btc == pytest.approx(150.0, abs=1e-6)
    assert row.ret_30d_btc != pytest.approx(120.0, abs=1.0)
