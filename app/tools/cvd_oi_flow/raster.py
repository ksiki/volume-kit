"""Быстрый NumPy-растеризатор плотных слоёв графика CVD & OI Flow.

Буфер — C-непрерывный ``np.uint32`` (``0xAARRGGBB``, little-endian
``QImage.Format_ARGB32_Premultiplied``). Полупрозрачные слои смешиваются
по-пиксельно поверх ``dst``: ``out = (src * a + dst * (255 - a)) // 255``,
поэтому линии сетки/фона остаются чисто видны под данными.

Модуль не зависит от Qt, кроме :class:`ImageBuffer` (ленивый импорт ``QImage``).
"""

from __future__ import annotations

import numpy as np

MAX_BASE_SIDE = 8192
MAX_BASE_PIXELS = 16_000_000

_ALPHA_FULL = np.uint32(0xFF000000)
_LUT_CACHE: dict[tuple[int, int, int, int], tuple[np.ndarray, np.ndarray]] = {}
_LUT_CACHE_MAX = 32
_LUT16_CACHE: dict[tuple[int, int, int, int], tuple[np.ndarray, np.ndarray]] = {}
_LUT16_CACHE_MAX = 32

# Переиспользуемые scratch-буферы (GUI-поток, без реентерабельности между кадрами).
_SCRATCH: dict[str, np.ndarray] = {}
_ARANGE32 = np.arange(1 << 16, dtype=np.int32)


def _scratch(name: str, size: int, dtype) -> np.ndarray:
    arr = _SCRATCH.get(name)
    if arr is None or arr.size < size:
        arr = np.empty(max(int(size), 4096), dtype=dtype)
        _SCRATCH[name] = arr
    return arr[:size]


def _arange32(size: int) -> np.ndarray:
    global _ARANGE32
    if size > _ARANGE32.size:
        _ARANGE32 = np.arange(max(size, _ARANGE32.size * 2), dtype=np.int32)
    return _ARANGE32[:size]


