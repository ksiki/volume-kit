"""Тесты общих настроек: normalize_config, watchlist, очистка устаревших ключей."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from app.core.config import (
    DEFAULT_CONFIG,
    AppSettings,
    _load_or_create_config,
    normalize_config,
)


def test_watchlist_defaults_include_symbol_and_compat() -> None:
    raw = normalize_config(copy.deepcopy(DEFAULT_CONFIG))
    assert raw["SYMBOL"] in raw["WATCHLIST_SYMBOLS"]
    assert raw["WATCHLIST_SYMBOLS"][:3] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

    # Старый конфиг без WATCHLIST_SYMBOLS: список строится вокруг SYMBOL
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.pop("WATCHLIST_SYMBOLS")
    legacy["SYMBOL"] = "ETHUSDT"
    settings = AppSettings.from_raw(legacy, Path("legacy.json"))
    assert "ETHUSDT" in settings.watchlist_symbols

    # Нормализация: регистр/дубликаты/добавление текущего SYMBOL
    custom = copy.deepcopy(DEFAULT_CONFIG)
    custom["SYMBOL"] = "SOLUSDT"
    custom["WATCHLIST_SYMBOLS"] = ["ethusdt", "ETHUSDT", "solusdt"]
    clean = normalize_config(custom)
    assert clean["WATCHLIST_SYMBOLS"] == ["ETHUSDT", "SOLUSDT"]


def test_normalize_config_drops_removed_oi_keys() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw.update(
        {
            "OI_DEFAULT_TIMEFRAME": "15m",
            "OI_Z_WINDOW": 96,
            "OI_VISIBLE_BARS": 1300,
            "OI_TF_PROFILES": {"15m": {"z_window": 96, "preset": "standard"}},
            "OI_OUTCOME_HORIZONS": [3, 6, 12],
            "OI_ANOMALY_BG": "medium",
        }
    )
    clean = normalize_config(raw)
    oi_keys = sorted(k for k in clean if k.startswith("OI_"))
    assert oi_keys == ["OI_USE_BYBIT", "OI_USE_OKX"]
    assert "OI_DEFAULT_TIMEFRAME" not in clean
    assert "OI_Z_WINDOW" not in clean
    assert "OI_OUTCOME_HORIZONS" not in clean


def test_shared_oi_switches_and_tz_are_preserved() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw.update({"OI_USE_BYBIT": False, "OI_USE_OKX": False, "TZ_OFFSET_HOURS": 3})
    clean = normalize_config(raw)
    assert clean["OI_USE_BYBIT"] is False
    assert clean["OI_USE_OKX"] is False
    assert clean["TZ_OFFSET_HOURS"] == 3

    settings = AppSettings.from_raw(clean, Path("memory.json"))
    assert settings.oi_use_bybit is False
    assert settings.oi_use_okx is False
    assert settings.tz_offset_hours == 3


def test_load_or_create_config_cleans_stale_oi_keys(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.update(
        {
            "SYMBOL": "ETHUSDT",
            "OI_DEFAULT_TIMEFRAME": "15m",
            "OI_Z_WINDOW": 96,
            "OI_SHOW_FEED": False,
            "OI_USE_BYBIT": False,
            "OI_USE_OKX": True,
            "TZ_OFFSET_HOURS": -2,
        }
    )
    config_path.write_text(
        json.dumps(legacy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    loaded = _load_or_create_config(config_path)
    oi_keys = sorted(k for k in loaded if k.startswith("OI_"))
    assert oi_keys == ["OI_USE_BYBIT", "OI_USE_OKX"]
    assert loaded["OI_USE_BYBIT"] is False
    assert loaded["OI_USE_OKX"] is True
    assert loaded["TZ_OFFSET_HOURS"] == -2
    assert loaded["SYMBOL"] == "ETHUSDT"

    # Файл на диске тоже очищен от устаревших ключей
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert sorted(k for k in on_disk if k.startswith("OI_")) == [
        "OI_USE_BYBIT",
        "OI_USE_OKX",
    ]
    assert "OI_DEFAULT_TIMEFRAME" not in on_disk
    assert "OI_SHOW_FEED" not in on_disk
