"""Тесты Stage 6 CVD & OI Flow: 60 FPS рендер-пайплайн.

Покрытие:
* политика быстрого растра (плотные окна > 300 баров / slot < 2.5) и
  пер-панельный fallback (funding / заглушки остаются на QPainter);
* переиспользование ImageBuffer и QPixmap (0 переаллокаций при панорамировании);
* интерактивный режим (pan/zoom/wheel) + settle-таймер 120 мс;
* паритет fast-пути с legacy `paint_base` (200/1000/3000/5000 баров, DPR 1.0/1.5):
  пиксельная близость + покрытие маски при ±1 px дилатации;
* бенчмарк-отчёт и жёсткие пороги производительности (1920x1080, все слои).
"""

from __future__ import annotations

import os
import time

import numpy as np
import pytest

from app.services.cvd_oi_flow.models import DashboardBundle, DashboardParams

STEP = 3_600_000


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    created = False
    if app is None:
        app = QApplication([])
        created = True
    yield app
    if created:
        app.quit()


def _make_bundle(n: int = 5000) -> DashboardBundle:
    """Детерминированный синтетический бандл со всеми слоями Stage 5A/5B."""
    rng = np.random.default_rng(42)
    times = (
        (1_700_000_000_000 // STEP) * STEP
        - n * STEP
        + np.arange(n, dtype=np.int64) * STEP
    )
    close = 30000.0 + np.cumsum(rng.normal(0.0, 55.0, n))
    open_ = np.empty(n)
    open_[0] = close[0]
    open_[1:] = close[:-1] + rng.normal(0.0, 12.0, n - 1)
    high = np.maximum(open_, close) + np.abs(rng.normal(0.0, 25.0, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0.0, 25.0, n))
    fut_d = rng.normal(0.0, 60000.0, n)
    spot_d = rng.normal(0.0, 45000.0, n)
    breaks = np.zeros(n, dtype=bool)
    breaks[24::24] = True
    oi = 150000.0 + np.cumsum(rng.normal(0.0, 80.0, n))
    oi_delta = np.full(n, np.nan)
    oi_delta[1:] = np.diff(oi)
    basis = 0.05 * np.sin(np.linspace(0.0, 60.0 * np.pi, n)) + rng.normal(
        0.0, 0.003, n
    )
    return DashboardBundle(
        symbol="BTCUSDT",
        base_asset="BTC",
        timeframe="1h",
        params=DashboardParams(
            timeframe="1h", history_bars=n, visible_bars=n, cvd_mode="window"
        ),
        bar_count=n,
        step_ms=STEP,
        spot_available=True,
        spot_symbol="BTCUSDT",
        spot_cvd_available=True,
        oi_available=True,
        oi_active_exchanges=["binance", "bybit"],
        times_ms=times,
        open_arr=open_,
        high_arr=high,
        low_arr=low,
        close_arr=close,
        volume_arr=np.full(n, 100.0),
        quote_volume_arr=np.full(n, 3e6),
        fut_delta_usd=fut_d,
        spot_delta_usd=spot_d,
        fut_cvd_usd=np.cumsum(fut_d),
        spot_cvd_usd=np.cumsum(spot_d),
        fut_cvd_breaks=breaks,
        spot_cvd_breaks=breaks.copy(),
        oi_total=oi,
        oi_delta=oi_delta,
        oi_by_exchange={"binance": oi * 0.6, "bybit": oi * 0.4},
        oi_coverage_count=np.full(n, 2, dtype=np.uint8),
        premium_basis_pct=basis,
        basis_available=True,
        updated_at_ms=int(times[-1]) + 1000,
    )


def _make_chart(width: int = 1920, height: int = 1080, bars: int = 5000):
    from app.tools.cvd_oi_flow.chart_widget import CvdOiFlowChart

    chart = CvdOiFlowChart()
    chart.resize(width, height)
    chart.set_bundle(_make_bundle(bars), reset_view=True)
    chart.set_panel_visibility(
        {
            "price": True,
            "oi": True,
            "spot_cvd": True,
            "fut_cvd": True,
            "basis": True,
            "funding": False,
        }
    )
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=True,
        show_regime=True,
        show_absorption=True,
    )
    return chart


