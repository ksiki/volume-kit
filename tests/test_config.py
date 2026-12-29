"""Тесты общих настроек: normalize_config, watchlist, очистка устаревших ключей."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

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


def test_cvd_panel_weights_defaults_and_normalization() -> None:
    from app.tools.cvd_oi_flow.labels import PANEL_WEIGHTS

    # Единые нормализованные дефолты в config.py и labels.py.
    assert DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"] == PANEL_WEIGHTS
    assert sum(PANEL_WEIGHTS.values()) == pytest.approx(1.0)
    assert PANEL_WEIGHTS == {
        "price": 0.288,
        "oi": 0.153,
        "spot_cvd": 0.180,
        "fut_cvd": 0.180,
        "funding": 0.099,
        "basis": 0.100,
    }

    clean = normalize_config(copy.deepcopy(DEFAULT_CONFIG))
    assert sum(clean["CVD_PANEL_WEIGHTS"].values()) == pytest.approx(1.0)
    assert clean["CVD_PANEL_WEIGHTS"]["price"] == pytest.approx(0.288)

    # Произвольные значения: clamp [0.05, 0.60] и нормализация суммы к 1.0.
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["CVD_PANEL_WEIGHTS"] = {
        "price": 10.0,       # -> 0.60
        "oi": 0.0,           # -> 0.05
        "spot_cvd": -3.0,    # -> 0.05
        "fut_cvd": 0.30,
        "funding": "bad",    # -> дефолт 0.099
        # basis отсутствует -> дефолт 0.100
        "unknown": 0.5,      # отбрасывается
    }
    weights = normalize_config(raw)["CVD_PANEL_WEIGHTS"]
    assert set(weights) == {
        "price",
        "oi",
        "spot_cvd",
        "fut_cvd",
        "funding",
        "basis",
    }
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-5)
    expected_total = 0.60 + 0.05 + 0.05 + 0.30 + 0.099 + 0.100
    assert weights["price"] == pytest.approx(0.60 / expected_total, abs=1e-4)
    assert "unknown" not in weights

    # Недостающие ключи берутся из дефолтов.
    partial = copy.deepcopy(DEFAULT_CONFIG)
    partial["CVD_PANEL_WEIGHTS"] = {"price": 0.5}
    merged = normalize_config(partial)["CVD_PANEL_WEIGHTS"]
    assert set(merged) == {
        "price",
        "oi",
        "spot_cvd",
        "fut_cvd",
        "funding",
        "basis",
    }
    assert sum(merged.values()) == pytest.approx(1.0, abs=1e-5)

    raw_default = copy.deepcopy(DEFAULT_CONFIG)
    settings = AppSettings.from_raw(raw_default, Path("memory.json"))
    assert settings.cvd_panel_weights == raw_default["CVD_PANEL_WEIGHTS"]
    assert sum(settings.cvd_panel_weights.values()) == pytest.approx(1.0)


def test_legacy_config_gets_panel_weights(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.pop("CVD_PANEL_WEIGHTS")
    legacy["SYMBOL"] = "ETHUSDT"
    config_path.write_text(
        json.dumps(legacy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    loaded = _load_or_create_config(config_path)
    assert loaded["CVD_PANEL_WEIGHTS"] == DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"]
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["CVD_PANEL_WEIGHTS"] == DEFAULT_CONFIG["CVD_PANEL_WEIGHTS"]


def test_cvd_history_bars_default_clamp_and_cache_flag() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    assert raw["CVD_HISTORY_BARS"] == 5000
    assert raw["CVD_CACHE_ENABLED"] is True

    clean = normalize_config(raw)
    assert clean["CVD_HISTORY_BARS"] == 5000
    assert clean["CVD_CACHE_ENABLED"] is True
    assert clean["CVD_VISIBLE_BARS"] == 400

    low = copy.deepcopy(raw)
    low["CVD_HISTORY_BARS"] = 10
    assert normalize_config(low)["CVD_HISTORY_BARS"] == 100

    high = copy.deepcopy(raw)
    high["CVD_HISTORY_BARS"] = 999999
    assert normalize_config(high)["CVD_HISTORY_BARS"] == 5000

    custom = normalize_config(
        {"CVD_HISTORY_BARS": 2500, "CVD_CACHE_ENABLED": False}
    )
    assert custom["CVD_HISTORY_BARS"] == 2500
    assert custom["CVD_CACHE_ENABLED"] is False
    # CVD_VISIBLE_BARS по-прежнему ограничен 60..400
    assert normalize_config({"CVD_VISIBLE_BARS": 5000})["CVD_VISIBLE_BARS"] == 400
    assert normalize_config({"CVD_VISIBLE_BARS": 1})["CVD_VISIBLE_BARS"] == 60

    settings = AppSettings.from_raw(clean, Path("memory.json"))
    assert settings.cvd_history_bars == 5000
    assert settings.cvd_cache_enabled is True
    assert settings.cvd_visible_bars == 400


def test_legacy_config_gets_history_and_cache_keys(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.pop("CVD_HISTORY_BARS")
    legacy.pop("CVD_CACHE_ENABLED")
    legacy["SYMBOL"] = "ETHUSDT"
    legacy["CVD_VISIBLE_BARS"] = 400
    legacy["CVD_REFRESH_SEC"] = 30
    config_path.write_text(
        json.dumps(legacy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    loaded = _load_or_create_config(config_path)
    assert loaded["CVD_HISTORY_BARS"] == 5000
    assert loaded["CVD_CACHE_ENABLED"] is True
    assert loaded["CVD_VISIBLE_BARS"] == 400
    assert loaded["CVD_REFRESH_SEC"] == 30
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["CVD_HISTORY_BARS"] == 5000
    assert on_disk["CVD_CACHE_ENABLED"] is True


def test_stage5a_oi_unit_bar_delta_and_modes_config() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    assert raw["CVD_OI_UNIT"] == "coin"
    assert raw["CVD_SHOW_BAR_DELTA"] is True
    assert raw["CVD_CVD_MODE"] == "window"
    assert raw["CVD_OI_MODE"] == "line"

    clean = normalize_config(raw)
    assert clean["CVD_OI_UNIT"] == "coin"
    assert clean["CVD_SHOW_BAR_DELTA"] is True

    # Все новые значения режимов/единиц принимаются нормализацией.
    for mode in ("window", "visible", "utc", "week"):
        assert (
            normalize_config({"CVD_CVD_MODE": mode})["CVD_CVD_MODE"] == mode
        )
    for oi_mode in ("line", "delta", "line_delta"):
        assert normalize_config({"CVD_OI_MODE": oi_mode})["CVD_OI_MODE"] == oi_mode
    assert normalize_config({"CVD_OI_UNIT": "usd"})["CVD_OI_UNIT"] == "usd"
    assert (
        normalize_config({"CVD_SHOW_BAR_DELTA": False})["CVD_SHOW_BAR_DELTA"]
        is False
    )
    with pytest.raises(ValueError):
        normalize_config({"CVD_CVD_MODE": "year"})
    with pytest.raises(ValueError):
        normalize_config({"CVD_OI_MODE": "bars"})
    with pytest.raises(ValueError):
        normalize_config({"CVD_OI_UNIT": "eur"})

    settings = AppSettings.from_raw(clean, Path("memory.json"))
    assert settings.cvd_oi_unit == "coin"
    assert settings.cvd_show_bar_delta is True
    custom = AppSettings.from_raw(
        {"CVD_OI_UNIT": "usd", "CVD_SHOW_BAR_DELTA": False}, Path("memory.json")
    )
    assert custom.cvd_oi_unit == "usd"
    assert custom.cvd_show_bar_delta is False

    # Легаси-конфиг без новых ключей получает дефолты при доливке.
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.pop("CVD_OI_UNIT")
    legacy.pop("CVD_SHOW_BAR_DELTA")
    legacy["CVD_CVD_MODE"] = "visible"
    legacy["CVD_OI_MODE"] = "line_delta"
    merged = normalize_config(legacy)
    assert merged["CVD_OI_UNIT"] == "coin"
    assert merged["CVD_SHOW_BAR_DELTA"] is True
    assert merged["CVD_CVD_MODE"] == "visible"
    assert merged["CVD_OI_MODE"] == "line_delta"
