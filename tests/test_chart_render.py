"""Тесты рендера графика OI Regime: LOD, QPixmap-кэш и offscreen-бенчмарк."""

from __future__ import annotations

import math
import os
import statistics
import subprocess
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from app.services.oi_regime.models import (
    CandleBar,
    MultiBarZone,
    RegimeBundle,
    RegimeParams,
    TrapLevel,
)
from app.tools.oi_regime.chart import geometry, lod
from app.tools.oi_regime.chart_widget import OIRegimeChart


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_bar(index: int, *, live: bool = False, anomaly: bool = False) -> CandleBar:
    base = 100.0 + math.sin(index / 13.0) * 4.0
    open_price = base
    close_price = base + math.cos(index / 7.0) * 0.8
    high = max(open_price, close_price) + 0.5
    low = min(open_price, close_price) - 0.5
    open_time = 1_700_000_000_000 + index * 3_600_000
    z_doi = math.sin(index / 5.0) * 3.2 if anomaly else math.sin(index / 9.0) * 0.7
    z_fut = math.cos(index / 6.0) * 2.6 if anomaly else math.cos(index / 8.0) * 0.6
    return CandleBar(
        open_time_ms=open_time,
        close_time_ms=open_time + 3_600_000 - 1,
        open=open_price,
        high=high,
        low=low,
        close=close_price,
        volume_base=1000.0,
        taker_buy_base=500.0,
        fut_delta=math.sin(index / 4.0) * 20.0,
        spot_available=True,
        spot_delta=math.sin(index / 4.0) * 10.0,
        delta_oi_total=50.0 if anomaly else 5.0,
        is_live=live,
        live_start_estimated=False,
        is_warmup=False,
        has_oi=True,
        z_doi=z_doi,
        z_fut_delta=z_fut,
        z_spot_delta=math.sin(index / 4.0) * 1.5,
        regime_key="LONG_BUILD" if anomaly else None,
        regime_label="Покупатель набирает позицию" if anomaly else None,
        marker="▲ L+" if anomaly else None,
        color="#10B981" if anomaly else None,
        is_anomaly=anomaly,
        is_absorption=anomaly and (index // 20) % 10 == 0,
        absorption_side="SHORT_TRAP" if anomaly and (index // 20) % 20 == 0 else None,
        absorption_reason="тест" if anomaly and (index // 20) % 10 == 0 else None,
        spot_status="SYNC",
        delta_oi_pct=0.2,
        atr14=1.5,
        atr14_pct=1.4,
        live_progress=0.4 if live else 1.0,
    )


def _make_bundle(count: int = 3000) -> RegimeBundle:
    bars = [
        _make_bar(index, live=(index == count - 1), anomaly=(index % 20 == 0))
        for index in range(count)
    ]
    params = RegimeParams(visible_bars=count)
    zones = []
    for start in range(200, count - 600, 400):
        segment = bars[start : start + 21]
        zones.append(
            MultiBarZone(
                start_index=start,
                end_index=start + 20,
                start_time_ms=bars[start].open_time_ms,
                end_time_ms=bars[start + 20].close_time_ms,
                regime_key="LONG_BUILD",
                regime_label="Покупатель набирает позицию",
                color="#10B981",
                bar_count=21,
                sum_delta_oi=100.0,
                sum_delta_oi_pct=1.2,
                sum_fut_delta=200.0,
                peak_z_doi=3.0,
                peak_z_delta=2.5,
                price_low=min(bar.low for bar in segment),
                price_high=max(bar.high for bar in segment),
                subtype="flat",
            )
        )
    levels = []
    for start in (50, 500, 1500, 2500):
        if start + 5 > count:
            continue
        segment = bars[start : start + 5]
        low = min(bar.low for bar in segment)
        high = max(bar.high for bar in segment)
        levels.append(
            TrapLevel(
                start_index=start,
                end_index=count - 1,
                open_time_ms=bars[start].open_time_ms,
                price_low=low,
                price_high=high,
                price_mid=(low + high) / 2.0,
                side="SUPPORT",
                regime_key="ABSORPTION_SHORT_TRAP" if start % 2 else "LONG_BUILD",
                strength=3.0,
            )
        )
    return RegimeBundle(
        symbol="BTCUSDT",
        base_asset="BTC",
        timeframe="1h",
        params=params,
        bars=bars,
        multi_zones=zones,
        trap_levels=levels,
        oi_unavailable_before_index=120,
        spot_available=True,
    )


_render_surface: QImage | None = None


def _render_frame(chart: OIRegimeChart) -> QImage:
    global _render_surface
    if _render_surface is None or _render_surface.size() != chart.size():
        _render_surface = QImage(chart.size(), QImage.Format.Format_ARGB32_Premultiplied)
    chart.render(_render_surface)
    return _render_surface



# ==================== LOD ====================


def test_lod_module_does_not_need_qt() -> None:
    code = (
        "import sys; import app.tools.oi_regime.chart.lod as lod; "
        "assert 'PySide6' not in sys.modules, 'lod pulled Qt'; "
        "assert lod.should_use_lod(3000, 1000)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_pixel_bucketing_aggregates_candles_and_z() -> None:
    bars = [_make_bar(index) for index in range(3000)]
    width = 1000.0
    slot = width / len(bars)
    assert lod.should_use_lod(len(bars), width) is True
    assert lod.should_use_lod(100, width) is False

    buckets = lod.bucket_candles(
        bars, 0, len(bars) - 1, 0.0, width, start=0.0, slot=slot
    )
    # Число примитивов не превышает ширину экрана
    assert 0 < len(buckets) <= int(math.ceil(width))
    # Агрегаты корректны: max(high)/min(low) по столбцу
    total_count = sum(bucket.count for bucket in buckets)
    assert total_count == len(bars)
    max_high = max(bucket.high for bucket in buckets)
    min_low = min(bucket.low for bucket in buckets)
    assert max_high == pytest.approx(max(bar.high for bar in bars))
    assert min_low == pytest.approx(min(bar.low for bar in bars))

    z_buckets = lod.bucket_z_extremes(
        bars, 0, len(bars) - 1, "z_doi", 0.0, width, start=0.0, slot=slot
    )
    assert 0 < len(z_buckets) <= int(math.ceil(width))
    assert max(abs(bucket.value) for bucket in z_buckets) == pytest.approx(
        max(abs(bar.z_doi) for bar in bars)
    )

    # Сжатие индексов до одного на пиксель
    compressed = lod.compress_by_pixel(
        list(range(len(bars))), width, start=0.0, slot=slot
    )
    assert len(compressed) <= int(math.ceil(width))


# ==================== КЭШ QPIXMAP ====================


def test_crosshair_repaint_does_not_rebuild_static_cache(qapp) -> None:
    chart = OIRegimeChart()
    chart.resize(1200, 720)
    chart.set_bundle(_make_bundle(3000), reset_view=True)
    chart._visible_count = 3000.0
    chart._anchor_from_end = 0.0
    chart._clamp_view()

    _render_frame(chart)
    assert chart.cache_build_count == 1
    assert chart._cache_pixmap is not None

    # Движение crosshair в пределах того же viewport — cache hit
    chart._hover_index = 1500
    chart._hover_pos = QPointF(400.0, 200.0)
    _render_frame(chart)
    _render_frame(chart)
    assert chart.cache_build_count == 1
    assert chart.cache_hit_count >= 2

    # Смена viewport инвалидирует статический кэш
    chart._visible_count = 1500.0
    chart._anchor_from_end = 0.0
    chart._clamp_view()
    _render_frame(chart)
    assert chart.cache_build_count == 2


def test_render_benchmark_3000_bars_all_visible(qapp) -> None:
    chart = OIRegimeChart()
    # Реалистичная область графика для окна 1366–1920 px (без сайдбара и ленты)
    chart.resize(1100, 700)
    chart.set_bundle(_make_bundle(3000), reset_view=True)
    chart._visible_count = 3000.0
    chart._anchor_from_end = 0.0
    chart._clamp_view()
    assert chart._visible_indices() == (0, 2999)

    # Прогрев (шрифты/QPixmap) не учитываем в замерах
    _render_frame(chart)

    full_times: list[float] = []
    for _ in range(7):
        chart.invalidate_cache()
        started = time.perf_counter()
        _render_frame(chart)
        full_times.append((time.perf_counter() - started) * 1000.0)
    full_median = statistics.median(full_times)

    chart._hover_index = 1700
    chart._hover_pos = QPointF(700.0, 300.0)
    _render_frame(chart)
    hits_before = chart.cache_hit_count
    builds_before = chart.cache_build_count
    cross_times: list[float] = []
    for offset in range(7):
        chart._hover_pos = QPointF(500.0 + offset * 3.0, 300.0 + offset)
        started = time.perf_counter()
        _render_frame(chart)
        cross_times.append((time.perf_counter() - started) * 1000.0)
    cross_median = statistics.median(cross_times)
    assert chart.cache_build_count == builds_before
    assert chart.cache_hit_count > hits_before

    # Критерии приёмки: полный кадр 3000 баров < 20 мс, crosshair < 3 мс.
    print(
        f"[benchmark 3000 bars] full={full_median:.2f} ms, "
        f"crosshair={cross_median:.2f} ms"
    )
    assert full_median < 20.0, f"full frame {full_median:.2f} ms"
    assert cross_median < 3.0, f"crosshair {cross_median:.2f} ms"


def test_live_price_tag_axis_has_room(qapp) -> None:
    chart = OIRegimeChart()
    chart.resize(1200, 720)
    chart.set_bundle(_make_bundle(300), reset_view=True)
    # Правая ось должна быть шире старого фиксированного отступа 70 px
    assert chart._right_axis_px() > 70.0
    rect, _z = chart._rects()
    assert chart.width() - rect.right() >= chart._right_axis_px() - 1.0

    # geometry сохраняет обратную совместимость по умолчанию
    price, _z, _ribbon = geometry.layout_rects(
        1200.0, 800.0, show_zscore=False, show_multi_bar=False
    )
    assert price.right() == pytest.approx(1200.0 - 70.0)
    wide, _z, _ribbon = geometry.layout_rects(
        1200.0,
        800.0,
        show_zscore=False,
        show_multi_bar=False,
        right_axis_width=110.0,
    )
    assert wide.right() == pytest.approx(1200.0 - 110.0)
