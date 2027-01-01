"""Настройки приложения: дефолты, валидация и сервис доступа к config.json."""

import copy
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.paths import CONFIG_PATH

# ===================== ДЕФОЛТНЫЕ НАСТРОЙКИ =====================
# В JSON ключи словарей всегда строковые, а вместо бесконечности (inf) используется null
DEFAULT_CONFIG: dict[str, Any] = {
    "SYMBOL": "BTCUSDT",
    # Список отслеживаемых тикеров для быстрого переключения в топбаре.
    # Полностью совместим с SYMBOL: текущий SYMBOL всегда присутствует в списке.
    "WATCHLIST_SYMBOLS": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    # ВАЖНО: асимметрия 15/30 — осознанное требование торговой стратегии.
    # Binance Spot (15) — старший контекст, ByBit Futures (30) — более мелкая
    # сетка для точки входа. Не выравнивать без отдельного решения по стратегии.
    "SPOT_CLUSTERS": 15,
    "FUTURES_CLUSTERS": 30,
    "DAYS_BINANCE_4H": 120,
    "DAYS_BINANCE_1H": 60,
    "DAYS_BINANCE_15M": 30,
    "DAYS_BINANCE_5M": 7,
    "DAYS_BYBIT_1H": 60,
    "DAYS_BYBIT_15M": 30,
    "DAYS_BYBIT_5M": 7,
    "CLUSTER_MODE": "round",
    "ATR_LOOKBACK_DAYS": {
        "5": 7,
        "15": 14,
        "60": 21,
        "240": 45,
        "1440": 90,
    },
    "ATR_WINSOR_PCT": 95.0,
    # Робастный потолок TR через MAD: upper = median + k * 1.4826 * MAD (при MAD > 0).
    # Берётся min(p95-квантиль, MAD-потолок), чтобы винзоризация не «залипала»
    # при затяжном стрессе длиннее 5% окна.
    "ATR_MAD_CAP_K": 3.0,
    # Единое правило фильтра выходных (Сб/Вс UTC) для всех ТФ <= порога (в минутах).
    # 240 => 5m/15m/1h/4h фильтруются одинаково; 1d (1440) — нет.
    "WEEKEND_FILTER_MAX_TF": 240,
    "SCALE_ROUNDING_RULES": [
        [20, 1],
        [50, 2],
        [100, 5],
        [250, 10],
        [500, 25],
        [1000, 50],
        [2500, 100],
        [5000, 250],
        [None, 500],
    ],
    "HALF_LIFE_DAYS": {
        "5": 2.0,
        "15": 7.0,
        "60": 14.0,
        "240": 30.0,
        "1440": 60.0,
    },
    "OUTLIER_DAY_MAX_RATIO": 2.5,
    "OUTLIER_DAY_MIN_WEIGHT": 0.15,
    "DOWNLOAD_WORKERS": 4,
    "TZ_OFFSET_HOURS": 0,
    "CONSOLE_TOP_ROWS": 0,
    "SAVE_SORTED_CSV": False,
    # Общие переключатели бирж OI (используются CVD & OI Flow)
    "OI_USE_BYBIT": True,
    "OI_USE_OKX": True,
    # CVD & OI Flow
    "CVD_DEFAULT_TIMEFRAME": "1h",
    "CVD_VISIBLE_BARS": 400,
    "CVD_HISTORY_BARS": 5000,
    "CVD_CACHE_ENABLED": True,
    "CVD_REFRESH_SEC": 60,
    "CVD_CVD_MODE": "window",
    "CVD_PRICE_MODE": "candles",
    "CVD_OI_MODE": "line",
    "CVD_OI_UNIT": "coin",
    "CVD_OI_SHOW_EXCHANGES": False,
    "CVD_SHOW_BAR_DELTA": True,
    "CVD_SHOW_PRICE": True,
    "CVD_SHOW_OI": True,
    "CVD_SHOW_SPOT_CVD": True,
    "CVD_SHOW_FUT_CVD": True,
    "CVD_SHOW_FUNDING": True,
    "CVD_SHOW_BASIS": False,
    "CVD_SHOW_REGIME": False,
    "CVD_SHOW_ABSORPTION": False,
    "CVD_LIVE_ENABLED": True,
    # Веса высот панелей CVD & OI Flow (нормализованная сумма = 1.0).
    # Пропорции 5 старых панелей при скрытом "basis" сохранены точно:
    # 0.288/0.9 = 0.32, 0.153/0.9 = 0.17, 0.180/0.9 = 0.20, 0.099/0.9 = 0.11.
    "CVD_PANEL_WEIGHTS": {
        "price": 0.288,
        "oi": 0.153,
        "spot_cvd": 0.180,
        "fut_cvd": 0.180,
        "funding": 0.099,
        "basis": 0.100,
    },
    # Веб-инструменты Coinglass: дополнительные query-параметры ссылки
    "LIQ_HEATMAP_QUERY": "",
    "OB_HEATMAP_QUERY": "",
    # Altseason Detector & Market Rotation Analyzer
    "ALTSEASON_UNIVERSE_SIZE": 50,  # 30 | 50 | 75 | 100
    "ALTSEASON_WINDOW_DAYS": 180,   # 90 | 180 | 365
    "ALTSEASON_VOLUME_BASIS": "both",  # spot | fut | both
}