def pack_premul(rgb: tuple[int, int, int], alpha: int) -> np.uint32:
    """Premultiplied ``0xAARRGGBB`` (для SourceOver-композита Qt)."""
    a = int(alpha)
    return np.uint32(
        (a << 24)
        | (((int(rgb[0]) * a) // 255) << 16)
        | (((int(rgb[1]) * a) // 255) << 8)
        | ((int(rgb[2]) * a) // 255)
    )


def _blend_luts8(
    rgb: tuple[int, int, int], alpha: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Поканальные 8-битные LUT в порядке BGRA-байтов: ``(B, G, R)``."""
    key = (int(rgb[0]), int(rgb[1]), int(rgb[2]), int(alpha))
    luts = _LUT_CACHE.get(key)
    if luts is None:
        if len(_LUT_CACHE) >= _LUT_CACHE_MAX:
            _LUT_CACHE.clear()
        dst = np.arange(256, dtype=np.int32)
        a = int(alpha)
        inv = 255 - a
        luts = tuple(
            ((int(c) * a + dst * inv) // 255).astype(np.uint8)
            for c in (rgb[2], rgb[1], rgb[0])
        )
        _LUT_CACHE[key] = luts
    return luts


def _blend_luts(
    rgb: tuple[int, int, int], alpha: int
) -> tuple[np.ndarray, np.ndarray]:
    """Парные 16-битные LUT: ``(B|G<<8) -> blended`` и ``(R|A<<8) -> blended``.

    Точное целочисленное смешивание ``out = (src*a + dst*(255-a)) // 255``
    одним проходом на пиксель (2 lookup'а из таблиц по 64K записей).
    """
    key = (int(rgb[0]), int(rgb[1]), int(rgb[2]), int(alpha))
    luts = _LUT16_CACHE.get(key)
    if luts is None:
        if len(_LUT16_CACHE) >= _LUT16_CACHE_MAX:
            _LUT16_CACHE.clear()
        dst = np.arange(65536, dtype=np.int32)
        lo = dst & 255
        hi = dst >> 8
        a = int(alpha)
        inv = 255 - a
        b_out = (int(rgb[2]) * a + lo * inv) // 255
        g_out = (int(rgb[1]) * a + hi * inv) // 255
        r_out = (int(rgb[0]) * a + lo * inv) // 255
        lut_lo = ((b_out & 255) | ((g_out & 255) << 8)).astype(np.uint32)
        lut_hi = ((r_out & 255) | (255 << 8)).astype(np.uint32)
        luts = (lut_lo, lut_hi)
        _LUT16_CACHE[key] = luts
    return luts


def _blend_flat(
    buf: np.ndarray,
    flat: np.ndarray,
    rgb: tuple[int, int, int],
    alpha: int,
) -> None:
    """Alpha-blend плоских индексов: gather → 2×16-бит LUT → scatter."""
    if flat.size == 0:
        return
    b1 = buf.reshape(-1)
    d = b1[flat]
    lut_lo, lut_hi = _blend_luts(rgb, alpha)
    lo = lut_lo[d & np.uint32(0xFFFF)]
    hi = lut_hi[d >> np.uint32(16)]
    b1[flat] = lo | (hi << np.uint32(16))


def _flat_spans(
    cols: np.ndarray, top: np.ndarray, counts: np.ndarray, width: int
) -> np.ndarray:
    """Плоские индексы ``row*width + col`` для вертикальных серий [top, top+count)."""
    counts_a = np.maximum(np.asarray(counts, dtype=np.int32), 0)
    total = int(counts_a.sum())
    if total == 0:
        return np.empty(0, dtype=np.int64)
    cols_a = np.asarray(cols, dtype=np.int32)
    top_a = np.asarray(top, dtype=np.int32)
    w32 = np.int32(width)
    cum = _scratch("fs_cum", cols_a.size, np.int32)
    starts = _scratch("fs_starts", cols_a.size, np.int32)
    np.cumsum(counts_a, out=cum)
    np.subtract(cum, counts_a, out=starts)
    rep_base = np.repeat(
        (top_a * w32 + cols_a).astype(np.int32, copy=False), counts_a
    )
    rep_starts = np.repeat(starts, counts_a)
    within = _scratch("fs_within", total, np.int32)
    np.subtract(_arange32(total), rep_starts, out=within)
    np.multiply(within, w32, out=within)
    np.add(rep_base, within, out=rep_base)
    out = _scratch("fs_flat64", total, np.int64)
    np.copyto(out, rep_base)
    return out


def rgb_tuple(color) -> tuple[int, int, int]:
    """``(r, g, b)`` из ``QColor``-подобного объекта."""
    return int(color.red()), int(color.green()), int(color.blue())


def pack_argb(rgb: tuple[int, int, int], alpha: int = 255) -> np.uint32:
    """Упаковать ``0xAARRGGBB`` в ``np.uint32``."""
    return np.uint32(
        (int(alpha) << 24) | (int(rgb[0]) << 16) | (int(rgb[1]) << 8) | int(rgb[2])
    )


def span_cells(starts, counts):
    """Развернуть вертикальные серии: ``(rows, within, counts)``.

    ``rows`` — физические строки ``starts + within`` (по одной на пиксель),
    ``within`` — смещение внутри серии, ``counts`` — число пикселей серии.
    """
    counts_arr = np.maximum(np.asarray(counts, dtype=np.int64), 0)
    total = int(counts_arr.sum())
    if total == 0:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty, counts_arr
    offsets = np.cumsum(counts_arr) - counts_arr
    within = np.arange(total, dtype=np.int64) - np.repeat(offsets, counts_arr)
    rows = np.repeat(np.asarray(starts, dtype=np.int64), counts_arr) + within
    return rows, within, counts_arr


def thin_line_spans(center: float, width: float) -> tuple[int, int]:
    """Физический полуинтервал ``[lo, hi)`` тонкой не-AA линии (правило Qt).

    Ширина ``width <= 1`` — один пиксель в ``floor(center)``; шире — строки,
    покрытые минимум на 50% (так растеризует Qt перо 1 logical px при DPR>1).
    """
    if width <= 1.0:
        r = int(np.floor(center))
        return r, r + 1
    yt = center - width * 0.5
    yb = center + width * 0.5
    r0 = int(np.floor(yt))
    r1 = int(np.floor(yb))
    rows = [
        r
        for r in range(r0, r1 + 1)
        if min(r + 1.0, yb) - max(float(r), yt) >= 0.5
    ]
    if not rows:
        r = int(np.floor(center))
        return r, r + 1
    return rows[0], rows[-1] + 1


def _blend_cells(
    buf: np.ndarray,
    rows: np.ndarray,
    cols: np.ndarray,
    rgb: np.ndarray,
    alpha: np.ndarray,
) -> None:
    """Alpha-blend ячеек ``(rows, cols)``; ``rgb``/``alpha`` скалярные."""
    if rows.size == 0:
        return
    rgb_arr = np.asarray(rgb, dtype=np.int64)
    alpha_arr = np.asarray(alpha, dtype=np.int64)
    w = buf.shape[1]
    flat = rows.astype(np.int64) * w + cols.astype(np.int64)
    if rgb_arr.ndim == 1 and alpha_arr.ndim == 0:
        _blend_flat(
            buf, flat, (int(rgb_arr[0]), int(rgb_arr[1]), int(rgb_arr[2])), int(alpha_arr)
        )
        return
    # Редкий путь: цвет/альфа на каждый пиксель.
    rgb_px = np.broadcast_to(rgb_arr, (rows.size, 3))
    a_px = np.broadcast_to(alpha_arr, (rows.size,))
    b1 = buf.reshape(-1)
    d = b1[flat]
    u8 = d.view(np.uint8).reshape(-1, 4)
    inv = 255 - a_px.astype(np.int32)
    a = a_px.astype(np.int32)
    for ch, idx in ((0, 2), (1, 1), (2, 0)):
        dst = u8[:, ch].astype(np.int32)
        u8[:, ch] = ((rgb_px[:, idx].astype(np.int32) * a + dst * inv) // 255).astype(
            np.uint8
        )
    u8[:, 3] = 255
    b1[flat] = d


def fill_spans(
    buf: np.ndarray,
    cols,
    top,
    bot,
    packed,
) -> None:
    """Непрозрачно закрасить строки ``[top, bot)`` в колонках ``cols``.

    ``packed`` — скаляр ``np.uint32`` либо массив на колонку.
    """
    cols_arr = np.asarray(cols)
    if cols_arr.size == 0:
        return
    top_arr = np.asarray(top)
    bot_arr = np.asarray(bot)
    counts = np.maximum(bot_arr - top_arr, 0)
    total = int(counts.sum())
    if total == 0:
        return
    w = buf.shape[1]
    flat = _flat_spans(cols_arr, top_arr, counts, w)
    packed_arr = np.asarray(packed, dtype=np.uint32)
    b1 = buf.reshape(-1)
    if packed_arr.ndim == 0:
        b1[flat] = packed_arr
    else:
        b1[flat] = np.repeat(packed_arr, counts)


_LAYER_POOL: dict[tuple[int, int], np.ndarray] = {}
_LAYER_POOL_MAX_BYTES = 32 * 1024 * 1024
_LAYER_POOL_BYTES = 0


def _scratch_layer(height: int, width: int) -> np.ndarray:
    """Переиспользуемый обнулённый ARGB-слой точного размера (без page-fault'ов)."""
    global _LAYER_POOL_BYTES
    key = (int(height), int(width))
    layer = _LAYER_POOL.get(key)
    if layer is None:
        if _LAYER_POOL_BYTES + height * width * 4 > _LAYER_POOL_MAX_BYTES:
            _LAYER_POOL.clear()
            _LAYER_POOL_BYTES = 0
        layer = np.zeros((height, width), dtype=np.uint32)
        _LAYER_POOL[key] = layer
        _LAYER_POOL_BYTES += height * width * 4
    else:
        layer[:] = 0
    return layer


def clear_layer_pool() -> None:
    """Сбросить пул слоёв (например, в тестах/при смене DPR)."""
    global _LAYER_POOL_BYTES
    _LAYER_POOL.clear()
    _LAYER_POOL_BYTES = 0


scratch_layer = _scratch_layer


def fill_spans_layer(
    layer: np.ndarray,
    cols,
    top,
    bot,
    packed,
) -> None:
    """Как ``fill_spans``, но в отдельном ARGB-слое (координаты слоя)."""
    fill_spans(layer, cols, top, bot, packed)


def composite_layer(painter, layer: np.ndarray, col0: int, row0: int) -> None:
    """SourceOver-композит premultiplied-слоя на буфер через Qt (SIMD-blend).

    Пиксели слоя с ``alpha == 0`` прозрачны; полупрозрачные смешиваются Qt-ом
    по-пиксельно поверх ``dst`` быстрее любого numpy-прохода.
    """
    h, w = layer.shape
    if w <= 0 or h <= 0:
        return
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage

    img = QImage(
        layer.data, w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied
    )
    painter.drawImage(
        QRectF(float(col0), float(row0), float(w), float(h)), img
    )
    del img


def blend_spans(
    buf: np.ndarray,
    cols,
    top,
    bot,
    rgb,
    alpha,
) -> None:
    """Alpha-blend строк ``[top, bot)`` в колонках ``cols``.

    ``rgb`` — ``(3,)`` или ``(N, 3)``; ``alpha`` — скаляр ``int`` или ``(N,)``.
    """
    cols_arr = np.asarray(cols)
    if cols_arr.size == 0:
        return
    top_arr = np.asarray(top)
    bot_arr = np.asarray(bot)
    counts = np.maximum(bot_arr - top_arr, 0)
    if int(counts.sum()) == 0:
        return
    rgb_arr = np.asarray(rgb, dtype=np.int64)
    a_arr = np.asarray(alpha, dtype=np.int64)
    w = buf.shape[1]
    if rgb_arr.ndim == 2 or a_arr.ndim == 1:
        # Группируем по уникальным цветам/альфам и блендим скалярными LUT-ами.
        if rgb_arr.ndim == 2:
            rr = rgb_arr[:, 0].astype(np.int64)
            gg = rgb_arr[:, 1].astype(np.int64)
            bb = rgb_arr[:, 2].astype(np.int64)
        else:
            rr = np.full(cols_arr.size, rgb_arr[0], dtype=np.int64)
            gg = np.full(cols_arr.size, rgb_arr[1], dtype=np.int64)
            bb = np.full(cols_arr.size, rgb_arr[2], dtype=np.int64)
        aa = (
            a_arr.astype(np.int64)
            if a_arr.ndim == 1
            else np.full(cols_arr.size, int(a_arr), dtype=np.int64)
        )
        keys = (rr << 40) | (gg << 32) | (bb << 24) | aa
        uniq, inverse = np.unique(keys, return_inverse=True)
        for gi in range(uniq.size):
            m = inverse == gi
            if not m.any():
                continue
            k = int(uniq[gi])
            counts_m = counts[m]
            if int(counts_m.sum()) == 0:
                continue
            flat = _flat_spans(cols_arr[m], top_arr[m], counts_m, w)
            _blend_flat(
                buf,
                flat,
                ((k >> 40) & 0xFF, (k >> 32) & 0xFF, (k >> 24) & 0xFF),
                k & 0xFF,
            )
        return
    flat = _flat_spans(cols_arr, top_arr, counts, w)
    _blend_flat(
        buf,
        flat,
        (int(rgb_arr[0]), int(rgb_arr[1]), int(rgb_arr[2])),
        int(a_arr),
    )


def fill_row_runs(buf: np.ndarray, x0, width, row, packed) -> None:
    """Непрозрачные горизонтальные отрезки: строка ``row``, ``[x0, x0+width)``."""
    x0_arr = np.asarray(x0, dtype=np.int64)
    if x0_arr.size == 0:
        return
    width_arr = np.maximum(np.asarray(width, dtype=np.int64), 0)
    total = int(width_arr.sum())
    if total == 0:
        return
    w = buf.shape[1]
    offsets = np.cumsum(width_arr) - width_arr
    within = np.arange(total, dtype=np.int64) - np.repeat(offsets, width_arr)
    base = np.asarray(row, dtype=np.int64) * w + x0_arr
    flat = np.repeat(base, width_arr) + within
    packed_arr = np.asarray(packed, dtype=np.uint32)
    b1 = buf.reshape(-1)
    if packed_arr.ndim == 0:
        b1[flat] = packed_arr
    else:
        b1[flat] = np.repeat(packed_arr, width_arr)


def fill_rect(
    buf: np.ndarray,
    col0: int,
    col1: int,
    row0: int,
    row1: int,
    rgb: tuple[int, int, int],
    alpha: int,
) -> None:
    """Alpha-blend прямоугольника ``[col0, col1) x [row0, row1)`` (физ. px)."""
    h, w = buf.shape
    c0 = max(0, min(int(col0), w))
    c1 = max(0, min(int(col1), w))
    r0 = max(0, min(int(row0), h))
    r1 = max(0, min(int(row1), h))
    if c1 <= c0 or r1 <= r0:
        return
    if alpha >= 255:
        buf[r0:r1, c0:c1] = pack_argb(rgb)
        return
    region = np.ascontiguousarray(buf[r0:r1, c0:c1])
    u8 = region.view(np.uint8).reshape(-1, 4)
    lut_b, lut_g, lut_r = _blend_luts8(rgb, alpha)
    u8[:, 0] = lut_b[u8[:, 0]]
    u8[:, 1] = lut_g[u8[:, 1]]
    u8[:, 2] = lut_r[u8[:, 2]]
    u8[:, 3] = 255
    buf[r0:r1, c0:c1] = region


def draw_hline(
    buf: np.ndarray,
    row: int,
    col0: int,
    col1: int,
    rgb: tuple[int, int, int],
    *,
    alpha: int = 255,
    dash: int = 0,
    gap: int = 0,
    origin: float | None = None,
) -> None:
    """Горизонтальная линия (сплошная/пунктирная) в физических координатах.

    ``origin`` — фаза пунктира (обычно ``rect.left()*dpr``, как у Qt-пера).
    """
    h, w = buf.shape
    r = int(row)
    if not (0 <= r < h):
        return
    c0 = max(0, int(col0))
    c1 = min(int(col1), w)
    if c1 <= c0:
        return
    if dash <= 0:
        if alpha >= 255:
            buf[r, c0:c1] = pack_argb(rgb)
        else:
            flat = r * w + np.arange(c0, c1, dtype=np.int64)
            _blend_flat(buf, flat, rgb, alpha)
        return
    cols = np.arange(c0, c1, dtype=np.int64)
    phase = float(c0) if origin is None else origin
    cols = cols[((cols - phase) % (dash + gap)) < dash]
    if cols.size == 0:
        return
    flat = r * w + cols
    if alpha >= 255:
        buf.reshape(-1)[flat] = pack_argb(rgb)
    else:
        _blend_flat(buf, flat, rgb, alpha)


def draw_vline(
    buf: np.ndarray,
    col: int,
    row0: int,
    row1: int,
    rgb: tuple[int, int, int],
    *,
    alpha: int = 255,
    dash: int = 0,
    gap: int = 0,
) -> None:
    """Вертикальная линия (сплошная/пунктирная) в физических координатах."""
    h, w = buf.shape
    c = int(col)
    if not (0 <= c < w):
        return
    r0 = max(0, int(row0))
    r1 = min(int(row1), h)
    if r1 <= r0:
        return
    rows = np.arange(r0, r1, dtype=np.int64)
    if dash > 0:
        rows = rows[((rows - r0) % (dash + gap)) < dash]
    if rows.size == 0:
        return
    flat = rows * w + c
    if alpha >= 255:
        buf.reshape(-1)[flat] = pack_argb(rgb)
    else:
        _blend_flat(buf, flat, rgb, alpha)


def fill_diamonds(
    buf: np.ndarray,
    cols,
    rows_center,
    rgb,
    alpha: int,
    radius: float,
) -> None:
    """Ромбы абсорбции: один векторный проход по всем строкам-спанам."""
    cols_arr = np.asarray(cols, dtype=np.int64)
    if cols_arr.size == 0:
        return
    centers = np.asarray(rows_center, dtype=np.int64)
    n = cols_arr.size
    r_int = max(1, round(float(radius)))
    h, w = buf.shape
    rgb_t = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
    offs = np.arange(-r_int, r_int + 1, dtype=np.int64)
    halfs = np.floor(
        (1.0 - np.abs(offs) / (r_int + 0.5)) * float(radius) + 0.5
    ).astype(np.int64)
    halfs = np.maximum(halfs, 0)
    k = offs.size
    rows = np.repeat(centers, k) + np.tile(offs, n)
    cols0 = np.repeat(cols_arr, k) - np.tile(halfs, n)
    widths = np.tile(2 * halfs + 1, n)
    # Клип по границам буфера на уровне отдельных строк-спанов.
    keep_row = (rows >= 0) & (rows < h)
    c0 = np.clip(cols0, 0, w)
    c1 = np.clip(cols0 + widths, 0, w)
    widths = c1 - c0
    m = keep_row & (widths > 0)
    if not m.any():
        return
    rows = rows[m]
    cols0 = c0[m]
    widths = widths[m].astype(np.int32)
    flat = _flat_spans(cols0, rows * w, widths, 1)
    if alpha >= 255:
        buf.reshape(-1)[flat] = pack_argb(rgb_t)
    else:
        _blend_flat(buf, flat, rgb_t, alpha)


def _blend_flat_alphas(
    buf: np.ndarray,
    flat: np.ndarray,
    rgb: tuple[int, int, int],
    alpha_arr,
) -> None:
    """Alpha-blend с индивидуальной альфой на пиксель (края AA-линий)."""
    n = flat.size
    if n == 0:
        return
    b1 = buf.reshape(-1)
    d = b1[flat]
    u8 = d.view(np.uint8).reshape(-1, 4)
    a = np.asarray(alpha_arr, dtype=np.int32)
    inv = 255 - a
    for ch, comp in ((0, int(rgb[2])), (1, int(rgb[1])), (2, int(rgb[0]))):
        dst = u8[:, ch].astype(np.int32)
        u8[:, ch] = ((comp * a + dst * inv) // 255).astype(np.uint8)
    u8[:, 3] = 255
    b1[flat] = d


def fill_circle(
    buf: np.ndarray,
    cols,
    rows,
    rgb,
    radius: float,
    alpha: int = 255,
) -> None:
    """Закрашенные круги (изолированные точки линий)."""
    cols_arr = np.asarray(cols, dtype=np.int64)
    rows_arr = np.asarray(rows, dtype=np.int64)
    if cols_arr.size == 0:
        return
    r = float(radius)
    r_int = max(1, int(np.ceil(r)))
    h, w = buf.shape
    rgb_t = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
    for d in range(-r_int, r_int + 1):
        half = int(np.floor(np.sqrt(max(0.0, r * r - d * d)) + 0.5))
        cnt = np.full(cols_arr.size, 2 * half + 1, dtype=np.int64)
        total = int(cnt.sum())
        if total == 0:
            continue
        _rows, within, cnt_rep = span_cells(rows_arr + d, cnt)
        base_rows = np.repeat(rows_arr + d, cnt_rep)
        base_cols = np.repeat(cols_arr - half, cnt_rep) + within
        keep = (
            (base_rows >= 0)
            & (base_rows < h)
            & (base_cols >= 0)
            & (base_cols < w)
        )
        if not keep.any():
            continue
        rr = base_rows[keep]
        cc = base_cols[keep]
        flat = rr * w + cc
        if alpha >= 255:
            buf.reshape(-1)[flat] = pack_argb(rgb_t)
        else:
            _blend_flat(buf, flat, rgb_t, alpha)


def draw_aa_line(
    buf: np.ndarray,
    x_cols: np.ndarray,
    ymin: np.ndarray,
    ymax: np.ndarray,
    rgb: tuple[int, int, int],
    half_width: float,
    *,
    clip_col: tuple[int, int],
    clip_row: tuple[int, int],
    alpha: int = 255,
) -> None:
    """Гэп-фри AA-линия по колоночным спанам ``[ymin, ymax]`` (физ. пиксели).

    Середина спана — полностью покрытые строки; верхняя/нижняя краевые строки
    смешиваются с дробным покрытием по ``dst``.
    """
    if x_cols.size == 0:
        return
    col0, col1 = int(clip_col[0]), int(clip_col[1])
    row0, row1 = int(clip_row[0]), int(clip_row[1])
    if col1 <= col0 or row1 <= row0:
        return
    mask = (x_cols >= col0) & (x_cols < col1)
    if not mask.any():
        return
    cols = x_cols[mask].astype(np.int64)
    ymin_m = ymin[mask]
    ymax_m = ymax[mask]
    half = max(0.5, float(half_width))
    yt = ymin_m - half
    yb = ymax_m + half
    ti = np.floor(yt).astype(np.int64)
    ft = 1.0 - (yt - ti)
    bi = np.ceil(yb).astype(np.int64)
    fb = yb - (bi - 1)
    overlap = ti >= (bi - 1)
    a_over = np.clip(fb + ft - 1.0, 0.0, 1.0)
    cnt = np.where(overlap, 0, np.maximum(bi - 1 - (ti + 1), 0))
    w = buf.shape[1]
    rgb_t = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
    if int(cnt.sum()):
        # Внутренние строки спана: [ti+1, bi-1) — сплошное покрытие.
        top_i = np.maximum(ti + 1, row0)
        bot_i = np.minimum(bi - 1, row1)
        cnt_i = np.maximum(bot_i - top_i, 0)
        if int(cnt_i.sum()):
            flat = _flat_spans(cols, top_i, cnt_i, w)
            if alpha >= 255:
                buf.reshape(-1)[flat] = pack_argb(rgb_t)
            else:
                _blend_flat(buf, flat, rgb_t, alpha)
    a_top = np.where(overlap, a_over, ft)
    m_top = (ti >= row0) & (ti < row1) & (a_top > 0.008)
    if m_top.any():
        flat_top = ti[m_top] * w + cols[m_top]
        _blend_flat_alphas(
            buf,
            flat_top,
            rgb_t,
            np.round(a_top[m_top] * (alpha / 255.0) * 255.0).astype(np.int32),
        )
    bot_row = bi - 1
    m_bot = (~overlap) & (bot_row >= row0) & (bot_row < row1) & (fb > 0.008)
    if m_bot.any():
        flat_bot = bot_row[m_bot] * w + cols[m_bot]
        _blend_flat_alphas(
            buf,
            flat_bot,
            rgb_t,
            np.round(fb[m_bot] * (alpha / 255.0) * 255.0).astype(np.int32),
        )


def draw_vlines_dashed(
    buf: np.ndarray,
    cols,
    row0: int,
    row1: int,
    rgb: tuple[int, int, int],
    *,
    alpha: int = 255,
    dash: int = 4,
    gap: int = 2,
    origin: float | None = None,
) -> None:
    """Пачка вертикальных пунктирных линий (UTC/week/якорь/зона OI)."""
    cols_arr = np.asarray(cols, dtype=np.int64)
    if cols_arr.size == 0:
        return
    h, w = buf.shape
    cols_arr = np.unique(cols_arr[(cols_arr >= 0) & (cols_arr < w)])
    if cols_arr.size == 0:
        return
    r0 = max(0, int(row0))
    r1 = min(int(row1), h)
    if r1 <= r0:
        return
    rows = np.arange(r0, r1, dtype=np.int64)
    if dash > 0:
        phase = float(r0) if origin is None else origin
        rows = rows[((rows - phase) % (dash + gap)) < dash]
    if rows.size == 0:
        return
    flat = np.repeat(rows * w, cols_arr.size) + np.tile(cols_arr, rows.size)
    if alpha >= 255:
        buf.reshape(-1)[flat] = pack_argb(rgb)
    else:
        _blend_flat(buf, flat, rgb, alpha)


def blend_columns_rect(
    buf: np.ndarray,
    cols,
    row0: int,
    row1: int,
    rgb: tuple[int, int, int],
    alpha: int,
) -> None:
    """Alpha-blend прямоугольника из набора физических колонок × строк [row0, row1)."""
    cols_arr = np.asarray(cols, dtype=np.int64)
    if cols_arr.size == 0 or row1 <= row0:
        return
    h, w = buf.shape
    cols_arr = cols_arr[(cols_arr >= 0) & (cols_arr < w)]
    if cols_arr.size == 0:
        return
    r0 = max(0, int(row0))
    r1 = min(int(row1), h)
    if r1 <= r0:
        return
    sub = np.ascontiguousarray(buf[r0:r1, cols_arr])
    if alpha >= 255:
        sub.fill(pack_argb(rgb))
    else:
        u8 = sub.view(np.uint8).reshape(r1 - r0, cols_arr.size, 4)
        lut_b, lut_g, lut_r = _blend_luts8(rgb, alpha)
        u8[..., 0] = lut_b[u8[..., 0]]
        u8[..., 1] = lut_g[u8[..., 1]]
        u8[..., 2] = lut_r[u8[..., 2]]
        u8[..., 3] = 255
    buf[r0:r1, cols_arr] = sub


class ImageBuffer:
    """Переиспользуемый ``QImage(ARGB32_Premultiplied)`` + NumPy-view (uint32).

    Держит сильные ссылки и на ``_array``, и на ``_qimage``, указывающий на
    ``_array.data``. Перед переаллокацией ``_qimage`` всегда сбрасывается.
    """

    def __init__(
        self,
        max_pixels: int = MAX_BASE_PIXELS,
        max_side: int = MAX_BASE_SIDE,
    ) -> None:
        self._max_pixels = int(max_pixels)
        self._max_side = int(max_side)
        self._array: np.ndarray | None = None
        self._qimage = None
        self._px_w = 0
        self._px_h = 0
        self._dpr = 1.0
        self.alloc_count = 0

    @property
    def array(self) -> np.ndarray:
        if self._array is None:
            raise RuntimeError("ImageBuffer не инициализирован")
        return self._array

    @property
    def px_size(self) -> tuple[int, int]:
        return self._px_w, self._px_h

    @property
    def dpr(self) -> float:
        return self._dpr

    def ensure(self, px_w: int, px_h: int, dpr: float) -> bool:
        """Подготовить буфер под размер. False — превышен лимит пикселей."""
        px_w = int(px_w)
        px_h = int(px_h)
        if (
            px_w <= 0
            or px_h <= 0
            or px_w > self._max_side
            or px_h > self._max_side
            or px_w * px_h > self._max_pixels
        ):
            self.release()
            return False
        if (
            self._array is not None
            and self._px_w == px_w
            and self._px_h == px_h
            and abs(self._dpr - float(dpr)) < 1e-6
        ):
            return True
        # Сначала отпускаем QImage, затем переаллоцируем массив.
        self._qimage = None
        self._array = np.empty((px_h, px_w), dtype=np.uint32)
        self._array.fill(0)
        self._px_w = px_w
        self._px_h = px_h
        self._dpr = float(dpr)
        self.alloc_count += 1
        return True

    def release(self) -> None:
        self._qimage = None
        self._array = None
        self._px_w = 0
        self._px_h = 0

    def qimage(self):
        """``QImage``, разделяющий память с ``_array`` (создаётся лениво)."""
        if self._array is None:
            raise RuntimeError("ImageBuffer не инициализирован")
        if self._qimage is None:
            from PySide6.QtGui import QImage

            self._qimage = QImage(
                self._array.data,
                self._px_w,
                self._px_h,
                self._px_w * 4,
                QImage.Format.Format_ARGB32_Premultiplied,
            )
        return self._qimage