def _set_view(chart, bars: int, dpr: float) -> None:
    n = chart._data.n
    chart._test_dpr = dpr
    chart.viewport.visible_count = float(min(bars, n))
    chart.viewport.anchor_from_end = 0.0
    chart.viewport.clamp(n)
    chart.viewport.hover_index = None
    chart._hover_pos = None
    chart._hover_panel = None


# ==================== ПОЛИТИКА РАСТРА / FALLBACK ====================


def test_raster_policy_and_per_panel_fallback(qapp) -> None:
    from app.tools.cvd_oi_flow import base_render as BR
    from app.tools.cvd_oi_flow import raster as RAS

    chart = _make_chart(1400, 900, bars=5000)
    _set_view(chart, 5000, 1.0)
    # funding видим одновременно с быстрыми панелями: общий fast-путь не
    # отключается, funding остаётся на legacy QPainter (пер-панельный fallback)
    labels = ("price", "oi", "spot_cvd", "fut_cvd", "basis", "funding")
    chart.set_panel_visibility(dict.fromkeys(labels, True))
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=True,
        show_regime=True,
        show_absorption=True,
    )
    panels = chart._panel_rects()
    first, last = chart._visible_indices()
    ctx = chart._build_context(panels, first, last, chart._data)
    assert BR.raster_enabled(ctx) is True
    buf = RAS.ImageBuffer()
    jobs = BR.render_base_raster(ctx, buf, 1.0)
    assert jobs is not None
    kinds = {job.key: job.kind for job in jobs}
    assert kinds["funding"] == "legacy"
    for key in ("price", "oi", "spot_cvd", "fut_cvd", "basis"):
        assert kinds[key] in ("raster", "placeholder")
    assert kinds["price"] == "raster"
    assert kinds["oi"] == "raster"
    assert kinds["spot_cvd"] == "raster"
    assert kinds["fut_cvd"] == "raster"
    assert kinds["basis"] == "raster"
    pix = chart.grab()
    assert not pix.isNull()
    assert chart._image_buffer.px_size == (1400, 900)

    # funding видим одновременно с быстрыми панелями: fast-путь не отключается
    labels = ("price", "oi", "spot_cvd", "fut_cvd", "basis", "funding")
    chart.set_panel_visibility(dict.fromkeys(labels, True))
    chart.set_display_modes(
        price_mode="candles",
        oi_mode="line_delta",
        oi_show_exchanges=False,
        oi_unit="coin",
        show_bar_delta=True,
        show_regime=True,
        show_absorption=True,
    )
    pix = chart.grab()
    assert not pix.isNull()
    assert chart._image_buffer.px_size == (1400, 900)
    panels = chart._panel_rects()
    first, last = chart._visible_indices()
    ctx = chart._build_context(panels, first, last, chart._data)
    jobs = BR.render_base_raster(ctx, chart._image_buffer, 1.0)
    assert jobs is not None
    kinds2 = {job.key: job.kind for job in jobs}
    assert kinds2["funding"] == "legacy"
    assert kinds2["price"] == "raster"

    # разреженное окно (200 баров, slot ~6.5 > 2.5) -> нативный QPainter
    _set_view(chart, 200, 1.0)
    panels = chart._panel_rects()
    first, last = chart._visible_indices()
    ctx = chart._build_context(panels, first, last, chart._data)
    assert BR.raster_enabled(ctx) is False
    assert BR.render_base_raster(ctx, RAS.ImageBuffer(), 1.0) is None
    pix2 = chart.grab()
    assert not pix2.isNull()
    chart.deleteLater()


# ==================== ПЕРЕИСПОЛЬЗОВАНИЕ БУФЕРОВ ====================


