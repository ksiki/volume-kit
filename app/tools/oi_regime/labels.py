"""Короткие читаемые подписи режимов для графика и правой ленты."""

from __future__ import annotations

REGIME_SHORT: dict[str, str] = {
    "LONG_BUILD": "+Лонг",
    "LONG_CLOSE": "-Лонг",
    "SHORT_BUILD": "+Шорт",
    "SHORT_CLOSE": "-Шорт",
}

# Компактные коды для плотных кластеров на графике.
REGIME_COMPACT: dict[str, str] = {
    "LONG_BUILD": "L+",
    "LONG_CLOSE": "L−",
    "SHORT_BUILD": "S+",
    "SHORT_CLOSE": "S−",
}

REGIME_ICON: dict[str, str] = {
    "LONG_BUILD": "▲",
    "LONG_CLOSE": "✕",
    "SHORT_BUILD": "▼",
    "SHORT_CLOSE": "✕",
}

ABSORPTION_MARK = "⚠"

SPOT_SHORT: dict[str, str] = {
    "SYNC": "✓ Спот",
    "DIV": "⚡ Диверг.",
    "PASSIVE": "○ Слабый спот",
    "NEUTRAL": "· Нейтр.",
    "UNAVAILABLE": "— Спот",
}

# Понятные названия цельных многобарных зон.
MULTI_ZONE_TITLE: dict[str, str] = {
    "LONG_BUILD": "Набор лонгов",
    "LONG_CLOSE": "Сброс лонгов",
    "SHORT_BUILD": "Набор шортов",
    "SHORT_CLOSE": "Сброс шортов",
}

MULTI_ZONE_SHORT: dict[str, str] = {
    "LONG_BUILD": "Набор Л",
    "LONG_CLOSE": "Сброс Л",
    "SHORT_BUILD": "Набор Ш",
    "SHORT_CLOSE": "Сброс Ш",
}

# Подтипы зон набора (LONG_BUILD / SHORT_BUILD): краткая метка, заголовок и описание.
MULTI_SUBTYPE_SHORT: dict[str, str] = {
    "initiative": "иниц",
    "climax": "клим",
    "flat": "флэт",
}

MULTI_SUBTYPE_TITLE: dict[str, str] = {
    "initiative": "Инициатива",
    "climax": "Кульминация",
    "flat": "Ровный набор",
}

MULTI_SUBTYPE_DESCRIPTION: dict[str, str] = {
    "initiative": "экстремальный бар набора (S+/L+) в начале зоны — импульс инициативы",
    "climax": "экстремальный бар набора или поглощение в конце зоны — захлопывание ловушки",
    "flat": "ровная серия набора без доминирующего экстремального бара в начале или конце",
}

# Пресеты чувствительности: (ключ, подпись, порог OI, порог дельты).
SENSITIVITY_PRESETS: tuple[tuple[str, str, float, float], ...] = (
    ("strict", "Строгий", 2.5, 2.0),
    ("standard", "Стандарт", 2.0, 1.5),
    ("sensitive", "Чуткий", 1.5, 1.2),
)

# Дополнительные слои графика: ключ -> (ключ config.json, подпись в меню).
LAYER_OPTIONS: dict[str, tuple[str, str]] = {
    "multi_bar": ("OI_SHOW_MULTI_BAR", "Мульти-бар режимы"),
    "trap_levels": ("OI_SHOW_TRAP_LEVELS", "Уровни ловушек"),
    "standalone": ("OI_SHOW_STANDALONE_ABSORPTION", "Поглощения без OI"),
    "spot_z": ("OI_SHOW_SPOT_Z", "Спот на Z-графике"),
}

# Интенсивность мягких фоновых полос аномалий: ключ -> подпись в подменю «Слои».
ANOMALY_BG_OPTIONS: tuple[tuple[str, str], ...] = (
    ("weak", "слабый"),
    ("medium", "средний"),
    ("off", "выкл"),
)

# Короткие теги типов уровней ловушек на графике.
TRAP_LEVEL_TAG_ABSORPTION = "Погл."
TRAP_LEVEL_TAG_BUILD = "Набор"

# Подписи элементов управления тулбара OI & Delta Regime.
AUTO_PROFILE_LABEL = "Авто"
WEAK_SPOT_LABEL = "Без Спота"
HIDE_CLOSES_LABEL = "Без закрытий (−)"
DEPTH_LABEL = "Глубина"

# Режимы, которые относятся к «закрытиям» (скрываются фильтром OI_HIDE_CLOSES).
CLOSE_REGIME_KEYS: tuple[str, ...] = ("LONG_CLOSE", "SHORT_CLOSE")


def short_regime_label(regime_key: str | None, fallback: str | None = "") -> str:
    """Короткая подпись режима по ключу (fallback — исходный текст)."""
    if regime_key:
        label = REGIME_SHORT.get(regime_key)
        if label:
            return label
    return (fallback or "").strip()


def regime_badge_text(
    regime_key: str | None,
    regime_label: str | None,
    is_absorption: bool = False,
) -> str:
    """Текст бейджа: короткая подпись режима + значок поглощения."""
    text = short_regime_label(regime_key, regime_label)
    if is_absorption and text:
        return f"{ABSORPTION_MARK} {text}"
    return text


def regime_compact_text(
    regime_key: str | None,
    is_absorption: bool = False,
) -> str:
    """Компактный код режима для плотных кластеров (L+/S−)."""
    code = REGIME_COMPACT.get(regime_key or "", "")
    if not code:
        return ""
    if is_absorption:
        return f"⚠{code}"
    return code


def multi_zone_title(regime_key: str | None) -> str:
    """Понятное название многобарной зоны: «Набор лонгов» и т.п."""
    if not regime_key:
        return "Мульти-бар"
    return MULTI_ZONE_TITLE.get(regime_key, "Мульти-бар")


def multi_zone_short(regime_key: str | None) -> str:
    """Компактное название зоны для верхней дорожки: «Набор Л» и т.п."""
    if not regime_key:
        return "Мульти-бар"
    return MULTI_ZONE_SHORT.get(regime_key, "Мульти-бар")


def multi_zone_subtype_short(subtype: str | None) -> str:
    """Краткая метка подтипа зоны для ленты «М-бар»."""
    if not subtype:
        return ""
    return MULTI_SUBTYPE_SHORT.get(subtype, "")


def multi_zone_subtype_title(subtype: str | None) -> str:
    """Понятный заголовок подтипа зоны для тултипа/легенды."""
    if not subtype:
        return ""
    return MULTI_SUBTYPE_TITLE.get(subtype, "")


def multi_zone_subtype_description(subtype: str | None) -> str:
    """Пояснение подтипа зоны для тултипа/легенды."""
    if not subtype:
        return ""
    return MULTI_SUBTYPE_DESCRIPTION.get(subtype, "")


def spot_short_label(status: str) -> str:
    """Короткая подпись статуса спота."""
    return SPOT_SHORT.get(status, "· Нейтр.")