ALTSEASON_UNIVERSE_SIZES: tuple[int, ...] = (30, 50, 75, 100)
ALTSEASON_WINDOW_DAYS_ALLOWED: tuple[int, ...] = (90, 180, 365)
ALTSEASON_VOLUME_BASES: tuple[str, ...] = ("spot", "fut", "both")


def _clamp(value: float, low: float, high: float) -> float:
    """Ограничивает значение диапазоном [low, high]."""
    return max(low, min(high, value))


def _write_config(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _load_or_create_config(config_path: Path) -> dict[str, Any]:
    """Читает config.json рядом с приложением; при отсутствии создаёт файл с дефолтами."""
    if not config_path.exists():
        defaults = copy.deepcopy(DEFAULT_CONFIG)
        _write_config(config_path, defaults)
        print(f"[Config] Создан файл настроек по умолчанию: {config_path}")
        return defaults

    try:
        raw_text = config_path.read_text(encoding="utf-8")
        user_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Ошибка синтаксиса в {config_path} (строка {exc.lineno}, столбец {exc.colno}): {exc.msg}"
        ) from exc

    if not isinstance(user_data, dict):
        raise RuntimeError(  # noqa: TRY004 - сохраняем RuntimeError для совместимости
            f"Файл {config_path} должен содержать JSON-объект {{...}}"
        )

    # Подмешиваем недостающие ключи из дефолтов (защита при обновлениях или случайном удалении поля)
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(user_data)

    # Удалённые/устаревшие ключи (например, настройки удалённого инструмента) отбрасываем.
    # normalize_config работает только с ключами DEFAULT_CONFIG, поэтому compat-полей вне
    # этого набора нет: обратная совместимость обеспечивается подстановкой недостающих ключей выше.
    missing_keys = [k for k in DEFAULT_CONFIG if k not in user_data]
    unknown_keys = [k for k in user_data if k not in DEFAULT_CONFIG]
    for key in unknown_keys:
        merged.pop(key, None)

    # Защита от вручную испорченного CLUSTER_MODE: неизвестный режим -> 'round'.
    raw_mode = merged.get("CLUSTER_MODE")
    sanitized_mode = _sanitize_cluster_mode(raw_mode)
    mode_changed = sanitized_mode != str(raw_mode)
    merged["CLUSTER_MODE"] = sanitized_mode

    if missing_keys or unknown_keys or mode_changed:
        _write_config(config_path, merged)
        if missing_keys:
            print(
                f"[Config] В {config_path.name} добавлены недостающие параметры: {', '.join(missing_keys)}"
            )
        if unknown_keys:
            print(
                f"[Config] В {config_path.name} удалены устаревшие параметры: {', '.join(unknown_keys)}"
            )

    return merged


def _normalize_query(raw: Any) -> str:
    """Приводит query-строку к виду без ведущих '?' и '&'."""
    return str(raw).strip().lstrip("?&").strip()


def _parse_int_map(raw: dict[str, Any]) -> dict[int, int]:
    return {int(k): int(v) for k, v in raw.items()}


