"""Настройки приложения: дефолты, валидация и сервис доступа к config.json."""

import copy
import json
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
    # OI & Delta Regime
    "OI_DEFAULT_TIMEFRAME": "1h",
    "OI_Z_WINDOW": 60,
    "OI_THRESHOLD_OI": 2.0,
    "OI_THRESHOLD_DELTA": 1.5,
    "OI_ABSORPTION_CLOSE_RATIO": 0.35,
    "OI_ABSORPTION_MIN_Z_DELTA": 1.5,
    "OI_SPOT_SYNC_MIN_Z": 1.0,
    "OI_SPOT_DIV_MIN_Z": 0.8,
    "OI_SPOT_DEAD_MAX_Z": 0.3,
    "OI_SPOT_DEAD_EXTREME_OI_Z": 2.5,
    "OI_USE_BYBIT": True,
    "OI_USE_OKX": True,
    "OI_VISIBLE_BARS": 600,
    "OI_REFRESH_SEC": 60,
    # OI & Delta Regime: состояние тулбара (единый источник правды для страницы настроек)
    "OI_ONLY_ABSORPTION": False,
    "OI_HIDE_WEAK_NO_SPOT": True,
    "OI_HIDE_CLOSES": False,
    "OI_SHOW_Z_SUBPLOT": True,
    # Показывать ли правую ленту аномалий (при скрытии график растягивается на всю ширину)
    "OI_SHOW_FEED": True,
    "OI_LIVE_ENABLED": True,
    # Авто-профили ТФ: окно Z-score и пресет порогов подставляются под таймфрейм.
    # Ручные правки Окна/Порогов сохраняются как override только для текущего ТФ.
    "OI_TF_AUTO_PROFILE": True,
    "OI_TF_PROFILES": {
        "5m": {"z_window": 288, "preset": "strict"},
        "15m": {"z_window": 96, "preset": "standard"},
        "1h": {"z_window": 72, "preset": "strict"},
        "4h": {"z_window": 42, "preset": "standard"},
    },
    "OI_TF_PROFILE_OVERRIDES": {},
    # Robust Z: MAD floor как доля от mean(|x|) окна (0 — выключен, поведение v1 с MeanAD-fallback)
    "OI_Z_SCALE_FLOOR_FRAC": 0.15,
    # Ранее зашитые в коде параметры расчёта (редактируются в «Настройках»)
    "OI_MULTI_BAR_WINDOW": 4,
    "OI_MULTI_BAR_THRESHOLD_OI": 2.2,
    "OI_MULTI_BAR_THRESHOLD_DELTA": 1.8,
    "OI_TRAP_LEVEL_MIN_Z": 2.5,
    "OI_ABSORPTION_EFFORT_RANGE_RATIO": 0.75,
    "OI_ABSORPTION_MODE": "v1",
    "OI_ABSORPTION_EFFORT_ATR": 0.90,
    "OI_OUTCOME_HORIZONS": [3, 6, 12],
    # Оверлеи графика
    "OI_SHOW_MULTI_BAR": True,
    "OI_SHOW_TRAP_LEVELS": True,
    "OI_SHOW_SPOT_Z": True,
    "OI_SHOW_STANDALONE_ABSORPTION": True,
    # Интенсивность мягких фоновых полос аномалий: "weak" | "medium" | "off"
    "OI_ANOMALY_BG": "medium",
    # CVD & OI Flow
    "CVD_DEFAULT_TIMEFRAME": "1h",
    "CVD_VISIBLE_BARS": 400,
    "CVD_REFRESH_SEC": 60,
    "CVD_CVD_MODE": "window",
    "CVD_PRICE_MODE": "candles",
    "CVD_OI_MODE": "line",
    "CVD_OI_SHOW_EXCHANGES": False,
    "CVD_SHOW_PRICE": True,
    "CVD_SHOW_OI": True,
    "CVD_SHOW_SPOT_CVD": True,
    "CVD_SHOW_FUT_CVD": True,
    "CVD_SHOW_FUNDING": True,
    "CVD_LIVE_ENABLED": True,
    # Веб-инструменты Coinglass: дополнительные query-параметры ссылки
    "LIQ_HEATMAP_QUERY": "",
    "OB_HEATMAP_QUERY": "",
}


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
        raise RuntimeError(f"Файл {config_path} должен содержать JSON-объект {{...}}")

    # Подмешиваем недостающие ключи из дефолтов (защита при обновлениях или случайном удалении поля)
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(user_data)

    missing_keys = [k for k in DEFAULT_CONFIG if k not in user_data]
    if missing_keys:
        _write_config(config_path, merged)
        print(f"[Config] В {config_path.name} добавлены недостающие параметры: {', '.join(missing_keys)}")

    return merged


