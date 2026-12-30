"""Персистентное JSON-хранилище рисунков CVD & OI Flow (без зависимостей от Qt).

Фигуры сохраняются в координатах данных графика (время в мс, значение панели),
а не в экранных пикселях, поэтому корректно переживают ресайз, зум и приход
новых данных в Live-режиме.

Формат файла::

    {
      "version": 1,
      "symbols": {
        "BTCUSDT": {
          "hlines": [{"id", "panel_key", "value", "color", "scope": {...}}],
          "trendlines": [{"id", "panel_key", "t1_ms", "v1", "t2_ms", "v2",
                          "color", "scope": {...}}],
          "vlines": [{"id", "t_ms", "color"}]
        }
      }
    }

Чтение и запись никогда не бросают исключений наружу: повреждённый JSON,
неизвестная версия или битые элементы не должны ронять график. Запись
атомарная (tmp-файл + ``os.replace``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any

from app.tools.cvd_oi_flow.drawings import (
    DEFAULT_DRAW_COLOR,
    DrawingScope,
    DrawingSet,
    HLine,
    TrendLine,
    VLine,
)

log = logging.getLogger(__name__)

STORAGE_VERSION = 1


# ==================== СЕРИАЛИЗАЦИЯ ====================


def _scope_to_dict(scope: DrawingScope | None) -> dict[str, Any]:
    if scope is None:
        return {}
    payload: dict[str, Any] = {}
    if scope.timeframe is not None:
        payload["timeframe"] = str(scope.timeframe)
    if scope.oi_mode is not None:
        payload["oi_mode"] = str(scope.oi_mode)
    if scope.oi_show_exchanges is not None:
        payload["oi_show_exchanges"] = bool(scope.oi_show_exchanges)
    if scope.cvd_mode is not None:
        payload["cvd_mode"] = str(scope.cvd_mode)
    return payload


def _scope_from_dict(raw: Any) -> DrawingScope:
    if not isinstance(raw, dict):
        return DrawingScope()

    def _opt_str(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    exchanges_raw = raw.get("oi_show_exchanges")
    exchanges = bool(exchanges_raw) if isinstance(exchanges_raw, bool) else None
    return DrawingScope(
        timeframe=_opt_str("timeframe"),
        oi_mode=_opt_str("oi_mode"),
        oi_show_exchanges=exchanges,
        cvd_mode=_opt_str("cvd_mode"),
    )


def _hline_to_dict(item: HLine) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "panel_key": str(item.panel_key),
        "value": float(item.value),
        "color": str(item.color),
        "scope": _scope_to_dict(item.scope),
    }


def _trend_to_dict(item: TrendLine) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "panel_key": str(item.panel_key),
        "t1_ms": int(item.t1_ms),
        "v1": float(item.v1),
        "t2_ms": int(item.t2_ms),
        "v2": float(item.v2),
        "color": str(item.color),
        "scope": _scope_to_dict(item.scope),
    }


def _vline_to_dict(item: VLine) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "t_ms": int(item.t_ms),
        "color": str(item.color),
    }


def drawings_to_dict(drawings: DrawingSet) -> dict[str, Any]:
    """Сериализует набор рисунков символа (без ``selected_id``/линейки)."""
    return {
        "hlines": [_hline_to_dict(item) for item in drawings.hlines],
        "trendlines": [_trend_to_dict(item) for item in drawings.trendlines],
        "vlines": [_vline_to_dict(item) for item in drawings.vlines],
    }


# ==================== ВАЛИДАЦИЯ ====================


def _as_finite_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _as_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return int(raw)
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        return int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                return None
            return int(number) if math.isfinite(number) and number.is_integer() else None
    return None


def _as_id(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _as_color(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_DRAW_COLOR


def _parse_hlines(raw: Any) -> list[HLine]:
    result: list[HLine] = []
    if not isinstance(raw, list):
        return result
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        drawing_id = _as_id(entry.get("id"))
        panel_key = _as_id(entry.get("panel_key"))
        value = _as_finite_float(entry.get("value"))
        if drawing_id is None or panel_key is None or value is None:
            continue
        result.append(
            HLine(
                id=drawing_id,
                panel_key=panel_key,
                value=float(value),
                color=_as_color(entry.get("color")),
                scope=_scope_from_dict(entry.get("scope")),
            )
        )
    return result


def _parse_trendlines(raw: Any) -> list[TrendLine]:
    result: list[TrendLine] = []
    if not isinstance(raw, list):
        return result
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        drawing_id = _as_id(entry.get("id"))
        panel_key = _as_id(entry.get("panel_key"))
        t1 = _as_int(entry.get("t1_ms"))
        t2 = _as_int(entry.get("t2_ms"))
        v1 = _as_finite_float(entry.get("v1"))
        v2 = _as_finite_float(entry.get("v2"))
        if (
            drawing_id is None
            or panel_key is None
            or t1 is None
            or t2 is None
            or v1 is None
            or v2 is None
        ):
            continue
        result.append(
            TrendLine(
                id=drawing_id,
                panel_key=panel_key,
                t1_ms=int(t1),
                v1=float(v1),
                t2_ms=int(t2),
                v2=float(v2),
                color=_as_color(entry.get("color")),
                scope=_scope_from_dict(entry.get("scope")),
            )
        )
    return result


def _parse_vlines(raw: Any) -> list[VLine]:
    result: list[VLine] = []
    if not isinstance(raw, list):
        return result
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        drawing_id = _as_id(entry.get("id"))
        t_ms = _as_int(entry.get("t_ms"))
        if drawing_id is None or t_ms is None:
            continue
        result.append(
            VLine(
                id=drawing_id,
                t_ms=int(t_ms),
                color=_as_color(entry.get("color")),
            )
        )
    return result


def drawings_from_dict(raw: Any) -> DrawingSet:
    """Восстанавливает ``DrawingSet`` из словаря; битые элементы пропускаются."""
    if not isinstance(raw, dict):
        return DrawingSet()
    return DrawingSet(
        hlines=_parse_hlines(raw.get("hlines")),
        trendlines=_parse_trendlines(raw.get("trendlines")),
        vlines=_parse_vlines(raw.get("vlines")),
    )




# ==================== РЕПОЗИТОРИЙ ====================


class DrawingsRepository:
    """Файловое JSON-хранилище рисунков, ключ — тикер (символ)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        return str(symbol).strip().upper()

    def _read_root(self) -> dict[str, Any]:
        empty: dict[str, Any] = {"version": STORAGE_VERSION, "symbols": {}}
        try:
            if not self._path.is_file():
                return empty
            raw_text = self._path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception:
            log.warning(
                "Не удалось прочитать хранилище рисунков %s — используется пустой набор",
                self._path,
                exc_info=True,
            )
            return empty
        if not isinstance(data, dict):
            log.warning("Хранилище рисунков %s повреждено: ожидался JSON-объект", self._path)
            return empty
        version = _as_int(data.get("version"))
        if version != STORAGE_VERSION:
            log.warning(
                "Хранилище рисунков %s имеет неподдерживаемую версию %r (ожидается %d)",
                self._path,
                data.get("version"),
                STORAGE_VERSION,
            )
            return empty
        symbols = data.get("symbols")
        if not isinstance(symbols, dict):
            return empty
        return {"version": STORAGE_VERSION, "symbols": dict(symbols)}

    def _write_root(self, root: dict[str, Any]) -> None:
        payload = json.dumps(root, ensure_ascii=False, indent=2) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(self._path.name + ".tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self._path)

    def load_symbol(self, symbol: str) -> DrawingSet | None:
        """Возвращает сохранённый набор символа или ``None``, если записи нет."""
        key = self._normalize_symbol(symbol)
        if not key:
            return None
        with self._lock:
            root = self._read_root()
            raw = root["symbols"].get(key)
        if raw is None:
            return None
        return drawings_from_dict(raw)

    def save_symbol(self, symbol: str, drawings: DrawingSet) -> None:
        """Сохраняет набор рисунков символа (атомарно). Ошибки только логируются."""
        key = self._normalize_symbol(symbol)
        if not key:
            return
        serialized = drawings_to_dict(drawings)
        with self._lock:
            try:
                root = self._read_root()
                root["symbols"][key] = serialized
                self._write_root(root)
            except Exception:
                log.warning(
                    "Не удалось сохранить рисунки для %s в %s",
                    key,
                    self._path,
                    exc_info=True,
                )

    def delete_symbol(self, symbol: str) -> None:
        """Удаляет сохранённые рисунки только указанного символа."""
        key = self._normalize_symbol(symbol)
        if not key:
            return
        with self._lock:
            try:
                root = self._read_root()
                if key not in root["symbols"]:
                    return
                root["symbols"].pop(key, None)
                self._write_root(root)
            except Exception:
                log.warning(
                    "Не удалось удалить рисунки для %s из %s",
                    key,
                    self._path,
                    exc_info=True,
                )
