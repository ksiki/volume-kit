"""Пакет графика OI & Delta Regime: декомпозиция бывшего chart_widget.py.

Пакет намеренно не импортирует виджет при загрузке: геометрию и чистые
модули можно тестировать без Qt.
"""

from __future__ import annotations

from typing import Any

__all__ = ["OIRegimeChart"]


def __getattr__(name: str) -> Any:
    if name == "OIRegimeChart":
        from app.tools.oi_regime.chart.widget import OIRegimeChart

        return OIRegimeChart
    raise AttributeError(name)