_CLUSTER_MODES: tuple[str, ...] = ("round", "floor")

# Фолбэк для half-life, если ключ ТФ отсутствует и в дефолтах, и в конфиге.
DEFAULT_HALF_LIFE_DAYS: float = 7.0


def _sanitize_cluster_mode(raw: Any) -> str:
    """Приводит CLUSTER_MODE к допустимому значению; неизвестное -> дефолт 'round'."""
    mode = str(raw).strip().lower()
    return mode if mode in _CLUSTER_MODES else "round"


def _parse_positive_float_map(
    raw: Any,
    defaults: dict[str, Any],
    label: str,
) -> dict[str, float]:
    """Разбирает словарь {ТФ: положительный float}; невалидные значения -> дефолт.

    ``defaults`` — эталонный словарь (из DEFAULT_CONFIG) с ключами-строками.
    Для ключа, отсутствующего в дефолтах, используется ``DEFAULT_HALF_LIFE_DAYS``,
    чтобы нулевой/битый half-life никогда не попадал в расчёт (деление на ноль
    в весах time-decay).
    """
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{label} должен быть непустым словарём")
    clean: dict[str, float] = {}
    for key, value in raw.items():
        tf_key = str(int(key))
        fallback = float(defaults.get(tf_key, DEFAULT_HALF_LIFE_DAYS))
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = fallback
        if not math.isfinite(number) or number <= 0.0:
            number = fallback
        clean[tf_key] = number
    return clean


def _parse_positive_float(raw: Any, default: float, *, minimum: float) -> float:
    """Положительный float из конфига с откатом к дефолту при мусоре."""
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or number < minimum:
        return default
    return number


def _parse_choice_int(raw: Any, *, default: int, allowed: tuple[int, ...]) -> int:
    """Целое из фиксированного набора; мусор/недопустимое значение -> default."""
    try:
        number = int(float(raw))
    except (TypeError, ValueError):
        return default
    return number if number in allowed else default


def _sanitize_volume_basis(raw: Any) -> str:
    """ALTSEASON_VOLUME_BASIS: spot|fut|both; неизвестное -> дефолт."""
    candidate = str(raw).strip().lower()
    if candidate in ALTSEASON_VOLUME_BASES:
        return candidate
    return str(DEFAULT_CONFIG["ALTSEASON_VOLUME_BASIS"])


def _parse_scale_rules(raw: list[list[Any]]) -> list[tuple[float, int]]:
    rules: list[tuple[float, int]] = []
    for limit, step in raw:
        limit_val = float("inf") if limit is None or str(limit).lower() == "inf" else float(limit)
        rules.append((limit_val, int(step)))
    return rules


_PANEL_WEIGHT_KEYS: tuple[str, ...] = (
    "price",
    "oi",
    "spot_cvd",
    "fut_cvd",
    "funding",
    "basis",
)
_PANEL_WEIGHT_MIN = 0.05
_PANEL_WEIGHT_MAX = 0.60


def _parse_panel_weights(raw: Any) -> dict[str, float]:
    """Нормализует CVD_PANEL_WEIGHTS: clamp [0.05, 0.60] и сумма строго 1.0.

    Обратная совместимость: легаси-словарь из 5 ключей без ``basis``
    получает дефолтный вес ``basis`` (0.100), после чего вся шестёрка
    нормализуется к 1.0 — относительные пропорции 5 видимых панелей
    сохраняются с точностью до масштаба (идентичны при скрытой панели).
    """
    defaults: dict[str, float] = DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"]
    values: dict[str, float] = {}
    for key in _PANEL_WEIGHT_KEYS:
        candidate: Any = None
        if isinstance(raw, dict) and key in raw:
            candidate = raw[key]
        try:
            number = float(candidate) if candidate is not None else float(defaults[key])
        except (TypeError, ValueError):
            number = float(defaults[key])
        if not math.isfinite(number):
            number = float(defaults[key])
        values[key] = min(_PANEL_WEIGHT_MAX, max(_PANEL_WEIGHT_MIN, number))
    total = sum(values.values())
    if total <= 0.0:
        return {key: float(defaults[key]) for key in _PANEL_WEIGHT_KEYS}
    return {key: round(values[key] / total, 6) for key in _PANEL_WEIGHT_KEYS}