def _normalize_query(raw: Any) -> str:
    """Приводит query-строку к виду без ведущих '?' и '&'."""
    return str(raw).strip().lstrip("?&").strip()


def _parse_int_map(raw: dict[str, Any]) -> dict[int, int]:
    return {int(k): int(v) for k, v in raw.items()}


def _parse_float_map(raw: dict[str, Any]) -> dict[int, float]:
    return {int(k): float(v) for k, v in raw.items()}


def _parse_scale_rules(raw: list[list[Any]]) -> list[tuple[float, int]]:
    rules: list[tuple[float, int]] = []
    for limit, step in raw:
        limit_val = float("inf") if limit is None or str(limit).lower() == "inf" else float(limit)
        rules.append((limit_val, int(step)))
    return rules


_PRESET_KEYS: tuple[str, ...] = ("strict", "standard", "sensitive")
_TF_KEYS: tuple[str, ...] = ("5m", "15m", "1h", "4h")


@dataclass(frozen=True)
class TfProfile:
    """Авто-профиль таймфрейма: окно Z-score и ключ пресета порогов."""

    z_window: int
    preset: str


def _parse_tf_profiles(raw: Any) -> dict[str, TfProfile]:
    """Разбирает OI_TF_PROFILES с fallback на дефолты для отсутствующих/битых ТФ."""
    defaults = DEFAULT_CONFIG["OI_TF_PROFILES"]
    source: dict[str, Any] = raw if isinstance(raw, dict) else {}
    merged: dict[str, Any] = dict(defaults)
    for key, value in source.items():
        tf = str(key).strip().lower()
        if tf in _TF_KEYS and isinstance(value, dict):
            merged[tf] = value
    result: dict[str, TfProfile] = {}
    for tf in _TF_KEYS:
        item = merged.get(tf)
        if not isinstance(item, dict):
            item = defaults[tf]
        preset = str(item.get("preset", "standard")).strip().lower()
        if preset not in _PRESET_KEYS:
            preset = "standard"
        try:
            window = int(_clamp(int(item.get("z_window", 60)), 15, 400))
        except (TypeError, ValueError):
            window = int(defaults[tf]["z_window"])
        result[tf] = TfProfile(z_window=window, preset=preset)
    return result


_ANOMALY_BG_MODES: tuple[str, ...] = ("weak", "medium", "off")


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


def _parse_tf_overrides(raw: Any) -> dict[str, dict[str, float]]:
    """Разбирает OI_TF_PROFILE_OVERRIDES: ручные правки по ТФ (частичные)."""
    result: dict[str, dict[str, float]] = {}
    if not isinstance(raw, dict):
        return result
    for key, value in raw.items():
        tf = str(key).strip().lower()
        if tf not in _TF_KEYS or not isinstance(value, dict):
            continue
        clean: dict[str, float] = {}
        if "z_window" in value:
            try:
                clean["z_window"] = float(int(_clamp(int(value["z_window"]), 15, 400)))
            except (TypeError, ValueError):
                pass
        for name in ("threshold_oi", "threshold_delta"):
            if name in value:
                try:
                    clean[name] = float(_clamp(float(value[name]), 0.5, 6.0))
                except (TypeError, ValueError):
                    pass
        if clean:
            result[tf] = clean
    return result


