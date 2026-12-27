"""Тесты авто-профилей ТФ, ручных override и watchlist-настроек."""

from __future__ import annotations

import copy
from pathlib import Path

from app.core.config import (
    DEFAULT_CONFIG,
    AppSettings,
    normalize_config,
)
from app.tools.oi_regime import profiles as tf_profiles


def _settings(**overrides) -> AppSettings:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return AppSettings.from_raw(cfg, Path("memory.json"))


# ==================== АВТО-ПРОФИЛИ ====================


def test_auto_profiles_resolve_per_timeframe() -> None:
    settings = _settings()
    assert tf_profiles.auto_enabled(settings) is True

    assert tf_profiles.resolve_for_tf(settings, "5m") == (288, 2.5, 2.0)
    assert tf_profiles.resolve_for_tf(settings, "15m") == (96, 2.0, 1.5)
    assert tf_profiles.resolve_for_tf(settings, "1h") == (72, 2.5, 2.0)
    assert tf_profiles.resolve_for_tf(settings, "4h") == (42, 2.0, 1.5)
    # Без настроек — те же дефолты из DEFAULT_CONFIG
    assert tf_profiles.resolve_for_tf(None, "1h") == (72, 2.5, 2.0)


def test_manual_override_only_affects_its_timeframe() -> None:
    settings = _settings(
        OI_TF_PROFILE_OVERRIDES={
            "1h": {"z_window": 55, "threshold_oi": 1.9, "threshold_delta": 1.4}
        }
    )
    assert tf_profiles.has_override(settings, "1h") is True
    assert tf_profiles.has_override(settings, "4h") is False
    assert tf_profiles.resolve_for_tf(settings, "1h") == (55, 1.9, 1.4)
    # Соседний ТФ не затронут override
    assert tf_profiles.resolve_for_tf(settings, "4h") == (42, 2.0, 1.5)


def test_override_helpers_and_reset_to_profile() -> None:
    settings = _settings()
    assert tf_profiles.matches_profile(settings, "15m", 96, 2.0, 1.5) is True
    assert tf_profiles.matches_profile(settings, "15m", 100, 2.0, 1.5) is False

    overrides = tf_profiles.with_override({}, "1h", 50, 1.8, 1.6)
    assert overrides["1h"] == {
        "z_window": 50.0,
        "threshold_oi": 1.8,
        "threshold_delta": 1.6,
    }
    updated = _settings(OI_TF_PROFILE_OVERRIDES=overrides)
    assert tf_profiles.resolve_for_tf(updated, "1h") == (50, 1.8, 1.6)

    # «Авто» / сброс: очищаем override текущего ТФ -> возвращается профиль
    reset_overrides = tf_profiles.without_override(overrides, "1h")
    assert reset_overrides == {}
    reset = _settings(OI_TF_PROFILE_OVERRIDES=reset_overrides)
    assert tf_profiles.resolve_for_tf(reset, "1h") == (72, 2.5, 2.0)

    # without_override не мутирует исходный словарь и не трогает другие ТФ
    two = tf_profiles.with_override(overrides, "5m", 100, 2.2, 1.9)
    cleaned = tf_profiles.without_override(two, "1h")
    assert "1h" not in cleaned and "5m" in cleaned
    assert "1h" in two


def test_auto_profile_disabled_uses_legacy_keys() -> None:
    settings = _settings(
        OI_TF_AUTO_PROFILE=False,
        OI_Z_WINDOW=60,
        OI_THRESHOLD_OI=2.0,
        OI_THRESHOLD_DELTA=1.4,
        OI_TF_PROFILE_OVERRIDES={},
    )
    assert tf_profiles.auto_enabled(settings) is False
    assert tf_profiles.resolve_for_tf(settings, "1h") == (60, 2.0, 1.4)
    assert tf_profiles.legacy_values(settings) == (60, 2.0, 1.4)


def test_profile_partial_override_keeps_other_profile_values() -> None:
    settings = _settings(OI_TF_PROFILE_OVERRIDES={"4h": {"threshold_delta": 1.1}})
    # Окно и порог OI остаются из профиля 4h, меняется только дельта
    assert tf_profiles.resolve_for_tf(settings, "4h") == (42, 2.0, 1.1)


# ==================== WATCHLIST В КОНФИГЕ ====================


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