def _parse_watchlist(raw: Any, symbol: str) -> list[str]:
    """Разбирает WATCHLIST_SYMBOLS: уникальные тикеры в верхнем регистре + текущий SYMBOL."""
    items: list[Any]
    if isinstance(raw, str):
        items = [part.strip() for part in raw.replace(";", ",").split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = list(DEFAULT_CONFIG["WATCHLIST_SYMBOLS"])
    result: list[str] = []
    for item in items:
        clean = str(item).strip().upper()
        if clean and clean not in result:
            result.append(clean)
    if symbol and symbol not in result:
        result.insert(0, symbol)
    if not result:
        result = [symbol or "BTCUSDT"]
    return result


def normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Валидирует и приводит словарь настроек к каноническому виду для сохранения в JSON."""
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(data)

    symbol = str(merged["SYMBOL"]).strip().upper()
    if not symbol:
        raise ValueError("Поле SYMBOL не может быть пустым")
    watchlist = _parse_watchlist(merged.get("WATCHLIST_SYMBOLS"), symbol)

    cluster_mode = str(merged["CLUSTER_MODE"]).strip().lower()
    if cluster_mode not in _CLUSTER_MODES:
        raise ValueError("CLUSTER_MODE должен быть 'round' или 'floor'")

    atr_map_raw = merged["ATR_LOOKBACK_DAYS"]
    if not isinstance(atr_map_raw, dict) or not atr_map_raw:
        raise ValueError("ATR_LOOKBACK_DAYS должен быть непустым словарём")
    atr_map = {str(int(k)): int(v) for k, v in atr_map_raw.items()}

    hl_map = _parse_positive_float_map(
        merged["HALF_LIFE_DAYS"],
        DEFAULT_CONFIG["HALF_LIFE_DAYS"],
        "HALF_LIFE_DAYS",
    )

    atr_mad_cap_k = _parse_positive_float(
        merged.get("ATR_MAD_CAP_K", DEFAULT_CONFIG["ATR_MAD_CAP_K"]),
        float(DEFAULT_CONFIG["ATR_MAD_CAP_K"]),
        minimum=1e-9,
    )

    weekend_filter_max_tf = int(
        _clamp(
            _parse_positive_float(
                merged.get("WEEKEND_FILTER_MAX_TF", DEFAULT_CONFIG["WEEKEND_FILTER_MAX_TF"]),
                float(DEFAULT_CONFIG["WEEKEND_FILTER_MAX_TF"]),
                minimum=0.0,
            ),
            0.0,
            1440.0,
        )
    )

    rules_raw = merged["SCALE_ROUNDING_RULES"]
    if not isinstance(rules_raw, list) or not rules_raw:
        raise ValueError("SCALE_ROUNDING_RULES должен быть непустым списком правил")
    clean_rules: list[list[Any]] = []
    for item in rules_raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("Каждое правило в SCALE_ROUNDING_RULES должно содержать [порог, шаг]")
        limit, step = item
        if limit is None or str(limit).strip().lower() in ("", "none", "null", "inf", "∞"):
            limit_clean: int | float | None = None
        else:
            num = float(limit)
            limit_clean = int(num) if num.is_integer() else num
        step_clean = int(step)
        if step_clean <= 0:
            raise ValueError("Шаг округления в SCALE_ROUNDING_RULES должен быть > 0")
        clean_rules.append([limit_clean, step_clean])

    cvd_timeframe = str(merged["CVD_DEFAULT_TIMEFRAME"]).strip().lower()
    if cvd_timeframe not in ("5m", "15m", "1h", "4h"):
        raise ValueError("CVD_DEFAULT_TIMEFRAME должен быть одним из: 5m, 15m, 1h, 4h")
    cvd_mode = str(merged["CVD_CVD_MODE"]).strip().lower()
    if cvd_mode not in ("window", "visible", "utc", "week"):
        raise ValueError(
            "CVD_CVD_MODE должен быть одним из: window, visible, utc, week"
        )
    cvd_price_mode = str(merged["CVD_PRICE_MODE"]).strip().lower()
    if cvd_price_mode not in ("candles", "line"):
        raise ValueError("CVD_PRICE_MODE должен быть 'candles' или 'line'")
    cvd_oi_mode = str(merged["CVD_OI_MODE"]).strip().lower()
    if cvd_oi_mode not in ("line", "delta", "line_delta"):
        raise ValueError("CVD_OI_MODE должен быть одним из: line, delta, line_delta")
    cvd_oi_unit = str(merged["CVD_OI_UNIT"]).strip().lower()
    if cvd_oi_unit not in ("coin", "usd"):
        raise ValueError("CVD_OI_UNIT должен быть 'coin' или 'usd'")

    altseason_universe_size = _parse_choice_int(
        merged.get("ALTSEASON_UNIVERSE_SIZE"),
        default=int(DEFAULT_CONFIG["ALTSEASON_UNIVERSE_SIZE"]),
        allowed=ALTSEASON_UNIVERSE_SIZES,
    )
    altseason_window_days = _parse_choice_int(
        merged.get("ALTSEASON_WINDOW_DAYS"),
        default=int(DEFAULT_CONFIG["ALTSEASON_WINDOW_DAYS"]),
        allowed=ALTSEASON_WINDOW_DAYS_ALLOWED,
    )
    altseason_volume_basis = _sanitize_volume_basis(
        merged.get("ALTSEASON_VOLUME_BASIS", DEFAULT_CONFIG["ALTSEASON_VOLUME_BASIS"])
    )

    return {
        "SYMBOL": symbol,
        "WATCHLIST_SYMBOLS": watchlist,
        "SPOT_CLUSTERS": max(1, int(merged["SPOT_CLUSTERS"])),
        "FUTURES_CLUSTERS": max(1, int(merged["FUTURES_CLUSTERS"])),
        "DAYS_BINANCE_4H": max(1, int(merged["DAYS_BINANCE_4H"])),
        "DAYS_BINANCE_1H": max(1, int(merged["DAYS_BINANCE_1H"])),
        "DAYS_BINANCE_15M": max(1, int(merged["DAYS_BINANCE_15M"])),
        "DAYS_BINANCE_5M": max(1, int(merged["DAYS_BINANCE_5M"])),
        "DAYS_BYBIT_1H": max(1, int(merged["DAYS_BYBIT_1H"])),
        "DAYS_BYBIT_15M": max(1, int(merged["DAYS_BYBIT_15M"])),
        "DAYS_BYBIT_5M": max(1, int(merged["DAYS_BYBIT_5M"])),
        "CLUSTER_MODE": cluster_mode,
        "ATR_LOOKBACK_DAYS": atr_map,
        "ATR_WINSOR_PCT": float(merged["ATR_WINSOR_PCT"]),
        "ATR_MAD_CAP_K": atr_mad_cap_k,
        "WEEKEND_FILTER_MAX_TF": weekend_filter_max_tf,
        "SCALE_ROUNDING_RULES": clean_rules,
        "HALF_LIFE_DAYS": hl_map,
        "OUTLIER_DAY_MAX_RATIO": float(merged["OUTLIER_DAY_MAX_RATIO"]),
        "OUTLIER_DAY_MIN_WEIGHT": float(merged["OUTLIER_DAY_MIN_WEIGHT"]),
        "DOWNLOAD_WORKERS": max(1, int(merged["DOWNLOAD_WORKERS"])),
        "TZ_OFFSET_HOURS": int(merged["TZ_OFFSET_HOURS"]),
        "CONSOLE_TOP_ROWS": max(0, int(merged["CONSOLE_TOP_ROWS"])),
        "SAVE_SORTED_CSV": bool(merged["SAVE_SORTED_CSV"]),
        "OI_USE_BYBIT": bool(merged["OI_USE_BYBIT"]),
        "OI_USE_OKX": bool(merged["OI_USE_OKX"]),
        "CVD_DEFAULT_TIMEFRAME": cvd_timeframe,
        "CVD_VISIBLE_BARS": int(_clamp(int(merged["CVD_VISIBLE_BARS"]), 60, 400)),
        "CVD_HISTORY_BARS": int(_clamp(int(merged["CVD_HISTORY_BARS"]), 100, 5000)),
        "CVD_CACHE_ENABLED": bool(merged["CVD_CACHE_ENABLED"]),
        "CVD_REFRESH_SEC": int(_clamp(int(merged["CVD_REFRESH_SEC"]), 0, 120)),
        "CVD_CVD_MODE": cvd_mode,
        "CVD_PRICE_MODE": cvd_price_mode,
        "CVD_OI_MODE": cvd_oi_mode,
        "CVD_OI_UNIT": cvd_oi_unit,
        "CVD_OI_SHOW_EXCHANGES": bool(merged["CVD_OI_SHOW_EXCHANGES"]),
        "CVD_SHOW_BAR_DELTA": bool(merged["CVD_SHOW_BAR_DELTA"]),
        "CVD_SHOW_PRICE": bool(merged["CVD_SHOW_PRICE"]),
        "CVD_SHOW_OI": bool(merged["CVD_SHOW_OI"]),
        "CVD_SHOW_SPOT_CVD": bool(merged["CVD_SHOW_SPOT_CVD"]),
        "CVD_SHOW_FUT_CVD": bool(merged["CVD_SHOW_FUT_CVD"]),
        "CVD_SHOW_FUNDING": bool(merged["CVD_SHOW_FUNDING"]),
        "CVD_SHOW_BASIS": bool(merged["CVD_SHOW_BASIS"]),
        "CVD_SHOW_REGIME": bool(merged["CVD_SHOW_REGIME"]),
        "CVD_SHOW_ABSORPTION": bool(merged["CVD_SHOW_ABSORPTION"]),
        "CVD_LIVE_ENABLED": bool(merged["CVD_LIVE_ENABLED"]),
        "CVD_PANEL_WEIGHTS": _parse_panel_weights(merged.get("CVD_PANEL_WEIGHTS")),
        "LIQ_HEATMAP_QUERY": _normalize_query(merged["LIQ_HEATMAP_QUERY"]),
        "OB_HEATMAP_QUERY": _normalize_query(merged["OB_HEATMAP_QUERY"]),
        "ALTSEASON_UNIVERSE_SIZE": altseason_universe_size,
        "ALTSEASON_WINDOW_DAYS": altseason_window_days,
        "ALTSEASON_VOLUME_BASIS": altseason_volume_basis,
    }


@dataclass(frozen=True)
class AppSettings:
    """Иммутабельный снимок настроек, используемый расчётными модулями."""

    config_path: Path
    symbol: str
    watchlist_symbols: tuple[str, ...]
    spot_clusters: int
    futures_clusters: int
    days_binance_4h: int
    days_binance_1h: int
    days_binance_15m: int
    days_binance_5m: int
    days_bybit_1h: int
    days_bybit_15m: int
    days_bybit_5m: int
    cluster_mode: str
    atr_lookback_days: dict[int, int]
    atr_winsor_pct: float
    atr_mad_cap_k: float
    weekend_filter_max_tf: int
    scale_rounding_rules: tuple[tuple[float, int], ...]
    half_life_days: dict[int, float]
    outlier_day_max_ratio: float
    outlier_day_min_weight: float
    download_workers: int
    tz_offset_hours: int
    console_top_rows: int
    save_sorted_csv: bool
    oi_use_bybit: bool
    oi_use_okx: bool
    cvd_default_timeframe: str
    cvd_visible_bars: int
    cvd_history_bars: int
    cvd_cache_enabled: bool
    cvd_refresh_sec: int
    cvd_cvd_mode: str
    cvd_price_mode: str
    cvd_oi_mode: str
    cvd_oi_show_exchanges: bool
    cvd_oi_unit: str
    cvd_show_bar_delta: bool
    cvd_show_price: bool
    cvd_show_oi: bool
    cvd_show_spot_cvd: bool
    cvd_show_fut_cvd: bool
    cvd_show_funding: bool
    cvd_show_basis: bool
    cvd_show_regime: bool
    cvd_show_absorption: bool
    cvd_live_enabled: bool
    cvd_panel_weights: dict[str, float]
    altseason_universe_size: int
    altseason_window_days: int
    altseason_volume_basis: str
    raw: dict[str, Any]

    @classmethod
    def from_raw(cls, cfg: dict[str, Any], config_path: Path) -> "AppSettings":
        """Собирает снимок настроек из «сырого» словаря config.json."""
        merged = copy.deepcopy(DEFAULT_CONFIG)
        merged.update(cfg)
        symbol_clean = str(merged["SYMBOL"]).strip().upper()
        return cls(
            config_path=config_path,
            symbol=symbol_clean,
            watchlist_symbols=tuple(
                _parse_watchlist(merged.get("WATCHLIST_SYMBOLS"), symbol_clean)
            ),
            spot_clusters=int(merged["SPOT_CLUSTERS"]),
            futures_clusters=int(merged["FUTURES_CLUSTERS"]),
            days_binance_4h=int(merged["DAYS_BINANCE_4H"]),
            days_binance_1h=int(merged["DAYS_BINANCE_1H"]),
            days_binance_15m=int(merged["DAYS_BINANCE_15M"]),
            days_binance_5m=int(merged["DAYS_BINANCE_5M"]),
            days_bybit_1h=int(merged["DAYS_BYBIT_1H"]),
            days_bybit_15m=int(merged["DAYS_BYBIT_15M"]),
            days_bybit_5m=int(merged["DAYS_BYBIT_5M"]),
            cluster_mode=_sanitize_cluster_mode(merged["CLUSTER_MODE"]),
            atr_lookback_days=_parse_int_map(merged["ATR_LOOKBACK_DAYS"]),
            atr_winsor_pct=float(merged["ATR_WINSOR_PCT"]),
            atr_mad_cap_k=_parse_positive_float(
                merged.get("ATR_MAD_CAP_K", DEFAULT_CONFIG["ATR_MAD_CAP_K"]),
                float(DEFAULT_CONFIG["ATR_MAD_CAP_K"]),
                minimum=1e-9,
            ),
            weekend_filter_max_tf=int(
                _clamp(
                    _parse_positive_float(
                        merged.get("WEEKEND_FILTER_MAX_TF", DEFAULT_CONFIG["WEEKEND_FILTER_MAX_TF"]),
                        float(DEFAULT_CONFIG["WEEKEND_FILTER_MAX_TF"]),
                        minimum=0.0,
                    ),
                    0.0,
                    1440.0,
                )
            ),
            scale_rounding_rules=tuple(_parse_scale_rules(merged["SCALE_ROUNDING_RULES"])),
            half_life_days={
                int(k): v
                for k, v in _parse_positive_float_map(
                    merged["HALF_LIFE_DAYS"],
                    DEFAULT_CONFIG["HALF_LIFE_DAYS"],
                    "HALF_LIFE_DAYS",
                ).items()
            },
            outlier_day_max_ratio=float(merged["OUTLIER_DAY_MAX_RATIO"]),
            outlier_day_min_weight=float(merged["OUTLIER_DAY_MIN_WEIGHT"]),
            download_workers=int(merged["DOWNLOAD_WORKERS"]),
            tz_offset_hours=int(merged["TZ_OFFSET_HOURS"]),
            console_top_rows=int(merged["CONSOLE_TOP_ROWS"]),
            save_sorted_csv=bool(merged["SAVE_SORTED_CSV"]),
            oi_use_bybit=bool(merged["OI_USE_BYBIT"]),
            oi_use_okx=bool(merged["OI_USE_OKX"]),
            cvd_default_timeframe=str(merged["CVD_DEFAULT_TIMEFRAME"]).strip().lower(),
            cvd_visible_bars=int(merged["CVD_VISIBLE_BARS"]),
            cvd_history_bars=int(merged["CVD_HISTORY_BARS"]),
            cvd_cache_enabled=bool(merged["CVD_CACHE_ENABLED"]),
            cvd_refresh_sec=int(merged["CVD_REFRESH_SEC"]),
            cvd_cvd_mode=str(merged["CVD_CVD_MODE"]).strip().lower(),
            cvd_price_mode=str(merged["CVD_PRICE_MODE"]).strip().lower(),
            cvd_oi_mode=str(merged["CVD_OI_MODE"]).strip().lower(),
            cvd_oi_show_exchanges=bool(merged["CVD_OI_SHOW_EXCHANGES"]),
            cvd_oi_unit=str(merged["CVD_OI_UNIT"]).strip().lower(),
            cvd_show_bar_delta=bool(merged["CVD_SHOW_BAR_DELTA"]),
            cvd_show_price=bool(merged["CVD_SHOW_PRICE"]),
            cvd_show_oi=bool(merged["CVD_SHOW_OI"]),
            cvd_show_spot_cvd=bool(merged["CVD_SHOW_SPOT_CVD"]),
            cvd_show_fut_cvd=bool(merged["CVD_SHOW_FUT_CVD"]),
            cvd_show_funding=bool(merged["CVD_SHOW_FUNDING"]),
            cvd_show_basis=bool(merged["CVD_SHOW_BASIS"]),
            cvd_show_regime=bool(merged["CVD_SHOW_REGIME"]),
            cvd_show_absorption=bool(merged["CVD_SHOW_ABSORPTION"]),
            cvd_live_enabled=bool(merged["CVD_LIVE_ENABLED"]),
            cvd_panel_weights=_parse_panel_weights(
                merged.get("CVD_PANEL_WEIGHTS")
            ),
            altseason_universe_size=_parse_choice_int(
                merged.get("ALTSEASON_UNIVERSE_SIZE"),
                default=int(DEFAULT_CONFIG["ALTSEASON_UNIVERSE_SIZE"]),
                allowed=ALTSEASON_UNIVERSE_SIZES,
            ),
            altseason_window_days=_parse_choice_int(
                merged.get("ALTSEASON_WINDOW_DAYS"),
                default=int(DEFAULT_CONFIG["ALTSEASON_WINDOW_DAYS"]),
                allowed=ALTSEASON_WINDOW_DAYS_ALLOWED,
            ),
            altseason_volume_basis=_sanitize_volume_basis(
                merged.get("ALTSEASON_VOLUME_BASIS", DEFAULT_CONFIG["ALTSEASON_VOLUME_BASIS"])
            ),
            raw=merged,
        )


class ConfigService:
    """Единая точка чтения и записи config.json."""

    def __init__(self, config_path: Path | None = None) -> None:
        self._config_path = Path(config_path) if config_path is not None else CONFIG_PATH
        self._current: AppSettings = self.reload()

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def current(self) -> AppSettings:
        return self._current

    def reload(self) -> AppSettings:
        """Перечитывает config.json и обновляет текущий снимок настроек."""
        raw = self.load_raw()
        self._current = AppSettings.from_raw(raw, self._config_path)
        return self._current

    def load_raw(self) -> dict[str, Any]:
        """Возвращает актуальный словарь настроек из config.json (для редактора в UI)."""
        return _load_or_create_config(self._config_path)

    def save_raw(self, data: dict[str, Any]) -> dict[str, Any]:
        """Валидирует, сохраняет config.json и обновляет текущий снимок настроек."""
        clean = normalize_config(data)
        _write_config(self._config_path, clean)
        self._current = AppSettings.from_raw(clean, self._config_path)
        return clean

    def patch_raw(self, updates: dict[str, Any]) -> AppSettings:
        """Частично обновляет config.json: меняет только переданные ключи.

        Остальные секции (SYMBOL, настройки Calibrator и т.д.) сохраняются как есть,
        пересчёт Calibrator не запускается.
        """
        raw = self.load_raw()
        raw.update({str(key): value for key, value in updates.items()})
        clean = normalize_config(raw)
        _write_config(self._config_path, clean)
        self._current = AppSettings.from_raw(clean, self._config_path)
        return self._current

    def reset_defaults(self) -> dict[str, Any]:
        """Сбрасывает config.json к значениям по умолчанию."""
        defaults = copy.deepcopy(DEFAULT_CONFIG)
        _write_config(self._config_path, defaults)
        self._current = AppSettings.from_raw(defaults, self._config_path)
        return defaults


_default_service: ConfigService | None = None


def get_config_service() -> ConfigService:
    """Возвращает процесс-синглтон сервиса настроек."""
    global _default_service
    if _default_service is None:
        _default_service = ConfigService()
    return _default_service
