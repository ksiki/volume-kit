"""Юнит-тесты быстрого NumPy-растеризатора Stage 6 (raster.py + LOD-хелперы).

Проверяются: точная целочисленная alpha-формула blend, LUT-группировка по
цветам, правило Qt для тонких линий (1–2 device px при DPR 1.5), гэп-фри
колоночная оболочка линии (сшивка крутых скачков + интерполяция пропусков),
векторные LOD-хелперы (regime/absorption), переиспользование ImageBuffer и
SourceOver-композит premultiplied-слоя поверх сетки.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

from app.tools.cvd_oi_flow import lod
from app.tools.cvd_oi_flow import raster as R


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


def _buf(w: int = 32, h: int = 24, color: int = 0) -> np.ndarray:
    arr = np.empty((h, w), dtype=np.uint32)
    arr[:, :] = np.uint32(color)
    return arr


def _blend(src, dst, a):
    return (int(src) * int(a) + int(dst) * (255 - int(a))) // 255


def test_fill_spans_opaque_and_empty():
    buf = _buf(16, 10)
    R.fill_spans(
        buf,
        np.array([2, 4]),
        np.array([1, 3]),
        np.array([4, 6]),
        np.uint32(0xFF112233),
    )
    for y in range(1, 4):
        assert int(buf[y, 2]) == 0xFF112233
    assert int(buf[4, 2]) == 0
    for y in range(3, 6):
        assert int(buf[y, 4]) == 0xFF112233
    assert int(buf[2, 4]) == 0
    R.fill_spans(
        buf, np.array([2]), np.array([5]), np.array([5]), np.uint32(0xFFFFFFFF)
    )
    assert int(buf[5, 2]) == 0
    R.fill_spans(
        buf,
        np.array([], dtype=np.int64),
        np.array([]),
        np.array([]),
        np.uint32(1),
    )


def test_blend_spans_exact_integer_formula():
    dst = 0xFF0F172A
    buf = _buf(8, 8, dst)
    R.blend_spans(
        buf, np.array([1]), np.array([2]), np.array([5]), (34, 197, 94), 85
    )
    want = (
        (255 << 24)
        | (_blend(34, (dst >> 16) & 255, 85) << 16)
        | (_blend(197, (dst >> 8) & 255, 85) << 8)
        | _blend(94, dst & 255, 85)
    )
    for y in range(2, 5):
        assert int(buf[y, 1]) == want
    assert int(buf[1, 1]) == dst
    assert int(buf[5, 1]) == dst


def test_blend_spans_per_column_color_grouping():
    dst = 0xFFFFFFFF
    buf = _buf(8, 6, dst)
    rgb = np.array([[200, 10, 10], [10, 180, 10]], dtype=np.int64)
    R.blend_spans(
        buf, np.array([1, 3]), np.array([1, 1]), np.array([4, 4]), rgb, 128
    )
    up = int(buf[2, 1])
    dn = int(buf[2, 3])
    assert ((up >> 16) & 255, (up >> 8) & 255, up & 255) == (
        _blend(200, 255, 128),
        _blend(10, 255, 128),
        _blend(10, 255, 128),
    )
    assert ((dn >> 16) & 255, (dn >> 8) & 255, dn & 255) == (
        _blend(10, 255, 128),
        _blend(180, 255, 128),
        _blend(10, 255, 128),
    )


def test_draw_hline_dash_and_origin_phase():
    buf = _buf(30, 4)
    R.draw_hline(buf, 1, 0, 30, (255, 0, 0), dash=4, gap=2)
    row = [int(buf[1, c] != 0) for c in range(12)]
    assert row == [1, 1, 1, 1, 0, 0, 1, 1, 1, 1, 0, 0]
    buf2 = _buf(30, 4)
    R.draw_hline(buf2, 1, 0, 30, (255, 0, 0), dash=4, gap=2, origin=2.0)
    row2 = [int(buf2[1, c] != 0) for c in range(12)]
    assert row2 == [0, 0, 1, 1, 1, 1, 0, 0, 1, 1, 1, 1]


def test_draw_vlines_dashed_and_blend_columns_rect():
    buf = _buf(10, 12)
    R.draw_vlines_dashed(
        buf, np.array([2, 2, 5]), 0, 12, (0, 255, 0), dash=2, gap=2
    )
    col2 = [int(buf[y, 2] != 0) for y in range(8)]
    assert col2 == [1, 1, 0, 0, 1, 1, 0, 0]
    assert any(int(buf[y, 5] != 0) for y in range(4))
    assert all(int(buf[y, 3]) == 0 for y in range(12))
    base = 0xFF204060
    buf2 = _buf(6, 4, base)
    R.blend_columns_rect(buf2, np.array([1, 3]), 1, 3, (255, 0, 0), 85)
    want = (
        (255 << 24)
        | (_blend(255, (base >> 16) & 255, 85) << 16)
        | (_blend(0, (base >> 8) & 255, 85) << 8)
        | _blend(0, base & 255, 85)
    )
    for y in (1, 2):
        assert int(buf2[y, 1]) == want
        assert int(buf2[y, 3]) == want
    assert int(buf2[y, 2]) == base
    assert int(buf2[0, 1]) == base
    assert int(buf2[3, 1]) == base


def test_fill_rect_blend_and_opaque():
    base = 0xFF102030
    buf = _buf(8, 8, base)
    R.fill_rect(buf, 2, 5, 3, 6, (250, 120, 10), 45)
    for y in range(3, 6):
        for x in range(2, 5):
            got = int(buf[y, x])
            assert (got >> 16) & 255 == _blend(250, (base >> 16) & 255, 45)
            assert (got >> 8) & 255 == _blend(120, (base >> 8) & 255, 45)
            assert got & 255 == _blend(10, base & 255, 45)
    assert int(buf[2, 2]) == base
    R.fill_rect(buf, -5, 100, -5, 100, (1, 2, 3), 255)
    assert int(buf[0, 0]) == int(R.pack_argb((1, 2, 3)))
    assert int(buf[7, 7]) == int(R.pack_argb((1, 2, 3)))


def test_fill_diamonds_and_fill_circle():
    base = 0xFF000000
    buf = _buf(20, 20, base)
    R.fill_diamonds(buf, np.array([10]), np.array([10]), (255, 0, 0), 235, 3.2)
    ink = buf != base
    assert ink.sum() > 15
    # r_int = round(3.2) = 3: строки 7..13, центр/полюса окрашены
    assert ink[10, 10] and ink[7, 10] and ink[13, 10]
    assert ink[10, 7] and ink[10, 13]
    assert not ink[7, 7] and not ink[13, 13]
    buf2 = _buf(20, 20, base)
    R.fill_circle(
        buf2, np.array([10]), np.array([10]), (0, 255, 0), 2.5, alpha=255
    )
    ink2 = buf2 != base
    assert ink2[10, 10] and ink2[8, 10] and ink2[12, 10]
    assert ink2.sum() > 12


def test_thin_line_spans_matches_qt_rule():
    assert R.thin_line_spans(10.0, 1.0) == (10, 11)
    assert R.thin_line_spans(10.9, 1.0) == (10, 11)
    assert R.thin_line_spans(11.0, 1.0) == (11, 12)
    # width=1.5 (DPR 1.5, перо 1 logical px): 1–2 строки по покрытию >= 50%
    assert R.thin_line_spans(15.0, 1.5) == (14, 16)
    assert R.thin_line_spans(15.15, 1.5) == (14, 16)
    assert R.thin_line_spans(15.3, 1.5) == (15, 16)
    assert R.thin_line_spans(15.6, 1.5) == (15, 16)
    assert R.thin_line_spans(15.75, 1.5) == (15, 17)
    assert R.thin_line_spans(16.2, 1.5) == (15, 17)
    assert R.thin_line_spans(16.35, 1.5) == (16, 17)
    assert R.thin_line_spans(16.5, 1.5) == (16, 17)


def test_column_envelope_bridges_steep_jump():
    xs = np.array([0.0, 1.0, 2.0, 3.0])
    ys = np.array([10.0, 10.0, 100.0, 100.0])
    env = lod.column_envelope(xs, ys)
    assert env.cols.tolist() == [0, 1, 2, 3]
    # скачок между колонками 1 и 2 сшит серединой mid = 55
    assert env.ymax[1] == pytest.approx(55.0)
    assert env.ymin[2] == pytest.approx(55.0)
    # соседние колонки перекрываются по вертикали -> нет разрывов «пунктиром»
    for i in range(env.cols.size - 1):
        assert env.cols[i + 1] - env.cols[i] == 1
        assert min(env.ymax[i], env.ymax[i + 1]) >= max(
            env.ymin[i], env.ymin[i + 1]
        )


def test_column_envelope_interpolates_gaps_and_breaks():
    xs = np.array([0.5, 4.5, 5.5])
    ys = np.array([0.0, 40.0, 50.0])
    env = lod.column_envelope(xs, ys)
    # пропущенные колонки 1..3 заполнены -> ноль горизонтальных разрывов
    assert env.cols.tolist() == [0, 1, 2, 3, 4, 5]
    # линейная интерполяция центров колонок 1..3 (10/20/30) + сшивка соседей
    for k, expected in ((1, 10.0), (2, 20.0), (3, 30.0)):
        assert env.ymin[k] <= expected + 1e-6 <= env.ymax[k]
    assert env.ymin[0] == pytest.approx(0.0, abs=1e-6)
    assert env.ymax[5] == pytest.approx(50.0, abs=1e-6)
    # соседние колонки перекрываются (диагональ без разрывов)
    for i in range(env.cols.size - 1):
        assert env.ymax[i] >= env.ymin[i + 1]
    # breaks разрывают сегмент: колонки 1 и 6 не соединяются,
    # а одиночная точка сегмента уходит в single_*
    xs2 = np.array([0.5, 1.5, 6.5])
    ys2 = np.array([0.0, 0.0, 0.0])
    env2 = lod.column_envelope(xs2, ys2, np.array([False, False, True]))
    assert env2.cols.tolist() == [0, 1]
    assert env2.single_x.tolist() == [6.5]
    # NaN разрывает линию: обе точки становятся изолированными маркерами
    env3 = lod.column_envelope(
        np.array([0.5, 1.5, 3.5]), np.array([5.0, np.nan, 70.0])
    )
    assert env3.cols.size == 0
    assert env3.single_x.tolist() == [0.5, 3.5]
    assert env3.single_y.tolist() == [5.0, 70.0]


def test_column_envelope_single_point_segment():
    xs = np.array([0.5, 1.5, 2.5, 3.5])
    ys = np.array([10.0, np.nan, 30.0, 40.0])
    env = lod.column_envelope(xs, ys)
    assert env.single_x.tolist() == [0.5]
    assert env.single_y.tolist() == [10.0]
    assert env.cols.tolist() == [2, 3]
    empty = lod.column_envelope(np.array([0.5]), np.array([np.nan]))
    assert empty.cols.size == 0 and empty.single_x.size == 0


def test_decimate_regime_columns_matches_legacy_loop():
    codes = np.array([0, 1, 2, 0, 2, 3, 0, 0, 1], dtype=np.int64)
    cols = np.array([0, 0, 0, 1, 1, 2, 3, 4, 4], dtype=np.int64)
    picked: dict[int, int] = {}
    for code, col in zip(codes, cols):
        if code != 0:
            picked[int(col)] = int(code)
    got_cols, got_codes = lod.decimate_regime_columns(codes, cols)
    assert got_cols.tolist() == sorted(picked)
    assert dict(zip(got_cols.tolist(), got_codes.tolist())) == picked
    ec, ek = lod.decimate_regime_columns(
        np.zeros(4, dtype=np.int64), np.arange(4)
    )
    assert ec.size == 0 and ek.size == 0


def test_dedupe_absorption_columns_matches_legacy_loop():
    flags = np.array([1, 1, 1, 0, 1, 1], dtype=bool)
    side = np.array([1, 1, -1, 1, -1, 1], dtype=np.int64)
    strength = np.array([0.5, 0.9, 0.4, 0.0, 0.4, 0.2])
    cols = np.array([3, 3, 3, 4, 5, 5], dtype=np.int64)
    best: dict[tuple[int, int], tuple[float, int]] = {}
    for i in range(flags.size):
        if not flags[i] or side[i] == 0:
            continue
        key = (int(cols[i]), int(side[i]))
        cur = best.get(key)
        if cur is None or float(strength[i]) > cur[0]:
            best[key] = (float(strength[i]), i)
    expected = sorted(v[1] for v in best.values())
    got = lod.dedupe_absorption_columns(flags, side, strength, cols)
    assert got.tolist() == expected
    keys = [(int(cols[i]), int(side[i])) for i in got]
    assert len(keys) == len(set(keys))
    empty = lod.dedupe_absorption_columns(
        np.zeros(0, dtype=bool),
        np.zeros(0, dtype=np.int64),
        np.zeros(0),
        np.zeros(0, dtype=np.int64),
    )
    assert empty.size == 0


def test_draw_aa_line_gap_free_with_steep_jump():
    buf = _buf(40, 40)
    xs = np.arange(2, 38, dtype=np.float64)
    ys = np.where(xs < 20.0, 8.0, 32.0)  # резкий вертикальный скачок
    env = lod.column_envelope(xs, ys)
    R.draw_aa_line(
        buf,
        env.cols,
        env.ymin,
        env.ymax,
        (255, 255, 255),
        1.0,
        clip_col=(0, 40),
        clip_row=(0, 40),
    )
    ink = buf != 0
    cols_with_ink = np.flatnonzero(ink.any(axis=0))
    # каждая колонка 2..37 имеет пиксели: нет горизонтальных/вертикальных дыр
    assert cols_with_ink.tolist() == list(range(2, 38))
    # скачок сшит: колонки 19 и 20 содержат строку-середину (20)
    assert bool(ink[20, 19]) and bool(ink[20, 20])
    assert not ink[:, :2].any() and not ink[:, 38:].any()
    assert not ink[36:, :].any()


def test_draw_aa_line_clip_and_isolated_marker():
    buf = _buf(20, 20)
    env = lod.column_envelope(np.array([10.5]), np.array([10.5]))
    assert env.cols.size == 0 and env.single_x.size == 1
    R.fill_circle(
        buf,
        np.rint(env.single_x).astype(np.int64),
        np.rint(env.single_y).astype(np.int64),
        (255, 255, 0),
        2.2,
    )
    ink = buf != 0
    assert ink[10, 10] and ink.sum() >= 9


def test_image_buffer_qimage_shares_memory(qapp):
    buf = R.ImageBuffer()
    assert buf.ensure(8, 6, 1.0)
    buf.array[:, :] = R.pack_argb((10, 20, 30))
    img = buf.qimage()
    assert img.width() == 8 and img.height() == 6
    assert int(img.pixel(0, 0)) == 0xFF0A141E
    buf.array[1, 1] = R.pack_argb((1, 2, 3))
    assert int(img.pixel(1, 1)) == 0xFF010203


def test_image_buffer_reuse_and_limits(qapp):
    buf = R.ImageBuffer(max_pixels=64 * 64, max_side=64)
    assert buf.ensure(32, 32, 1.0)
    a1 = buf.array
    q1 = buf.qimage()
    assert buf.alloc_count == 1
    assert buf.px_size == (32, 32)
    # тот же размер/DPR -> буфер не переаллоцируется
    assert buf.ensure(32, 32, 1.0)
    assert buf.array is a1
    assert buf.qimage() is q1
    assert buf.alloc_count == 1
    # смена размера: старый QImage отпущен ДО переаллокации массива
    old_qimage = buf._qimage
    assert buf.ensure(48, 48, 1.0)
    assert buf.alloc_count == 2
    assert buf._qimage is None
    del old_qimage
    assert buf.array is not a1
    assert buf.qimage().width() == 48
    # смена DPR переаллоцирует
    assert buf.ensure(48, 48, 1.5)
    assert buf.alloc_count == 3
    assert buf.dpr == pytest.approx(1.5)
    # превышение лимита пикселей/стороны -> False, буфер освобождён
    assert not buf.ensure(200, 200, 1.0)
    assert buf.px_size == (0, 0)
    assert not buf.ensure(100, 10, 1.0)
    assert buf.px_size == (0, 0)


def test_composite_layer_blends_over_grid(qapp):
    from PySide6.QtGui import QPainter

    target = R.ImageBuffer()
    assert target.ensure(8, 8, 1.0)
    target.array[:, :] = R.pack_argb((255, 255, 255))
    grid = R.pack_argb((226, 232, 240))
    target.array[4, :] = grid  # линия сетки под слоем
    layer = np.zeros((4, 8), dtype=np.uint32)
    for c in range(2, 6):
        layer[:, c] = R.pack_premul((220, 38, 38), 85)
    painter = QPainter(target.qimage())
    R.composite_layer(painter, layer, 0, 2)
    painter.end()
    for r in range(2, 6):
        for c in range(2, 6):
            got = int(target.array[r, c])
            bg = (226, 232, 240) if r == 4 else (255, 255, 255)
            assert abs(((got >> 16) & 255) - _blend(220, bg[0], 85)) <= 1
            assert abs(((got >> 8) & 255) - _blend(38, bg[1], 85)) <= 1
            assert abs((got & 255) - _blend(38, bg[2], 85)) <= 1
    # сетка остаётся видна под полупрозрачным слоем
    assert int(target.array[4, 2]) != int(target.array[2, 2])
    # прозрачные пиксели слоя и область вне слоя не тронуты
    assert int(target.array[1, 3]) == int(R.pack_argb((255, 255, 255)))
    assert int(target.array[2, 0]) == int(R.pack_argb((255, 255, 255)))
    assert int(target.array[6, 3]) == int(R.pack_argb((255, 255, 255)))
