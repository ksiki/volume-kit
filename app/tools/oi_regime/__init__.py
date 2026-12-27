"""Инструмент OI & Delta Regime.

Импорт ``OIRegimeTool`` ленивый, чтобы чистые подмодули (геометрия, профили,
движок) можно было импортировать и тестировать без загрузки Qt.
"""

from __future__ import annotations

from typing import Any

__all__ = ["OIRegimeTool"]


def __getattr__(name: str) -> Any:
    if name == "OIRegimeTool":
        from app.tools.oi_regime.tool import OIRegimeTool

        return OIRegimeTool
    raise AttributeError(name)
