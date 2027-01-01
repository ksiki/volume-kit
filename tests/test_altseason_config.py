"""Тесты конфигурации Altseason: дефолты, normalize_config, AppSettings, patch_raw."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from app.core.config import (
    DEFAULT_CONFIG,
    AppSettings,
    ConfigService,
    normalize_config,
)


def test_altseason_defaults_and_normalize() -> None:
    raw = copy.deepcopy(DEFAULT_CONFIG)
    assert raw["ALTSEASON_UNIVERSE_SIZE"] == 50
    assert raw["ALTSEASON_WINDOW_DAYS"] == 180
    assert raw["ALTSEASON_VOLUME_BASIS"] == "both"

    clean = normalize_config(raw)
    assert clean["ALTSEASON_UNIVERSE_SIZE"] == 50
    assert clean["ALTSEASON_WINDOW_DAYS"] == 180
    assert clean["ALTSEASON_VOLUME_BASIS"] == "both"


def test_altseason_normalize_sanitizes_invalid_values() -> None:
    for size in (30, 50, 75, 100):
        assert normalize_config({"ALTSEASON_UNIVERSE_SIZE": size})[
            "ALTSEASON_UNIVERSE_SIZE"
        ] == size
    assert normalize_config({"ALTSEASON_UNIVERSE_SIZE": 42})[
        "ALTSEASON_UNIVERSE_SIZE"
    ] == 50
    assert normalize_config({"ALTSEASON_UNIVERSE_SIZE": "bad"})[
        "ALTSEASON_UNIVERSE_SIZE"
    ] == 50

    for days in (90, 180, 365):
        assert normalize_config({"ALTSEASON_WINDOW_DAYS": days})[
            "ALTSEASON_WINDOW_DAYS"
        ] == days
    assert normalize_config({"ALTSEASON_WINDOW_DAYS": 1})[
        "ALTSEASON_WINDOW_DAYS"
    ] == 180

    for basis in ("spot", "fut", "both"):
        assert normalize_config({"ALTSEASON_VOLUME_BASIS": basis})[
            "ALTSEASON_VOLUME_BASIS"
        ] == basis
    assert normalize_config({"ALTSEASON_VOLUME_BASIS": "ALL"})[
        "ALTSEASON_VOLUME_BASIS"
    ] == "both"
    assert normalize_config({"ALTSEASON_VOLUME_BASIS": "FUT"})[
        "ALTSEASON_VOLUME_BASIS"
    ] == "fut"


def test_altseason_appsettings_fields() -> None:
    settings = AppSettings.from_raw(
        {
            "ALTSEASON_UNIVERSE_SIZE": 75,
            "ALTSEASON_WINDOW_DAYS": 365,
            "ALTSEASON_VOLUME_BASIS": "spot",
        },
        Path("memory.json"),
    )
    assert settings.altseason_universe_size == 75
    assert settings.altseason_window_days == 365
    assert settings.altseason_volume_basis == "spot"

    defaults = AppSettings.from_raw({}, Path("memory.json"))
    assert defaults.altseason_universe_size == 50
    assert defaults.altseason_window_days == 180
    assert defaults.altseason_volume_basis == "both"


def test_altseason_legacy_config_gets_defaults(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    legacy = copy.deepcopy(DEFAULT_CONFIG)
    legacy.pop("ALTSEASON_UNIVERSE_SIZE")
    legacy.pop("ALTSEASON_WINDOW_DAYS")
    legacy.pop("ALTSEASON_VOLUME_BASIS")
    legacy["SYMBOL"] = "ETHUSDT"
    config_path.write_text(
        json.dumps(legacy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    service = ConfigService(config_path)
    assert service.current.altseason_universe_size == 50
    assert service.current.altseason_window_days == 180
    assert service.current.altseason_volume_basis == "both"
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["ALTSEASON_UNIVERSE_SIZE"] == 50


def test_altseason_patch_raw_keeps_other_keys(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(copy.deepcopy(DEFAULT_CONFIG), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    service = ConfigService(config_path)
    service.patch_raw(
        {
            "ALTSEASON_UNIVERSE_SIZE": 100,
            "ALTSEASON_WINDOW_DAYS": 90,
            "ALTSEASON_VOLUME_BASIS": "fut",
            "SYMBOL": "SOLUSDT",
        }
    )
    current = service.current
    assert current.altseason_universe_size == 100
    assert current.altseason_window_days == 90
    assert current.altseason_volume_basis == "fut"
    assert current.symbol == "SOLUSDT"
    # остальные ключи не потеряны
    assert current.cvd_history_bars == DEFAULT_CONFIG["CVD_HISTORY_BARS"]
