"""Якорение отображаемого CVD к первому видимому бару (чистый NumPy, без Qt).

Режим ``visible`` не пересчитывает CVD в движке и не требует сети: полный
cumsum уже посчитан, а при отрисовке/чтении заголовка достаточно вычесть
одно постоянное смещение, чтобы первый конечный видимый бар начал кривую с 0.
"""

from __future__ import annotations

import numpy as np


def rebase_visible(
    cvd: np.ndarray, delta: np.ndarray, first: int, last: int
) -> float:
    """Смещение CVD, при котором на первом конечном видимом баре значение == delta.

    ``offset = cvd[k] - delta[k]`` (если ``delta[k]`` конечна), иначе ``cvd[k]``.
    Формула не опирается на ``cvd[k - 1]``, поэтому полностью устойчива к
    NaN-разрыву перед ``k`` и гарантирует ``rebased[k] == delta[k]``.
    Возвращает ``0.0``, если в окне ``[first..last]`` нет конечных значений
    или окно пустое.
    """
    values = np.asarray(cvd, dtype=np.float64)
    deltas = np.asarray(delta, dtype=np.float64)
    n = int(values.size)
    if n <= 0:
        return 0.0
    lo = max(0, int(first))
    hi = min(n - 1, int(last))
    if hi < lo:
        return 0.0
    window = values[lo : hi + 1]
    finite = np.flatnonzero(np.isfinite(window))
    if finite.size == 0:
        return 0.0
    k = lo + int(finite[0])
    value = float(values[k])
    if k < deltas.size and np.isfinite(deltas[k]):
        return value - float(deltas[k])
    return value


def rebase_at_index(
    cvd: np.ndarray, delta: np.ndarray, anchor_index: int
) -> float:
    """Смещение CVD для ручного якоря на конкретном баре ``anchor_index``.

    Формула та же, что у :func:`rebase_visible`: ``cvd[k] - delta[k]``, чтобы
    на якорном баре значение стало равным ``delta[k]`` (NaN-safe, без опоры на
    ``cvd[k - 1]``). Если на ``anchor_index`` значение не конечно — берётся
    ближайший конечный бар. Возвращает ``0.0`` при отсутствии конечных баров.
    """
    values = np.asarray(cvd, dtype=np.float64)
    deltas = np.asarray(delta, dtype=np.float64)
    n = int(values.size)
    if n <= 0:
        return 0.0
    idx = int(anchor_index)
    if idx < 0 or idx >= n or not np.isfinite(values[idx]):
        finite = np.flatnonzero(np.isfinite(values))
        if finite.size == 0:
            return 0.0
        pos = int(np.argmin(np.abs(finite - idx)))
        idx = int(finite[pos])
    value = float(values[idx])
    if idx < deltas.size and np.isfinite(deltas[idx]):
        return value - float(deltas[idx])
    return value


def index_for_ts(times_ms: np.ndarray, ts_ms: int | None) -> int | None:
    """Точный индекс бара по ``open_time_ms`` (None, если такого бара нет)."""
    if ts_ms is None:
        return None
    times = np.asarray(times_ms, dtype=np.int64)
    if times.size == 0:
        return None
    target = int(ts_ms)
    pos = int(np.searchsorted(times, target, side="left"))
    if pos < times.size and int(times[pos]) == target:
        return pos
    return None
