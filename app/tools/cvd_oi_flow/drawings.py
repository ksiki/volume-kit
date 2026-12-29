"""Чистая модель, геометрия и математика интерактивных рисунков CVD & OI Flow (без Qt).

Модуль содержит:
- dataclasses рисунков (HLine, TrendLine, VLine) и временной линейки (MeasureSelection);
- область видимости (DrawingScope) — цена/VLine глобальны для символа, индикаторные
  панели привязаны к таймфрейму/режиму отображения;
- in-memory хранилище по символу (DrawingStore / DrawingSet), сессионно-временное;
- чистую геометрию: обратное к ``scaling.times_to_x_float`` преобразование X->время
  (включая экстраполяцию future-паддинга шагом бара), привязку к сетке бара,
  расстояние точка-отрезок, хит-тест рисунков, Ctrl-магнит по O/H/L/C;
- чистый расчёт статистики линейки ``compute_measure_stats``.

Никаких зависимостей от Qt/PySide6.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

import numpy as np

TOOL_CURSOR = "cursor"
TOOL_HLINE = "hline"
TOOL_TREND = "trend"
TOOL_VLINE = "vline"
TOOL_MEASURE = "measure"
TOOLS: tuple[str, ...] = (
    TOOL_CURSOR,
    TOOL_HLINE,
    TOOL_TREND,
    TOOL_VLINE,
    TOOL_MEASURE,
)

DEFAULT_DRAW_COLOR = "#F59E0B"  # amber: отличен от crosshair (#94A3B8) и last-price (accent)
MEASURE_COLOR = "#38BDF8"

HANDLE_HIT_PX = 7.0
BODY_HIT_PX = 6.0
MAGNET_PX = 8.0
# Порог перехода СКМ-клика в драг-линейку (px).
MMB_DRAG_THRESHOLD_PX = 4.0


def new_drawing_id() -> str:
    return uuid.uuid4().hex[:12]


# ==================== ОБЛАСТЬ ВИДИМОСТИ ====================


@dataclass(frozen=True)
class DrawingScope:
    """В какой конфигурации создан рисунок (None = не ограничивать)."""

    timeframe: str | None = None
    oi_mode: str | None = None
    oi_show_exchanges: bool | None = None
    cvd_mode: str | None = None


def scope_for_panel(
    panel_key: str,
    *,
    timeframe: str,
    oi_mode: str = "line",
    oi_show_exchanges: bool = False,
    cvd_mode: str = "window",
) -> DrawingScope:
    """Правило видимости по панели.

    - ``price``: глобально для символа (цена не зависит от ТФ/режима; якорь по
      абсолютному ``ts_ms`` -> точное положение на любом ТФ);
    - ``oi``: ТФ + ``oi_mode`` + ``oi_show_exchanges`` (единицы панели зависят от них);
    - ``spot_cvd`` / ``fut_cvd``: ТФ + ``cvd_mode``;
    - ``funding``: ТФ.
    """
    if panel_key == "price":
        return DrawingScope()
    if panel_key == "oi":
        return DrawingScope(
            timeframe=timeframe,
            oi_mode=str(oi_mode),
            oi_show_exchanges=bool(oi_show_exchanges),
        )
    if panel_key in ("spot_cvd", "fut_cvd"):
        return DrawingScope(timeframe=timeframe, cvd_mode=str(cvd_mode))
    return DrawingScope(timeframe=timeframe)


def is_scope_visible(
    scope: DrawingScope | None,
    *,
    timeframe: str,
    oi_mode: str,
    oi_show_exchanges: bool,
    cvd_mode: str,
) -> bool:
    if scope is None:
        return True
    if scope.timeframe is not None and scope.timeframe != timeframe:
        return False
    if scope.oi_mode is not None and scope.oi_mode != oi_mode:
        return False
    if scope.oi_show_exchanges is not None and bool(scope.oi_show_exchanges) != bool(
        oi_show_exchanges
    ):
        return False
    return not (scope.cvd_mode is not None and scope.cvd_mode != cvd_mode)


def is_drawing_visible(
    drawing,
    *,
    timeframe: str,
    oi_mode: str,
    oi_show_exchanges: bool,
    cvd_mode: str,
) -> bool:
    """VLine всегда видна (глобальная вертикаль), остальные — по scope."""
    if isinstance(drawing, VLine):
        return True
    scope = getattr(drawing, "scope", None)
    return is_scope_visible(
        scope,
        timeframe=timeframe,
        oi_mode=oi_mode,
        oi_show_exchanges=oi_show_exchanges,
        cvd_mode=cvd_mode,
    )


# ==================== МОДЕЛИ РИСУНКОВ ====================


@dataclass
class HLine:
    id: str
    panel_key: str
    value: float
    color: str = DEFAULT_DRAW_COLOR
    scope: DrawingScope = field(default_factory=DrawingScope)


@dataclass
class TrendLine:
    id: str
    panel_key: str
    t1_ms: int
    v1: float
    t2_ms: int
    v2: float
    color: str = DEFAULT_DRAW_COLOR
    scope: DrawingScope = field(default_factory=DrawingScope)


@dataclass
class VLine:
    id: str
    t_ms: int
    color: str = DEFAULT_DRAW_COLOR


@dataclass
class MeasureSelection:
    """Временная интерактивная линейка (не персистится)."""

    panel_key: str
    t1_ms: int
    t2_ms: int
    v1: float | None = None
    v2: float | None = None


@dataclass
class PendingDraw:
    """Якорь незавершённого рисования (первая точка тренда)."""

    tool: str
    panel_key: str
    t1_ms: int
    v1: float


@dataclass(frozen=True)
class DrawingHit:
    kind: str  # "handle" | "body"
    drawing_id: str
    handle: int = 0  # 1 | 2 для ручек тренда, 0 для тела


@dataclass
class DrawingDrag:
    """Состояние перетаскивания рисунка (дельта считается от origin, без дрейфа)."""

    drawing_id: str
    kind: str  # "handle" | "body"
    handle: int
    start_x: float
    start_y: float
    panel_key: str
    origin: tuple = ()


@dataclass
class DrawingSet:
    hlines: list[HLine] = field(default_factory=list)
    trendlines: list[TrendLine] = field(default_factory=list)
    vlines: list[VLine] = field(default_factory=list)
    selected_id: str | None = None

    def find(self, drawing_id: str):
        for item in self.hlines:
            if item.id == drawing_id:
                return item
        for item in self.trendlines:
            if item.id == drawing_id:
                return item
        for item in self.vlines:
            if item.id == drawing_id:
                return item
        return None

    def remove(self, drawing_id: str) -> bool:
        for bucket in (self.hlines, self.trendlines, self.vlines):
            for index, item in enumerate(bucket):
                if item.id == drawing_id:
                    del bucket[index]
                    if self.selected_id == drawing_id:
                        self.selected_id = None
                    return True
        return False

    def count(self) -> int:
        return len(self.hlines) + len(self.trendlines) + len(self.vlines)

    def clear(self) -> None:
        self.hlines.clear()
        self.trendlines.clear()
        self.vlines.clear()
        self.selected_id = None


class DrawingStore:
    """Сессионное in-memory хранилище рисунков, ключ — символ."""

    def __init__(self) -> None:
        self._by_symbol: dict[str, DrawingSet] = {}

    def for_symbol(self, symbol: str) -> DrawingSet:
        key = str(symbol)
        drawing_set = self._by_symbol.get(key)
        if drawing_set is None:
            drawing_set = DrawingSet()
            self._by_symbol[key] = drawing_set
        return drawing_set

    def clear_symbol(self, symbol: str) -> None:
        self._by_symbol.pop(str(symbol), None)


# ==================== ГЕОМЕТРИЯ ====================


@dataclass(frozen=True)
class PanelGeometry:
    left: float
    top: float
    right: float
    bottom: float
    low: float
    high: float

    @property
    def width(self) -> float:
        return self.right - self.left

    @property
    def height(self) -> float:
        return self.bottom - self.top

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) / 2.0


def geom_value_to_y(geom: PanelGeometry, value: float) -> float:
    """Зеркало ``scaling.value_to_y`` для плоской геометрии."""
    if geom.high <= geom.low:
        return geom.center_y
    ratio = (float(value) - geom.low) / (geom.high - geom.low)
    return geom.bottom - ratio * geom.height


def geom_y_to_value(geom: PanelGeometry, y: float) -> float:
    """Зеркало ``scaling.y_to_value`` для плоской геометрии."""
    if geom.high <= geom.low or geom.height <= 0.0:
        return geom.low
    ratio = (geom.bottom - float(y)) / geom.height
    return geom.low + ratio * (geom.high - geom.low)


def x_to_ts_ms(
    x: float,
    times_ms,
    step_ms: int,
    start: float,
    slot: float,
    left: float,
) -> int:
    """Обратное к ``scaling.times_to_x_float`` (скаляр, с future-паддингом).

    ``index_pos = start + (x - left) / slot - 0.5``. До первого бара и после
    последнего — экстраполяция шагом ``step_ms``; между барами — линейная
    интерполяция по соседним меткам времени (как в векторном аналоге).
    """
    times = np.asarray(times_ms, dtype=np.int64)
    n = int(times.size)
    if n == 0:
        return 0
    step = max(1, int(step_ms)) if step_ms else 1
    safe_slot = float(slot) if slot > 0 else 1.0
    index_pos = float(start) + (float(x) - float(left)) / safe_slot - 0.5
    if index_pos < 0.0:
        ts = float(times[0]) + index_pos * step
    elif index_pos >= float(n - 1):
        ts = float(times[n - 1]) + (index_pos - float(n - 1)) * step
    else:
        idx = math.floor(index_pos)
        idx = max(0, min(n - 2, idx)) if n >= 2 else 0
        frac = index_pos - float(idx)
        t0 = float(times[idx])
        t1 = float(times[idx + 1]) if idx + 1 < n else t0 + step
        ts = t0 + frac * (t1 - t0)
    return round(ts)


def ts_to_x(
    ts_ms: int,
    times_ms,
    step_ms: int,
    start: float,
    slot: float,
    left: float,
) -> float:
    """Скалярный аналог ``scaling.times_to_x_float`` (ветвления 1:1)."""
    times = np.asarray(times_ms, dtype=np.int64)
    n = int(times.size)
    if n == 0:
        return float(left)
    step = max(1, int(step_ms)) if step_ms else 1
    ts = float(ts_ms)
    right = int(np.searchsorted(times, int(ts_ms), side="right"))
    if right <= 0:
        index_pos = (ts - float(times[0])) / float(step)
    elif right >= n:
        index_pos = float(n - 1) + (ts - float(times[n - 1])) / float(step)
    else:
        idx = right - 1
        t0 = float(times[idx])
        t1 = float(times[idx + 1])
        span = t1 - t0
        frac = (ts - t0) / span if span > 0 else 0.0
        index_pos = float(idx) + frac
    return float(left) + (index_pos - float(start) + 0.5) * float(slot)


def ts_to_bar_index(times_ms, step_ms: int, ts_ms: int) -> int:
    """Ближайший индекс бара к метке времени (clamp в [0, n-1])."""
    times = np.asarray(times_ms, dtype=np.int64)
    n = int(times.size)
    if n == 0:
        return 0
    ts = int(ts_ms)
    if ts <= int(times[0]):
        return 0
    if ts >= int(times[n - 1]):
        return n - 1
    right = int(np.searchsorted(times, ts, side="left"))
    right = max(1, min(n - 1, right))
    lo = right - 1
    t_lo = int(times[lo])
    t_hi = int(times[right])
    return lo if (ts - t_lo) <= (t_hi - ts) else right


def snap_ts_ms(times_ms, step_ms: int, ts_ms: int) -> int:
    """Привязка метки времени к сетке бара (в future-паддинге — кратно step от последнего бара)."""
    times = np.asarray(times_ms, dtype=np.int64)
    n = int(times.size)
    step = max(1, int(step_ms)) if step_ms else 1
    if n == 0:
        return int(ts_ms)
    ts = int(ts_ms)
    if ts >= int(times[n - 1]):
        delta = ts - int(times[n - 1])
        return int(times[n - 1]) + round(delta / step) * step
    if ts <= int(times[0]):
        delta = int(times[0]) - ts
        return int(times[0]) - round(delta / step) * step
    return int(times[ts_to_bar_index(times, step, ts)])


def point_segment_distance(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= 0.0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def snap_to_ohlc(
    data,
    idx: int,
    y_value: float,
    geom: PanelGeometry,
    threshold_px: float = MAGNET_PX,
) -> float:
    """Ctrl-магнит: снап к ближайшему O/H/L/C бара, если курсор в пределах threshold_px."""
    n = int(getattr(data, "n", 0) or 0)
    if n <= 0 or idx < 0 or idx >= n:
        return y_value
    y_px = geom_value_to_y(geom, y_value)
    best_value = y_value
    best_dist = float("inf")
    for raw in (
        data.open[idx],
        data.high[idx],
        data.low[idx],
        data.close[idx],
    ):
        value = float(raw)
        if not math.isfinite(value):
            continue
        dist = abs(geom_value_to_y(geom, value) - y_px)
        if dist < best_dist:
            best_dist = dist
            best_value = value
    if best_dist <= float(threshold_px):
        return float(best_value)
    return y_value


# ==================== ПЕРЕМЕЩЕНИЕ (ОТ ORIGIN, БЕЗ ДРЕЙФА) ====================


def dragged_hline_value(origin_value: float, dv: float) -> float:
    return float(origin_value) + float(dv)


def dragged_vline_ts(origin_t: int, dt_ms: float, times_ms, step_ms: int) -> int:
    """Новая метка VLine: origin + dt, привязанная к сетке бара."""
    return snap_ts_ms(times_ms, step_ms, round(float(origin_t) + float(dt_ms)))


def dragged_trend_body(
    origin: tuple[int, float, int, float], dt_ms: float, dv: float
) -> tuple[int, float, int, float]:
    t1, v1, t2, v2 = origin
    return (
        round(float(t1) + float(dt_ms)),
        float(v1) + float(dv),
        round(float(t2) + float(dt_ms)),
        float(v2) + float(dv),
    )


# ==================== ХИТ-ТЕСТ РИСУНКОВ ====================


def hit_test_drawings(
    x: float,
    y: float,
    *,
    geoms: dict[str, PanelGeometry],
    hlines,
    trendlines,
    vlines,
    ts_to_x,
    selected_id: str | None = None,
    pile_top: float | None = None,
    pile_bottom: float | None = None,
) -> DrawingHit | None:
    """Приоритет: ручки тренда (выбранный -> остальные) -> тела (выбранный ->
    тренд -> hline -> vline; внутри группы — поздние сверху)."""
    if not geoms:
        return None
    x = float(x)
    y = float(y)
    if pile_top is None:
        pile_top = min(g.top for g in geoms.values())
    if pile_bottom is None:
        pile_bottom = max(g.bottom for g in geoms.values())

    def _trend_points(tl):
        geom = geoms.get(tl.panel_key)
        if geom is None:
            return None
        return (
            ts_to_x(tl.t1_ms),
            geom_value_to_y(geom, tl.v1),
            ts_to_x(tl.t2_ms),
            geom_value_to_y(geom, tl.v2),
            geom,
        )

    # 1) Ручки трендлайнов (выбранный имеет приоритет).
    ordered = list(reversed(list(trendlines)))
    if selected_id is not None:
        ordered.sort(key=lambda item: 0 if item.id == selected_id else 1)
    for tl in ordered:
        pts = _trend_points(tl)
        if pts is None:
            continue
        x1, y1, x2, y2, _geom = pts
        if math.hypot(x - x1, y - y1) <= HANDLE_HIT_PX:
            return DrawingHit("handle", tl.id, 1)
        if math.hypot(x - x2, y - y2) <= HANDLE_HIT_PX:
            return DrawingHit("handle", tl.id, 2)

    def _hit_trend(tl) -> DrawingHit | None:
        pts = _trend_points(tl)
        if pts is None:
            return None
        x1, y1, x2, y2, geom = pts
        if not (geom.left <= x <= geom.right and geom.top <= y <= geom.bottom):
            return None
        if point_segment_distance(x, y, x1, y1, x2, y2) <= BODY_HIT_PX:
            return DrawingHit("body", tl.id)
        return None

    def _hit_hline(hl) -> DrawingHit | None:
        geom = geoms.get(hl.panel_key)
        if geom is None:
            return None
        ly = geom_value_to_y(geom, hl.value)
        if geom.left <= x <= geom.right and abs(y - ly) <= BODY_HIT_PX:
            return DrawingHit("body", hl.id)
        return None

    def _hit_vline(vl) -> DrawingHit | None:
        if not any(g.left <= x <= g.right for g in geoms.values()):
            return None
        if not (pile_top <= y <= pile_bottom):
            return None
        vx = ts_to_x(vl.t_ms)
        if abs(x - vx) <= BODY_HIT_PX:
            return DrawingHit("body", vl.id)
        return None

    # 2) Тела: выбранный рисунок, затем тренд -> hline -> vline (поздние сверху).
    if selected_id is not None:
        for tl in trendlines:
            if tl.id == selected_id:
                hit = _hit_trend(tl)
                if hit is not None:
                    return hit
        for hl in hlines:
            if hl.id == selected_id:
                hit = _hit_hline(hl)
                if hit is not None:
                    return hit
        for vl in vlines:
            if vl.id == selected_id:
                hit = _hit_vline(vl)
                if hit is not None:
                    return hit
    for tl in reversed(list(trendlines)):
        if tl.id == selected_id:
            continue
        hit = _hit_trend(tl)
        if hit is not None:
            return hit
    for hl in reversed(list(hlines)):
        if hl.id == selected_id:
            continue
        hit = _hit_hline(hl)
        if hit is not None:
            return hit
    for vl in reversed(list(vlines)):
        if vl.id == selected_id:
            continue
        hit = _hit_vline(vl)
        if hit is not None:
            return hit
    return None


# ==================== МАТЕМАТИКА ЛИНЕЙКИ ====================


@dataclass(frozen=True)
class MeasureStats:
    bars_count: int
    duration_ms: int
    price_delta_abs: float | None = None
    price_delta_pct: float | None = None
    oi_delta_abs: float | None = None
    oi_delta_pct: float | None = None
    spot_cvd_delta_usd: float | None = None
    fut_cvd_delta_usd: float | None = None


def _sum_finite(arr, a: int, b: int) -> float | None:
    seg = np.asarray(arr[a : b + 1], dtype=np.float64)
    finite = seg[np.isfinite(seg)]
    if finite.size == 0:
        return None
    return float(finite.sum())


def compute_measure_stats(
    data,
    bundle=None,
    idx1: int = 0,
    idx2: int = 0,
    v1: float | None = None,
    v2: float | None = None,
    oi_unit: str = "coin",
) -> MeasureStats:
    """Статистика линейки между барами ``idx1`` и ``idx2``.

    Нормированный диапазон ``[a..b]`` (``a=min(idx1,idx2)``, ``b=max(idx1,idx2)``):
      - ``bars_count = b - a + 1``;
      - ``duration_ms = times[b] - times[a] + step_ms`` (включая длительность баров;
        один бар -> ``step_ms``).

    CVD-потоки (``spot_cvd_delta_usd`` / ``fut_cvd_delta_usd``): сумма конечных
    значений ``data.spot_delta[a:b+1]`` / ``data.fut_delta[a:b+1]`` (оба граничных
    бара включительно). Это строго устойчиво к сбросу CVD в 00:00 UTC
    (``engine._cumulative_cvd``). В режиме ``"window"`` эта сумма равна
    ``cvd[b] - cvd[a-1]`` (или ``cvd[b]`` при ``a == 0``), но НЕ ``cvd[b] - cvd[a]``.
    Если в срезе нет ни одного конечного значения -> ``None``.

    Направление: все четыре дельты следуют направлению ``idx1 -> idx2``.
    При обратном перетаскивании (``idx2 < idx1``) CVD-суммы за диапазон
    инвертируются знаком; цена и OI считаются как ``значение[idx2] - значение[idx1]``.

    Цена: ``v2 - v1`` и ``pct`` от ``v1`` (если оба конечны; передаются только для
    линейки, начатой на панели ``"price"``), иначе ``close[idx2] - close[idx1]``.
    OI: ``oi_total[idx2] - oi_total[idx1]``; ``None``, если любой конец NaN,
    ``pct is None`` при ``oi_total[idx1] <= 0``.
    """
    n = int(getattr(data, "n", 0) or 0)
    if n <= 0:
        return MeasureStats(0, 0)
    i1 = max(0, min(n - 1, int(idx1)))
    i2 = max(0, min(n - 1, int(idx2)))
    a = min(i1, i2)
    b = max(i1, i2)
    times = data.times_ms
    step = max(1, int(data.step_ms))
    bars_count = b - a + 1
    duration_ms = int(times[b]) - int(times[a]) + step
    reverse = i2 < i1

    price_abs: float | None = None
    price_pct: float | None = None
    if (
        v1 is not None
        and v2 is not None
        and math.isfinite(float(v1))
        and math.isfinite(float(v2))
    ):
        p1 = float(v1)
        p2 = float(v2)
        price_abs = p2 - p1
        if p1 != 0.0:
            price_pct = price_abs / p1 * 100.0
    else:
        c1 = float(data.close[i1])
        c2 = float(data.close[i2])
        if math.isfinite(c1) and math.isfinite(c2):
            price_abs = c2 - c1
            if c1 != 0.0:
                price_pct = price_abs / c1 * 100.0

    oi_abs: float | None = None
    oi_pct: float | None = None
    use_usd = str(oi_unit).lower() == "usd"
    oi_arr = getattr(data, "oi_total_usd", None) if use_usd else None
    if oi_arr is None or int(np.asarray(oi_arr).size) != n:
        oi_arr = data.oi_total
    o1 = float(oi_arr[i1])
    o2 = float(oi_arr[i2])
    if math.isfinite(o1) and math.isfinite(o2):
        oi_abs = o2 - o1
        if o1 > 0.0:
            oi_pct = oi_abs / o1 * 100.0

    spot_delta = _sum_finite(data.spot_delta, a, b)
    fut_delta = _sum_finite(data.fut_delta, a, b)
    if reverse:
        if spot_delta is not None:
            spot_delta = -spot_delta
        if fut_delta is not None:
            fut_delta = -fut_delta

    return MeasureStats(
        bars_count=bars_count,
        duration_ms=duration_ms,
        price_delta_abs=price_abs,
        price_delta_pct=price_pct,
        oi_delta_abs=oi_abs,
        oi_delta_pct=oi_pct,
        spot_cvd_delta_usd=spot_delta,
        fut_cvd_delta_usd=fut_delta,
    )


def format_duration(duration_ms: int) -> str:
    """Компактная длительность: ``3д 4ч`` / ``14ч 15м`` / ``45м``."""
    total_minutes = max(0, int(duration_ms)) // 60_000
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days > 0:
        return f"{days}д {hours}ч"
    if hours > 0:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"