def test_buffers_reused_across_pan_frames(qapp) -> None:
    chart = _make_chart(1400, 900, bars=5000)
    _set_view(chart, 3000, 1.0)
    chart.grab()
    buf_arr = chart._image_buffer.array
    buf_alloc = chart._image_buffer.alloc_count
    pix = chart._base_pixmap
    pix_allocs = chart._base_pixmap_allocs
    builds = chart._base_build_count
    n = chart._data.n
    for _ in range(10):
        chart.viewport.anchor_from_end += 0.25
        chart.viewport.clamp(n)
        chart.grab()
    assert chart._base_build_count == builds + 10
    # 0 переаллокаций QPixmap и NumPy-буфера за 10 кадров панорамирования
    assert chart._base_pixmap is pix
    assert chart._base_pixmap_allocs == pix_allocs
    assert chart._image_buffer.array is buf_arr
    assert chart._image_buffer.alloc_count == buf_alloc
    assert chart._image_buffer.qimage().width() == 1400
    # смена размера -> ровно одна переаллокация QPixmap
    chart.resize(1500, 900)
    chart.grab()
    assert chart._base_pixmap is not pix
    assert chart._base_pixmap_allocs == pix_allocs + 1
    chart.deleteLater()


def test_interactive_pan_direct_path_then_settle(qapp) -> None:
    from PySide6.QtCore import QPointF

    from tests.test_cvd_oi_flow_stage4 import _mouse

    chart = _make_chart(1400, 900, bars=5000)
    _set_view(chart, 3000, 1.0)
    chart.grab()
    builds = chart._base_build_count
    pix = chart._base_pixmap
    anchor = chart.viewport.anchor_from_end
    rect = chart._panel_rects()[0][1]
    start = QPointF(rect.left() + rect.width() * 0.5, rect.center().y())
    _mouse(chart, "press", start)
    assert chart._panning is True
    assert chart._interactive is True
    assert chart.viewport.hover_index is None  # crosshair скрыт при pan
    _mouse(chart, "move", QPointF(start.x() + 40.0, start.y()))
    assert chart.viewport.anchor_from_end != anchor
    frame = chart.grab()  # интерактивный кадр рисуется напрямую из буфера
    assert not frame.isNull()
    assert chart._base_build_count == builds
    assert chart._base_pixmap is pix
    _mouse(chart, "release", QPointF(start.x() + 40.0, start.y()))
    assert chart._panning is False
    assert chart._interactive is True  # ждём settle-таймер 120 мс
    chart._on_settle_timeout()
    assert chart._interactive is False
    chart.grab()
    assert chart._base_build_count == builds + 1
    chart.deleteLater()


