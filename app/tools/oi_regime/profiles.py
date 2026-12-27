"""Авто-профили таймфреймов и ручные override для OI & Delta Regime.

Модуль не зависит от Qt: его используют и страница инструмента, и фоновые
сервисы (через ``_params_from_settings``), поэтому правила разрешения
«override → авто-профиль → legacy-ключи» тестируемы и предсказуемы.

Правила:
* ``OI_TF_PROFILE_OVERRIDES`` хранит ручные правки Окна/Порогов **только для
  конкретного ТФ** и никогда не перезаписывает базовый ``OI_TF_PROFILES``;
* при включённом ``OI_TF_AUTO_PROFILE`` значения для ТФ берутся из профиля
  (с учётом override, если он есть);
* при выключенном авто-профиле используются legacy-ключи
  ``OI_Z_WINDOW`` / ``OI_THRESHOLD_OI`` / ``OI_THRESHOLD_DELTA``;
* «Авто» и «↺ Сброс» очищают override текущего ТФ (или все) и возвращают
  значения профиля.
"""

from __future__ import annotations

from app.core.config import DEFAULT_CONFIG, AppSettings, TfProfile
from app.tools.oi_regime.labels import SENSITIVITY_PRESETS

DEFAULT_PRESET = "standard"

_PRESET_THRESHOLDS: dict[str, tuple[float, float]] = {
    key: (float(toi), float(td)) for key, _text, toi, td in SENSITIVITY_PRESETS
}

_KNOWN_TFS: tuple[str, ...] = ("5m", "15m", "1h", "4h")


def _norm_tf(timeframe: str | None) -> str:
    tf = str(timeframe or "").strip().lower()
    return tf or "1h"


def profile_thresholds(preset: str) -> tuple[float, float]:
    """Пороги (OI, Δ) для ключа пресета; fallback — «Стандарт»."""
    return _PRESET_THRESHOLDS.get(str(preset), _PRESET_THRESHOLDS[DEFAULT_PRESET])


def _default_profile(tf: str) -> TfProfile | None:
    raw = DEFAULT_CONFIG["OI_TF_PROFILES"].get(tf)
    if not isinstance(raw, dict):
        return None
    preset = str(raw.get("preset", DEFAULT_PRESET)).strip().lower()
    if preset not in _PRESET_THRESHOLDS:
        preset = DEFAULT_PRESET
    return TfProfile(z_window=int(raw.get("z_window", 60)), preset=preset)


def profile_for(settings: AppSettings | None, timeframe: str) -> TfProfile | None:
    """Профиль ТФ из настроек (или дефолтный из DEFAULT_CONFIG)."""
    tf = _norm_tf(timeframe)
    if settings is not None:
        profile = settings.oi_tf_profiles.get(tf)
        if profile is not None:
            return profile
        # ТФ вне списка профилей: сначала дефолт из кода, иначе None (legacy-ключи).
        return _default_profile(tf) if tf in _KNOWN_TFS else None
    return _default_profile(tf)


def auto_enabled(settings: AppSettings | None) -> bool:
    if settings is None:
        return bool(DEFAULT_CONFIG["OI_TF_AUTO_PROFILE"])
    return bool(settings.oi_tf_auto_profile)


def has_override(settings: AppSettings | None, timeframe: str) -> bool:
    if settings is None:
        return False
    return bool(settings.oi_tf_profile_overrides.get(_norm_tf(timeframe)))


def profile_values(
    settings: AppSettings | None, timeframe: str
) -> tuple[int, float, float]:
    """Оптимальные значения профиля ТФ: (окно, порог OI, порог Δ)."""
    tf = _norm_tf(timeframe)
    profile = profile_for(settings, tf)
    if profile is None:
        if settings is not None:
            return (
                int(settings.oi_z_window),
                float(settings.oi_threshold_oi),
                float(settings.oi_threshold_delta),
            )
        return (
            int(DEFAULT_CONFIG["OI_Z_WINDOW"]),
            float(DEFAULT_CONFIG["OI_THRESHOLD_OI"]),
            float(DEFAULT_CONFIG["OI_THRESHOLD_DELTA"]),
        )
    toi, td = profile_thresholds(profile.preset)
    return int(profile.z_window), toi, td


def legacy_values(settings: AppSettings | None) -> tuple[int, float, float]:
    """Legacy-значения из конфига (режим без авто-профиля)."""
    if settings is not None:
        return (
            int(settings.oi_z_window),
            float(settings.oi_threshold_oi),
            float(settings.oi_threshold_delta),
        )
    return (
        int(DEFAULT_CONFIG["OI_Z_WINDOW"]),
        float(DEFAULT_CONFIG["OI_THRESHOLD_OI"]),
        float(DEFAULT_CONFIG["OI_THRESHOLD_DELTA"]),
    )


def resolve_for_tf(
    settings: AppSettings | None, timeframe: str
) -> tuple[int, float, float]:
    """Итоговые (окно, порог OI, порог Δ) для ТФ: override → авто-профиль → legacy."""
    tf = _norm_tf(timeframe)
    profile = profile_for(settings, tf)
    if auto_enabled(settings) and profile is not None:
        z_window, toi, td = profile_values(settings, tf)
    else:
        z_window, toi, td = legacy_values(settings)
    override = (
        settings.oi_tf_profile_overrides.get(tf) if settings is not None else None
    )
    if override:
        if "z_window" in override:
            z_window = int(round(float(override["z_window"])))
        if "threshold_oi" in override:
            toi = float(override["threshold_oi"])
        if "threshold_delta" in override:
            td = float(override["threshold_delta"])
    return int(z_window), float(toi), float(td)


def matches_profile(
    settings: AppSettings | None,
    timeframe: str,
    z_window: int,
    threshold_oi: float,
    threshold_delta: float,
) -> bool:
    """True, если текущая тройка совпадает с профилем ТФ (override не нужен)."""
    pz, ptoi, ptd = profile_values(settings, timeframe)
    return (
        int(z_window) == int(pz)
        and abs(float(threshold_oi) - float(ptoi)) < 1e-6
        and abs(float(threshold_delta) - float(ptd)) < 1e-6
    )


def with_override(
    overrides: dict[str, dict[str, float]],
    timeframe: str,
    z_window: int,
    threshold_oi: float,
    threshold_delta: float,
) -> dict[str, dict[str, float]]:
    """Возвращает копию override-словаря с записью для одного ТФ."""
    result = {key: dict(value) for key, value in overrides.items()}
    result[_norm_tf(timeframe)] = {
        "z_window": float(int(z_window)),
        "threshold_oi": round(float(threshold_oi), 2),
        "threshold_delta": round(float(threshold_delta), 2),
    }
    return result


def without_override(
    overrides: dict[str, dict[str, float]], timeframe: str
) -> dict[str, dict[str, float]]:
    """Возвращает копию override-словаря без записи для указанного ТФ."""
    target = _norm_tf(timeframe)
    return {key: dict(value) for key, value in overrides.items() if key != target}
