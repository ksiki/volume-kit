"""Обратная совместимость: график OI & Delta Regime переехал в пакет ``chart/``.

Публичный импорт ``from app.tools.oi_regime.chart_widget import OIRegimeChart``
и константы/форматтеры, которые использовали соседние модули (легенда,
CVD-график), сохранены без изменений.
"""

from app.tools.oi_regime.chart.geometry import DEFAULT_VIEW_BARS, MIN_VIEW_BARS
from app.tools.oi_regime.chart.render_price import (
    ABSORPTION_COLOR,
    ANOMALY_ALPHA_MAX,
    ANOMALY_ALPHA_MIN,
    MULTI_RIBBON_HEIGHT,
    RESISTANCE_COLOR,
    STANDALONE_COLOR,
    SUPPORT_COLOR,
)
from app.tools.oi_regime.chart.render_z import (
    Z_BAR_HIGH_NEGATIVE,
    Z_BAR_HIGH_POSITIVE,
    Z_BAR_LOW_NEGATIVE,
    Z_BAR_LOW_POSITIVE,
    Z_BAR_SPOT,
    Z_THRESHOLD_COLOR,
    Z_Y_MAX_CEIL,
    Z_Y_MAX_FACTOR,
    Z_Y_MAX_FLOOR,
    z_soft_cap,
)
from app.tools.oi_regime.chart.tooltip import (
    _fmt_atr_short,
    _fmt_duration,
    _fmt_num,
    _fmt_z,
    _plural_bars,
)
from app.tools.oi_regime.chart.render_price import _fmt_price
from app.tools.oi_regime.chart.widget import OIRegimeChart

__all__ = [
    "ABSORPTION_COLOR",
    "ANOMALY_ALPHA_MAX",
    "ANOMALY_ALPHA_MIN",
    "DEFAULT_VIEW_BARS",
    "MIN_VIEW_BARS",
    "MULTI_RIBBON_HEIGHT",
    "OIRegimeChart",
    "RESISTANCE_COLOR",
    "STANDALONE_COLOR",
    "SUPPORT_COLOR",
    "Z_BAR_HIGH_NEGATIVE",
    "Z_BAR_HIGH_POSITIVE",
    "Z_BAR_LOW_NEGATIVE",
    "Z_BAR_LOW_POSITIVE",
    "Z_BAR_SPOT",
    "Z_THRESHOLD_COLOR",
    "Z_Y_MAX_CEIL",
    "Z_Y_MAX_FACTOR",
    "Z_Y_MAX_FLOOR",
    "_fmt_atr_short",
    "_fmt_duration",
    "_fmt_num",
    "_fmt_price",
    "_fmt_z",
    "_plural_bars",
    "z_soft_cap",
]