def parse_outcome_horizons(raw: Any) -> tuple[int, ...]:
    """Приводит OI_OUTCOME_HORIZONS (список или строка «3,6,12») к кортежу int."""
    default = tuple(int(v) for v in DEFAULT_CONFIG["OI_OUTCOME_HORIZONS"])
    if isinstance(raw, str):
        parts: list[Any] = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = list(default)
    values: list[int] = []
    for part in parts:
        try:
            number = int(part)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= 100 and number not in values:
            values.append(number)
    if not values:
        return default
    return tuple(sorted(values)[:6])


def normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Валидирует и приводит словарь настроек к каноническому виду для сохранения в JSON."""
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(data)

    symbol = str(merged["SYMBOL"]).strip().upper()
    if not symbol:
        raise ValueError("Поле SYMBOL не может быть пустым")
    watchlist = _parse_watchlist(merged.get("WATCHLIST_SYMBOLS"), symbol)

    anomaly_bg = str(merged.get("OI_ANOMALY_BG", "medium")).strip().lower()
    if anomaly_bg not in _ANOMALY_BG_MODES:
        anomaly_bg = "medium"

    cluster_mode = str(merged["CLUSTER_MODE"]).strip().lower()
    if cluster_mode not in ("round", "floor"):
        raise ValueError("CLUSTER_MODE должен быть 'round' или 'floor'")

    atr_map_raw = merged["ATR_LOOKBACK_DAYS"]
    if not isinstance(atr_map_raw, dict) or not atr_map_raw:
        raise ValueError("ATR_LOOKBACK_DAYS должен быть непустым словарём")
    atr_map = {str(int(k)): int(v) for k, v in atr_map_raw.items()}

    hl_map_raw = merged["HALF_LIFE_DAYS"]
    if not isinstance(hl_map_raw, dict) or not hl_map_raw:
        raise ValueError("HALF_LIFE_DAYS должен быть непустым словарём")
    hl_map = {str(int(k)): float(v) for k, v in hl_map_raw.items()}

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

    oi_timeframe = str(merged["OI_DEFAULT_TIMEFRAME"]).strip().lower()
    if oi_timeframe not in ("5m", "15m", "1h", "4h"):
        raise ValueError("OI_DEFAULT_TIMEFRAME должен быть одним из: 5m, 15m, 1h, 4h")

    cvd_timeframe = str(merged["CVD_DEFAULT_TIMEFRAME"]).strip().lower()
    if cvd_timeframe not in ("5m", "15m", "1h", "4h"):
        raise ValueError("CVD_DEFAULT_TIMEFRAME должен быть одним из: 5m, 15m, 1h, 4h")
    cvd_mode = str(merged["CVD_CVD_MODE"]).strip().lower()
    if cvd_mode not in ("window", "utc"):
        raise ValueError("CVD_CVD_MODE должен быть 'window' или 'utc'")
    cvd_price_mode = str(merged["CVD_PRICE_MODE"]).strip().lower()
    if cvd_price_mode not in ("candles", "line"):
        raise ValueError("CVD_PRICE_MODE должен быть 'candles' или 'line'")
    cvd_oi_mode = str(merged["CVD_OI_MODE"]).strip().lower()
    if cvd_oi_mode not in ("line", "delta"):
        raise ValueError("CVD_OI_MODE должен быть 'line' или 'delta'")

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
        "SCALE_ROUNDING_RULES": clean_rules,
        "HALF_LIFE_DAYS": hl_map,
        "OUTLIER_DAY_MAX_RATIO": float(merged["OUTLIER_DAY_MAX_RATIO"]),
        "OUTLIER_DAY_MIN_WEIGHT": float(merged["OUTLIER_DAY_MIN_WEIGHT"]),
        "DOWNLOAD_WORKERS": max(1, int(merged["DOWNLOAD_WORKERS"])),
        "TZ_OFFSET_HOURS": int(merged["TZ_OFFSET_HOURS"]),
        "CONSOLE_TOP_ROWS": max(0, int(merged["CONSOLE_TOP_ROWS"])),
        "SAVE_SORTED_CSV": bool(merged["SAVE_SORTED_CSV"]),
        "OI_DEFAULT_TIMEFRAME": oi_timeframe,
        "OI_Z_WINDOW": int(_clamp(int(merged["OI_Z_WINDOW"]), 15, 400)),
        "OI_THRESHOLD_OI": float(_clamp(float(merged["OI_THRESHOLD_OI"]), 0.5, 6.0)),
        "OI_THRESHOLD_DELTA": float(_clamp(float(merged["OI_THRESHOLD_DELTA"]), 0.5, 6.0)),
        "OI_ABSORPTION_CLOSE_RATIO": float(
            _clamp(float(merged["OI_ABSORPTION_CLOSE_RATIO"]), 0.10, 0.49)
        ),
        "OI_ABSORPTION_MIN_Z_DELTA": float(
            _clamp(float(merged["OI_ABSORPTION_MIN_Z_DELTA"]), 0.5, 5.0)
        ),
        "OI_SPOT_SYNC_MIN_Z": float(_clamp(float(merged["OI_SPOT_SYNC_MIN_Z"]), 0.3, 4.0)),
        "OI_SPOT_DIV_MIN_Z": float(_clamp(float(merged["OI_SPOT_DIV_MIN_Z"]), 0.2, 4.0)),
        "OI_SPOT_DEAD_MAX_Z": float(_clamp(float(merged["OI_SPOT_DEAD_MAX_Z"]), 0.05, 1.5)),
        "OI_SPOT_DEAD_EXTREME_OI_Z": float(
            _clamp(float(merged["OI_SPOT_DEAD_EXTREME_OI_Z"]), 1.0, 6.0)
        ),
        "OI_USE_BYBIT": bool(merged["OI_USE_BYBIT"]),
        "OI_USE_OKX": bool(merged["OI_USE_OKX"]),
        "OI_VISIBLE_BARS": int(_clamp(int(merged["OI_VISIBLE_BARS"]), 200, 3000)),
        "OI_REFRESH_SEC": int(_clamp(int(merged["OI_REFRESH_SEC"]), 0, 120)),
        "OI_ONLY_ABSORPTION": bool(merged["OI_ONLY_ABSORPTION"]),
        "OI_HIDE_WEAK_NO_SPOT": bool(merged["OI_HIDE_WEAK_NO_SPOT"]),
        "OI_HIDE_CLOSES": bool(merged["OI_HIDE_CLOSES"]),
        "OI_SHOW_Z_SUBPLOT": bool(merged["OI_SHOW_Z_SUBPLOT"]),
        "OI_SHOW_FEED": bool(merged["OI_SHOW_FEED"]),
        "OI_LIVE_ENABLED": bool(merged["OI_LIVE_ENABLED"]),
        "OI_TF_AUTO_PROFILE": bool(merged["OI_TF_AUTO_PROFILE"]),
        "OI_TF_PROFILES": {
            tf: {"z_window": profile.z_window, "preset": profile.preset}
            for tf, profile in _parse_tf_profiles(merged["OI_TF_PROFILES"]).items()
        },
        "OI_TF_PROFILE_OVERRIDES": {
            tf: dict(values)
            for tf, values in _parse_tf_overrides(merged["OI_TF_PROFILE_OVERRIDES"]).items()
        },
        "OI_Z_SCALE_FLOOR_FRAC": float(
            _clamp(float(merged["OI_Z_SCALE_FLOOR_FRAC"]), 0.0, 1.0)
        ),
        "OI_MULTI_BAR_WINDOW": int(_clamp(int(merged["OI_MULTI_BAR_WINDOW"]), 2, 12)),
        "OI_MULTI_BAR_THRESHOLD_OI": float(
            _clamp(float(merged["OI_MULTI_BAR_THRESHOLD_OI"]), 0.5, 6.0)
        ),
        "OI_MULTI_BAR_THRESHOLD_DELTA": float(
            _clamp(float(merged["OI_MULTI_BAR_THRESHOLD_DELTA"]), 0.5, 6.0)
        ),
        "OI_TRAP_LEVEL_MIN_Z": float(_clamp(float(merged["OI_TRAP_LEVEL_MIN_Z"]), 0.5, 6.0)),
        "OI_ABSORPTION_EFFORT_RANGE_RATIO": float(
            _clamp(float(merged["OI_ABSORPTION_EFFORT_RANGE_RATIO"]), 0.2, 1.5)
        ),
        "OI_ABSORPTION_MODE": (
            str(merged["OI_ABSORPTION_MODE"]).strip().lower()
            if str(merged["OI_ABSORPTION_MODE"]).strip().lower() in ("v1", "v2")
            else "v1"
        ),
        "OI_ABSORPTION_EFFORT_ATR": float(
            _clamp(float(merged["OI_ABSORPTION_EFFORT_ATR"]), 0.2, 2.5)
        ),
        "OI_OUTCOME_HORIZONS": list(parse_outcome_horizons(merged["OI_OUTCOME_HORIZONS"])),
        "OI_SHOW_MULTI_BAR": bool(merged["OI_SHOW_MULTI_BAR"]),
        "OI_SHOW_TRAP_LEVELS": bool(merged["OI_SHOW_TRAP_LEVELS"]),
        "OI_SHOW_SPOT_Z": bool(merged["OI_SHOW_SPOT_Z"]),
        "OI_SHOW_STANDALONE_ABSORPTION": bool(
            merged["OI_SHOW_STANDALONE_ABSORPTION"]
        ),
        "OI_ANOMALY_BG": anomaly_bg,
        "CVD_DEFAULT_TIMEFRAME": cvd_timeframe,
        "CVD_VISIBLE_BARS": int(_clamp(int(merged["CVD_VISIBLE_BARS"]), 60, 400)),
        "CVD_REFRESH_SEC": int(_clamp(int(merged["CVD_REFRESH_SEC"]), 0, 120)),
        "CVD_CVD_MODE": cvd_mode,
        "CVD_PRICE_MODE": cvd_price_mode,
        "CVD_OI_MODE": cvd_oi_mode,
        "CVD_OI_SHOW_EXCHANGES": bool(merged["CVD_OI_SHOW_EXCHANGES"]),
        "CVD_SHOW_PRICE": bool(merged["CVD_SHOW_PRICE"]),
        "CVD_SHOW_OI": bool(merged["CVD_SHOW_OI"]),
        "CVD_SHOW_SPOT_CVD": bool(merged["CVD_SHOW_SPOT_CVD"]),
        "CVD_SHOW_FUT_CVD": bool(merged["CVD_SHOW_FUT_CVD"]),
        "CVD_SHOW_FUNDING": bool(merged["CVD_SHOW_FUNDING"]),
        "CVD_LIVE_ENABLED": bool(merged["CVD_LIVE_ENABLED"]),
        "LIQ_HEATMAP_QUERY": _normalize_query(merged["LIQ_HEATMAP_QUERY"]),
        "OB_HEATMAP_QUERY": _normalize_query(merged["OB_HEATMAP_QUERY"]),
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
    scale_rounding_rules: tuple[tuple[float, int], ...]
    half_life_days: dict[int, float]
    outlier_day_max_ratio: float
    outlier_day_min_weight: float
    download_workers: int
    tz_offset_hours: int
    console_top_rows: int
    save_sorted_csv: bool
    oi_default_timeframe: str
    oi_z_window: int
    oi_threshold_oi: float
    oi_threshold_delta: float
    oi_absorption_close_ratio: float
    oi_absorption_min_z_delta: float
    oi_spot_sync_min_z: float
    oi_spot_div_min_z: float
    oi_spot_dead_max_z: float
    oi_spot_dead_extreme_oi_z: float
    oi_use_bybit: bool
    oi_use_okx: bool
    oi_visible_bars: int
    oi_refresh_sec: int
    oi_only_absorption: bool
    oi_hide_weak_no_spot: bool
    oi_hide_closes: bool
    oi_show_z_subplot: bool
    oi_show_feed: bool
    oi_live_enabled: bool
    oi_tf_auto_profile: bool
    oi_tf_profiles: dict[str, TfProfile]
    oi_tf_profile_overrides: dict[str, dict[str, float]]
    oi_z_scale_floor_frac: float
    oi_multi_bar_window: int
    oi_multi_bar_threshold_oi: float
    oi_multi_bar_threshold_delta: float
    oi_trap_level_min_z: float
    oi_absorption_effort_range_ratio: float
    oi_absorption_mode: str
    oi_absorption_effort_atr: float
    oi_outcome_horizons: tuple[int, ...]
    oi_show_multi_bar: bool
    oi_show_trap_levels: bool
    oi_show_spot_z: bool
    oi_show_standalone_absorption: bool
    oi_anomaly_bg: str
    cvd_default_timeframe: str
    cvd_visible_bars: int
    cvd_refresh_sec: int
    cvd_cvd_mode: str
    cvd_price_mode: str
    cvd_oi_mode: str
    cvd_oi_show_exchanges: bool
    cvd_show_price: bool
    cvd_show_oi: bool
    cvd_show_spot_cvd: bool
    cvd_show_fut_cvd: bool
    cvd_show_funding: bool
    cvd_live_enabled: bool
    raw: dict[str, Any]

    @classmethod
    def from_raw(cls, cfg: dict[str, Any], config_path: Path) -> "AppSettings":
        """Собирает снимок настроек из «сырого» словаря config.json."""
        merged = copy.deepcopy(DEFAULT_CONFIG)
        merged.update(cfg)
        symbol_clean = str(merged["SYMBOL"]).strip().upper()
        anomaly_bg = str(merged.get("OI_ANOMALY_BG", "medium")).strip().lower()
        if anomaly_bg not in _ANOMALY_BG_MODES:
            anomaly_bg = "medium"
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
            cluster_mode=str(merged["CLUSTER_MODE"]).strip().lower(),
            atr_lookback_days=_parse_int_map(merged["ATR_LOOKBACK_DAYS"]),
            atr_winsor_pct=float(merged["ATR_WINSOR_PCT"]),
            scale_rounding_rules=tuple(_parse_scale_rules(merged["SCALE_ROUNDING_RULES"])),
            half_life_days=_parse_float_map(merged["HALF_LIFE_DAYS"]),
            outlier_day_max_ratio=float(merged["OUTLIER_DAY_MAX_RATIO"]),
            outlier_day_min_weight=float(merged["OUTLIER_DAY_MIN_WEIGHT"]),
            download_workers=int(merged["DOWNLOAD_WORKERS"]),
            tz_offset_hours=int(merged["TZ_OFFSET_HOURS"]),
            console_top_rows=int(merged["CONSOLE_TOP_ROWS"]),
            save_sorted_csv=bool(merged["SAVE_SORTED_CSV"]),
            oi_default_timeframe=str(merged["OI_DEFAULT_TIMEFRAME"]).strip().lower(),
            oi_z_window=int(merged["OI_Z_WINDOW"]),
            oi_threshold_oi=float(merged["OI_THRESHOLD_OI"]),
            oi_threshold_delta=float(merged["OI_THRESHOLD_DELTA"]),
            oi_absorption_close_ratio=float(merged["OI_ABSORPTION_CLOSE_RATIO"]),
            oi_absorption_min_z_delta=float(merged["OI_ABSORPTION_MIN_Z_DELTA"]),
            oi_spot_sync_min_z=float(merged["OI_SPOT_SYNC_MIN_Z"]),
            oi_spot_div_min_z=float(merged["OI_SPOT_DIV_MIN_Z"]),
            oi_spot_dead_max_z=float(merged["OI_SPOT_DEAD_MAX_Z"]),
            oi_spot_dead_extreme_oi_z=float(merged["OI_SPOT_DEAD_EXTREME_OI_Z"]),
            oi_use_bybit=bool(merged["OI_USE_BYBIT"]),
            oi_use_okx=bool(merged["OI_USE_OKX"]),
            oi_visible_bars=int(_clamp(int(merged["OI_VISIBLE_BARS"]), 200, 3000)),
            oi_refresh_sec=int(merged["OI_REFRESH_SEC"]),
            oi_only_absorption=bool(merged["OI_ONLY_ABSORPTION"]),
            oi_hide_weak_no_spot=bool(merged["OI_HIDE_WEAK_NO_SPOT"]),
            oi_hide_closes=bool(merged["OI_HIDE_CLOSES"]),
            oi_show_z_subplot=bool(merged["OI_SHOW_Z_SUBPLOT"]),
            oi_show_feed=bool(merged["OI_SHOW_FEED"]),
            oi_live_enabled=bool(merged["OI_LIVE_ENABLED"]),
            oi_tf_auto_profile=bool(merged["OI_TF_AUTO_PROFILE"]),
            oi_tf_profiles=_parse_tf_profiles(merged["OI_TF_PROFILES"]),
            oi_tf_profile_overrides=_parse_tf_overrides(merged["OI_TF_PROFILE_OVERRIDES"]),
            oi_z_scale_floor_frac=float(
                _clamp(float(merged["OI_Z_SCALE_FLOOR_FRAC"]), 0.0, 1.0)
            ),
            oi_multi_bar_window=int(_clamp(int(merged["OI_MULTI_BAR_WINDOW"]), 2, 12)),
            oi_multi_bar_threshold_oi=float(
                _clamp(float(merged["OI_MULTI_BAR_THRESHOLD_OI"]), 0.5, 6.0)
            ),
            oi_multi_bar_threshold_delta=float(
                _clamp(float(merged["OI_MULTI_BAR_THRESHOLD_DELTA"]), 0.5, 6.0)
            ),
            oi_trap_level_min_z=float(
                _clamp(float(merged["OI_TRAP_LEVEL_MIN_Z"]), 0.5, 6.0)
            ),
            oi_absorption_effort_range_ratio=float(
                _clamp(float(merged["OI_ABSORPTION_EFFORT_RANGE_RATIO"]), 0.2, 1.5)
            ),
            oi_absorption_mode=(
                str(merged["OI_ABSORPTION_MODE"]).strip().lower()
                if str(merged["OI_ABSORPTION_MODE"]).strip().lower() in ("v1", "v2")
                else "v1"
            ),
            oi_absorption_effort_atr=float(
                _clamp(float(merged["OI_ABSORPTION_EFFORT_ATR"]), 0.2, 2.5)
            ),
            oi_outcome_horizons=parse_outcome_horizons(merged["OI_OUTCOME_HORIZONS"]),
            oi_show_multi_bar=bool(merged["OI_SHOW_MULTI_BAR"]),
            oi_show_trap_levels=bool(merged["OI_SHOW_TRAP_LEVELS"]),
            oi_show_spot_z=bool(merged["OI_SHOW_SPOT_Z"]),
            oi_show_standalone_absorption=bool(
                merged["OI_SHOW_STANDALONE_ABSORPTION"]
            ),
            oi_anomaly_bg=anomaly_bg,
            cvd_default_timeframe=str(merged["CVD_DEFAULT_TIMEFRAME"]).strip().lower(),
            cvd_visible_bars=int(merged["CVD_VISIBLE_BARS"]),
            cvd_refresh_sec=int(merged["CVD_REFRESH_SEC"]),
            cvd_cvd_mode=str(merged["CVD_CVD_MODE"]).strip().lower(),
            cvd_price_mode=str(merged["CVD_PRICE_MODE"]).strip().lower(),
            cvd_oi_mode=str(merged["CVD_OI_MODE"]).strip().lower(),
            cvd_oi_show_exchanges=bool(merged["CVD_OI_SHOW_EXCHANGES"]),
            cvd_show_price=bool(merged["CVD_SHOW_PRICE"]),
            cvd_show_oi=bool(merged["CVD_SHOW_OI"]),
            cvd_show_spot_cvd=bool(merged["CVD_SHOW_SPOT_CVD"]),
            cvd_show_fut_cvd=bool(merged["CVD_SHOW_FUT_CVD"]),
            cvd_show_funding=bool(merged["CVD_SHOW_FUNDING"]),
            cvd_live_enabled=bool(merged["CVD_LIVE_ENABLED"]),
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