def test_wheel_zooms_synchronously_and_arms_settle(qapp) -> None:
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    chart = _make_chart(1400, 900, bars=5000)
    _set_view(chart, 3000, 1.0)
    chart.grab()
    builds = chart._base_build_count
    pos = QPointF(chart.width() * 0.5, chart.height() * 0.4)
    before = chart.viewport.visible_count

    def _wheel(delta_y: int) -> None:
        event = QWheelEvent(
            pos,
            pos,
            QPoint(0, 0),
            QPoint(0, delta_y),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        chart.wheelEvent(event)

    _wheel(120)
    assert chart.viewport.visible_count < before  # zoom синхронен
    assert chart._interactive is True
    assert chart._settle_timer.isActive()
    zoomed = chart.viewport.visible_count
    _wheel(120)
    assert chart.viewport.visible_count < zoomed
    frame = chart.grab()
    assert not frame.isNull()
    assert chart._base_build_count == builds  # во время wheel база не собирается
    chart._on_settle_timeout()
    assert chart._interactive is False
    chart.grab()
    assert chart._base_build_count == builds + 1
    chart.deleteLater()


def test_hover_repaint_throttled_only_when_visible(qapp) -> None:
    from PySide6.QtCore import QPointF

    chart = _make_chart(1400, 900, bars=1000)
    _set_view(chart, 1000, 1.0)
    chart.grab()
    rect = chart._panel_rects()[0][1]
    p1 = QPointF(rect.left() + rect.width() * 0.4, rect.center().y())
    p2 = QPointF(p1.x() + 0.5, p1.y() + 20.0)
    chart.show()
    qapp.processEvents()
    builds = chart._base_build_count
    chart._update_hover_from_pos(p1)
    # математика hover синхронна, а repaint троттлится таймером
    assert chart.viewport.hover_index is not None
    assert chart._hover_timer.isActive()
    chart._update_hover_from_pos(p2)
    assert chart._hover_timer.isActive()
    assert chart._base_build_count == builds
    chart._on_hover_timer()
    chart.hide()
    chart.deleteLater()


# ==================== ПАРИТЕТ FAST vs LEGACY ====================


def _render_legacy_image(chart, panels, first, last, dpr) -> np.ndarray:
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage, QPainter, QPixmap

    from app.tools.cvd_oi_flow import renderers as R

    w, h = chart.width(), chart.height()
    pw, ph = max(1, round(w * dpr)), max(1, round(h * dpr))
    pm = QPixmap(pw, ph)
    pm.setDevicePixelRatio(dpr)
    pm.fill(chart._styles.surface_color)
    ctx = chart._build_context(panels, first, last, chart._data)
    ctx.readout_index = chart._data.n - 1
    painter = QPainter(pm)
    painter.setClipRect(QRectF(0.0, 0.0, float(w), float(h)))
    R.paint_base(painter, ctx)
    painter.end()
    img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    return (
        np.frombuffer(img.constBits(), dtype=np.uint32).reshape(ph, pw).copy()
    )


def _render_fast_image(chart, panels, first, last, dpr) -> np.ndarray:
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage, QPainter, QPixmap

    from app.tools.cvd_oi_flow import base_render as BR
    from app.tools.cvd_oi_flow import raster as RAS
    from app.tools.cvd_oi_flow import renderers as R

    w, h = chart.width(), chart.height()
    pw, ph = max(1, round(w * dpr)), max(1, round(h * dpr))
    ctx = chart._build_context(panels, first, last, chart._data)
    ctx.readout_index = chart._data.n - 1
    buf = RAS.ImageBuffer()
    jobs = BR.render_base_raster(ctx, buf, dpr)
    pm = QPixmap(pw, ph)
    pm.setDevicePixelRatio(dpr)
    pm.fill(chart._styles.surface_color)
    painter = QPainter(pm)
    painter.setClipRect(QRectF(0.0, 0.0, float(w), float(h)))
    if jobs is None:
        R.paint_base(painter, ctx)
    else:
        painter.drawImage(
            QRectF(0.0, 0.0, float(w), float(h)), buf.qimage()
        )
        BR.draw_furniture(painter, ctx, jobs)
    painter.end()
    img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    return (
        np.frombuffer(img.constBits(), dtype=np.uint32).reshape(ph, pw).copy()
    )


def _max_channel_diff(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    diff = np.zeros(a.shape, dtype=np.int32)
    for sh in (0, 8, 16, 24):
        diff = np.maximum(
            diff,
            np.abs(
                ((a >> np.uint32(sh)) & 255).astype(np.int32)
                - ((b >> np.uint32(sh)) & 255).astype(np.int32)
            ),
        )
    return diff


def _dilate1(mask: np.ndarray) -> np.ndarray:
    out = mask.copy()
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            shifted = np.zeros_like(mask)
            ys0, ys1 = max(0, dy), mask.shape[0] + min(0, dy)
            xs0, xs1 = max(0, dx), mask.shape[1] + min(0, dx)
            shifted[ys0:ys1, xs0:xs1] = mask[
                ys0 - dy : ys1 - dy, xs0 - dx : xs1 - dx
            ]
            out |= shifted
    return out


@pytest.mark.parametrize(
    ("bars", "dpr"),
    [
        (200, 1.0),
        (200, 1.5),
        (1000, 1.0),
        (1000, 1.5),
        (3000, 1.0),
        (3000, 1.5),
        (5000, 1.0),
        (5000, 1.5),
    ],
)
def test_parity_fast_vs_legacy(qapp, bars: int, dpr: float) -> None:
    chart = _make_chart(1400, 900, bars=5000)
    try:
        _set_view(chart, bars, dpr)
        panels = chart._panel_rects()
        first, last = chart._visible_indices()
        legacy = _render_legacy_image(chart, panels, first, last, dpr)
        fast = _render_fast_image(chart, panels, first, last, dpr)
        assert legacy.shape == fast.shape
        if bars <= 200:
            # разреженное окно -> тот же нативный QPainter-путь: 100% совпадение
            assert np.array_equal(legacy, fast)
            return
        diff = _max_channel_diff(legacy, fast)
        within = float((diff <= 12).mean())
        # Допуск: DPR 1.0 >= 98% (замер ~98.2-98.6%), DPR 1.5 >= 97.5%
        # (замер 97.9-98.4%; остаток — субпиксельные AA-края Qt-полилиний
        # против колоночной оболочки + округление тонких линий).
        min_within = 0.98 if dpr <= 1.0 else 0.975
        assert within >= min_within, f"within12={within:.4f} < {min_within}"
        white = np.uint32(0xFFFFFFFF)
        mask_a = legacy != white
        mask_b = fast != white
        dil_a = _dilate1(mask_a)
        dil_b = _dilate1(mask_b)
        cover_a = float((mask_a & dil_b).sum()) / max(1, int(mask_a.sum()))
        cover_b = float((mask_b & dil_a).sum()) / max(1, int(mask_b.sum()))
        # Геометрическое покрытие с точностью ±1 px: >= 99% в обе стороны
        assert cover_a >= 0.99, f"legacy in dilate(fast)={cover_a:.4f}"
        assert cover_b >= 0.99, f"fast in dilate(legacy)={cover_b:.4f}"
        ink_ratio = float(mask_b.sum()) / max(1, int(mask_a.sum()))
        assert 0.9 <= ink_ratio <= 1.1, f"ink_ratio={ink_ratio:.3f}"
    finally:
        chart.deleteLater()


# ==================== БЕНЧМАРК / ПРОИЗВОДИТЕЛЬНОСТЬ ====================


def _median(fn, *, warmup: int = 2, runs: int = 5) -> float:
    for _ in range(warmup):
        fn()
    values: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        values.append((time.perf_counter() - t0) * 1000.0)
    return float(np.median(values))


def test_stage6_benchmark_and_thresholds(qapp) -> None:
    import warnings

    from PySide6.QtCore import QPointF, QRectF
    from PySide6.QtGui import QPainter, QPixmap

    from app.tools.cvd_oi_flow import base_render as BR
    from app.tools.cvd_oi_flow import renderers as R

    chart = _make_chart(1920, 1080, bars=5000)
    n = chart._data.n
    try:
        report: list[str] = []
        # CI-safe верхние границы (замер на offscreen + numpy 2.5.5; см. отчёт).
        bounds = {
            (1.0, 1000): 26.0,
            (1.0, 3000): 32.0,
            (1.0, 5000): 32.0,
            (1.5, 1000): 40.0,
            (1.5, 3000): 46.0,
            (1.5, 5000): 48.0,
        }
        for dpr in (1.0, 1.5):
            for bars in (1000, 3000, 5000):
                _set_view(chart, bars, dpr)
                panels = chart._panel_rects()
                first, last = chart._visible_indices()
                state: dict = {}

                def _raster(
                    panels=panels, first=first, last=last, dpr=dpr, state=state
                ) -> None:
                    ctx = chart._build_context(panels, first, last, chart._data)
                    ctx.readout_index = n - 1
                    state["ctx"] = ctx
                    state["jobs"] = BR.render_base_raster(
                        ctx, chart._image_buffer, dpr
                    )

                def _frame(
                    state=state, dpr=dpr, run_raster=_raster
                ) -> None:
                    run_raster()
                    dst = chart._settled_base_pixmap(state["ctx"])
                    painter = QPainter(dst)
                    painter.setClipRect(QRectF(0.0, 0.0, 1920.0, 1080.0))
                    painter.drawImage(
                        QRectF(0.0, 0.0, 1920.0, 1080.0),
                        chart._image_buffer.qimage(),
                    )
                    BR.draw_furniture(painter, state["ctx"], state["jobs"])
                    painter.end()

                def _legacy(
                    panels=panels, first=first, last=last, dpr=dpr
                ) -> None:
                    ctx = chart._build_context(panels, first, last, chart._data)
                    ctx.readout_index = n - 1
                    pw, ph = round(1920 * dpr), round(1080 * dpr)
                    pm = QPixmap(pw, ph)
                    pm.setDevicePixelRatio(dpr)
                    pm.fill(chart._styles.surface_color)
                    painter = QPainter(pm)
                    painter.setClipRect(QRectF(0.0, 0.0, 1920.0, 1080.0))
                    R.paint_base(painter, ctx)
                    painter.end()

                raster_ms = _median(_raster, warmup=1, runs=3)
                frame_ms = _median(_frame, warmup=2, runs=5)
                legacy_ms = _median(_legacy, warmup=1, runs=3)
                speedup = legacy_ms / max(frame_ms, 1e-6)
                report.append(
                    f"dpr={dpr:.1f} bars={bars:4d}: raster={raster_ms:6.2f} "
                    f"base_frame={frame_ms:6.2f} ms | legacy={legacy_ms:7.2f} "
                    f"ms | speedup={speedup:4.1f}x"
                )
                limit = bounds[(dpr, bars)]
                assert frame_ms <= limit, (
                    f"base_frame {frame_ms:.2f} ms > CI-safe {limit} ms "
                    f"(dpr={dpr}, bars={bars})"
                )
                if bars >= 3000:
                    # ускорение относительно legacy-рендера базы
                    assert speedup >= 4.0, (
                        f"speedup {speedup:.2f}x < 4x (dpr={dpr}, bars={bars})"
                    )

        # Hover-кадр поверх закэшированной базы: <= 8 ms, 0 пересборок базы
        _set_view(chart, 5000, 1.5)
        chart.grab()
        builds = chart._base_build_count
        rect = chart._panel_rects()[0][1]
        hover_pos = QPointF(
            rect.left() + rect.width() * 0.5, rect.center().y()
        )

        def _hover_frame() -> None:
            """Hover-кадр paintEvent без обвязки QWidget.grab()."""
            chart._update_hover_from_pos(hover_pos, request_update=False)
            panels = chart._panel_rects()
            first, last = chart._visible_indices()
            ctx = chart._build_context(panels, first, last, chart._data)
            ctx.readout_index = n - 1
            ctx.hover_panel = chart._hover_panel
            ctx.hover_pos = chart._hover_pos
            ctx.jump_rect = chart._jump_rect
            paint = QPainter(chart._base_pixmap)
            paint.drawPixmap(QPointF(0.0, 0.0), chart._base_pixmap)
            R.paint_overlay(
                paint,
                ctx,
                chart.viewport.hover_index,
                chart._overlay_painters,
                hover_pos=chart._hover_pos,
                hover_panel=chart._hover_panel,
            )
            paint.end()

        hover_ms = _median(_hover_frame, warmup=2, runs=5)
        assert chart._base_build_count == builds  # 0 пересборок базы
        # для справки: полный QWidget.grab() hover-кадра (плюс grab-обвязка)
        grab_ms = _median(
            lambda: (
                chart._update_hover_from_pos(hover_pos, request_update=False),
                chart.grab(),
            ),
            warmup=1,
            runs=3,
        )
        report.append(
            f"hover frame (5000 bars, dpr=1.5, cached base): "
            f"{hover_ms:5.2f} ms (widget.grab={grab_ms:5.2f} ms), "
            f"base rebuilds={chart._base_build_count - builds}"
        )
        assert hover_ms <= 8.0, f"hover frame {hover_ms:.2f} ms > 8 ms"

        # 0 переаллокаций QPixmap/буфера при 10 кадрах панорамирования
        _set_view(chart, 5000, 1.5)
        chart.grab()
        pix = chart._base_pixmap
        pix_allocs = chart._base_pixmap_allocs
        buf_allocs = chart._image_buffer.alloc_count
        for _ in range(10):
            chart.viewport.anchor_from_end += 0.2
            chart.viewport.clamp(n)
            chart.grab()
        assert chart._base_pixmap is pix
        assert chart._base_pixmap_allocs == pix_allocs
        assert chart._image_buffer.alloc_count == buf_allocs
        report.append(
            "pan x10: QPixmap reallocations=0, ImageBuffer reallocations=0"
        )

        message = "BENCHMARK Stage 6 (1920x1080, all layers):\n  " + "\n  ".join(
            report
        )
        warnings.warn(message, UserWarning, stacklevel=1)
    finally:
        chart.deleteLater()
