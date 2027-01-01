"""Легенда и шпаргалка инструмента Альтсезон: подсказки и диалог «Легенда».

Модуль не импортирует ``page`` (чтобы не создавать циклический импорт):
подсказки таблицы привязаны к текстам заголовков колонок.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.services.altseason.models import (
    HEAT_LABELS,
    QUADRANT_LABELS,
    REGIME_LABELS,
    DerivativesHeat,
    Quadrant,
    Regime,
)
from app.tools.altseason.format import (
    HEAT_COLORS,
    QUADRANT_COLORS,
    REGIME_COLORS,
)
from app.ui.theme import FONT_FAMILY_MONO, FONT_FAMILY_UI, PALETTE

# ==================== ПОДСКАЗКИ (TOOLTIPS) ====================
#
# Все подсказки — чистый текст (без HTML/rich-text тегов) с ручными переносами
# строк: Qt6 QTipLabel в rich-text пути берёт цвет текста из QPalette
# (ToolTipText), и любое расхождение с QSS-стилем делает текст невидимым.
# Ручные переносы (≤ TOOLTIP_LINE_WIDTH символов) ограничивают ширину плашки.

TOOLTIP_LINE_WIDTH = 60

TOOLBAR_TOOLTIPS: dict[str, str] = {
    "universe": (
        "Универсум — размер альт-корзины (30/50/75/100\n"
        "монет по капитализации, без BTC).\n"
        "ETH входит в корзину как Major; BTC — отдельный\n"
        "бенчмарк."
    ),
    "window": (
        "Окно — глубина истории (90/180/365 дней)\n"
        "для графика и метрик.\n"
        "Короче — чувствительнее к текущей ротации,\n"
        "длиннее — контекст цикла."
    ),
    "basis": (
        "Объём — база для BTC Volume Share:\n"
        "Спот, Фьючерсы или Оба (среднее 50/50).\n"
        "Высокая доля BTC = деньги в BTC;\n"
        "падение доли = ротация в альты."
    ),
}

KPI_TOOLTIPS: dict[str, str] = {
    "score": (
        "Altseason Score (0–100):\n"
        "Широта 35% + Относительная сила 25%\n"
        "+ Объём 25% + Макро/Деривативы 15%.\n"
        "Чем выше — тем лучше среда для альтов;\n"
        "ниже цветом показан режим рынка."
    ),
    "breadth": (
        "Широта рынка.\n"
        "ASI 90D / 30D — доля альтов, обгоняющих BTC\n"
        "за 90/30 дней: ≥75 альтсезон, ≤25 BTC-сезон.\n"
        "SMA20 / SMA50 — доля альтов выше своей\n"
        "20/50-дневной средней."
    ),
    "volume": (
        "Ротация объёма.\n"
        "Spot/Fut BTC Share — чистая доля BTC в обороте\n"
        "(чем ниже, тем больше денег в альтах).\n"
        "Alt Z — z-score доли объёма альтов к 60D:\n"
        "0 норма, ≥+1.0 всплеск в альты, ≤−1.0 уход в BTC.\n"
        "S/F — спот/фьючерсы: >1.0x спрос на споте,\n"
        "<0.9x перевес фьючерсов."
    ),
    "macro": (
        "Макро и ликвидность.\n"
        "BTC.D — доминация BTC;\n"
        "ex-st = BTC / (Весь рынок − Стейблы).\n"
        "Stablecoins 30D: +2% и выше — приток денег,\n"
        "≤0% — перекладка без притока."
    ),
    "deriv": (
        "Деривативы.\n"
        "Spread APR — фандинг альтов минус BTC в годовых:\n"
        "0..+10% спокойно, +10..+25% много плеч,\n"
        ">+25% перегрев.\n"
        "OI Share — доля открытого интереса в альтах.\n"
        "Статус: Здоровый спот-спрос / Повышенный\n"
        "леверидж / Перегрев, риск сквиза."
    ),
}

TABLE_HEADER_TOOLTIPS: dict[str, str] = {
    "Тикер": (
        "Тикер монеты (без USDT).\n"
        "Двойной клик — сделать тикер текущим;\n"
        "правый клик — открыть в CVD & OI Flow."
    ),
    "Tier": (
        "Категория монеты:\n"
        "Major — крупные капитализации (включая ETH),\n"
        "Mid — средние."
    ),
    "7D USD": "Доходность монеты в USD за 7 дней (%).",
    "30D USD": "Доходность монеты в USD за 30 дней (%).",
    "90D USD": "Доходность монеты в USD за 90 дней (%).",
    "7D/BTC": (
        "Точная доходность к BTC за 7 дней:\n"
        "(1+ret_alt)/(1+ret_btc)−1.\n"
        ">0 — монета обгоняет BTC."
    ),
    "30D/BTC": (
        "Точная доходность к BTC за 30 дней:\n"
        "(1+ret_alt)/(1+ret_btc)−1.\n"
        ">0 — монета обгоняет BTC."
    ),
    "90D/BTC": (
        "Точная доходность к BTC за 90 дней:\n"
        "(1+ret_alt)/(1+ret_btc)−1.\n"
        ">0 — монета обгоняет BTC."
    ),
    ">SMA20": "Да — цена выше 20-дневной скользящей средней.",
    ">SMA50": "Да — цена выше 50-дневной скользящей средней.",
    "Объём 7D": "Суммарный объём торгов за 7 дней (USD).",
    "VolAccel": (
        "Ускорение объёма: 7D к среднему за 30 дней.\n"
        ">1.3x — всплеск интереса, <0.8x — затухание."
    ),
    "Funding APR": (
        "Годовой фандинг фьючерсов.\n"
        ">0 — лонги платят шортам (перегрев лонгов),\n"
        "<0 — шорты платят лонгам."
    ),
    "Квадрант": (
        "Фаза ротации по 7D/BTC и 30D/BTC:\n"
        "Лидер (>0 и >0), Набирает силу (>0, ≤0),\n"
        "Слабеет (≤0, >0), Аутсайдер (≤0 и ≤0)."
    ),
}

# ==================== ТЕКСТЫ ДИАЛОГА ====================

_REGIME_ORDER: tuple[Regime, ...] = (
    Regime.ALTSEASON,
    Regime.EARLY_ROTATION,
    Regime.DEFENSIVE_ROTATION,
    Regime.BTC_SEASON,
    Regime.RISK_OFF_DUMP,
    Regime.NEUTRAL_CHOP,
)

_REGIME_MEANINGS: dict[Regime, str] = {
    Regime.ALTSEASON: (
        "Широкий альтсезон: большинство альтов обгоняет BTC (ASI 90D ≥75 и "
        "ASI 30D ≥65), оборот уходит в альты. Лучшая среда для альт-лонгов, "
        "но следи за перегревом деривативов."
    ),
    Regime.EARLY_ROTATION: (
        "Ранняя ротация: широта растёт (ASI 30D ≥55), корзины обгоняют BTC, "
        "а BTC ещё не падает более чем на 5% за 30 дней. Монеты «Набирает "
        "силу» — первые кандидаты."
    ),
    Regime.DEFENSIVE_ROTATION: (
        "Защитная ротация: BTC в значимой просадке (ниже −5% за 30 дней), "
        "но альты падают медленнее и обгоняют BTC (ASI 30D ≥55, корзины "
        "растут). Тренд вниз — только сильнейшие идеи и меньший риск."
    ),
    Regime.BTC_SEASON: (
        "Биткоин-сезон: широта низкая (ASI 30D ≤45), деньги в BTC. Альты "
        "отстают — ждём разворота ASI 30D вверх и всплеска Alt Z."
    ),
    Regime.RISK_OFF_DUMP: (
        "Risk-off / дамп альтов: широта ≤30 и BTC падает — продают всё. "
        "Лучшая тактика — кэш/стейблы, не ловить падающее."
    ),
    Regime.NEUTRAL_CHOP: (
        "Нейтральный рынок / флэт: без выраженного перевеса. Работают только "
        "точечные истории и короткие сделки."
    ),
}

_QUADRANT_ORDER: tuple[Quadrant, ...] = (
    Quadrant.LEADER,
    Quadrant.STRENGTHENING,
    Quadrant.WEAKENING,
    Quadrant.LAGGARD,
)

_QUADRANT_MEANINGS: dict[Quadrant, str] = {
    Quadrant.LEADER: (
        "7D/BTC &gt; 0 и 30D/BTC &gt; 0 — монета обгоняет BTC и на неделе, "
        "и за месяц. Лидеры тренда."
    ),
    Quadrant.STRENGTHENING: (
        "7D/BTC &gt; 0, 30D/BTC ≤ 0 — неделя уже лучше BTC, месяц пока хуже. "
        "Разворот и ускорение — ранний вход."
    ),
    Quadrant.WEAKENING: (
        "7D/BTC ≤ 0, 30D/BTC &gt; 0 — месяц сильный, но неделя уже слабее "
        "BTC. Импульс гаснет — фиксировать/осторожно."
    ),
    Quadrant.LAGGARD: (
        "7D/BTC ≤ 0 и 30D/BTC ≤ 0 — хуже BTC на обоих горизонтах. "
        "Аутсайдеры, пока не появится разворот."
    ),
}

_HEAT_ORDER: tuple[DerivativesHeat, ...] = (
    DerivativesHeat.HEALTHY_SPOT,
    DerivativesHeat.ELEVATED_LEVERAGE,
    DerivativesHeat.OVERHEATED_SQUEEZE_RISK,
)

_HEAT_MEANINGS: dict[DerivativesHeat, str] = {
    DerivativesHeat.HEALTHY_SPOT: (
        "Спотовый тренд: фандинг спокойный (Spread 0..+10% APR), OI Share "
        "умеренная. Рост идёт на споте — здоровый импульс."
    ),
    DerivativesHeat.ELEVATED_LEVERAGE: (
        "Повышенный леверидж: Spread +10..+25% APR или высокая доля OI. "
        "Много плеч — рост хрупкий, риск резких свечей вниз."
    ),
    DerivativesHeat.OVERHEATED_SQUEEZE_RISK: (
        "Перегрев: Spread &gt; +25% APR или массово высокий фандинг. "
        "Риск лонг-сквиза и быстрой коррекции."
    ),
}

_DIALOG_QSS = f"""
QDialog#AltseasonLegendDialog {{
    background: {PALETTE["bg"]};
}}
QTabWidget::pane {{
    border: 1px solid {PALETTE["border"]};
    border-radius: 8px;
    background: {PALETTE["surface"]};
    top: -1px;
}}
QTabBar::tab {{
    background: transparent;
    color: {PALETTE["text_secondary"]};
    padding: 7px 14px;
    border: none;
    border-bottom: 2px solid transparent;
    font-family: "{FONT_FAMILY_UI}", "Inter", "Arial", sans-serif;
    font-size: 12.5px;
    font-weight: 600;
}}
QTabBar::tab:selected {{
    color: {PALETTE["accent"]};
    border-bottom: 2px solid {PALETTE["accent"]};
}}
QTabBar::tab:hover {{
    color: {PALETTE["text"]};
}}
QScrollArea {{
    border: none;
    background: {PALETTE["surface"]};
}}
QFrame#Card {{
    background: {PALETTE["surface"]};
    border: 1px solid {PALETTE["border"]};
    border-radius: 10px;
}}
QPushButton#SecondaryBtn {{
    font-family: "{FONT_FAMILY_MONO}", "Consolas", monospace;
}}
QWidget#AltLegendTab {{
    background: {PALETTE["surface"]};
}}
QLabel#AltLegendTitle {{
    font-size: 13px;
    font-weight: 700;
    color: {PALETTE["text"]};
    background: transparent;
}}
QLabel#AltLegendBody {{
    font-size: 12px;
    color: {PALETTE["text"]};
    background: transparent;
}}
"""


def _b(text: str, color: str | None = None) -> str:
    """Жирный фрагмент (опционально — цветом)."""
    if color is None:
        return f"<b>{text}</b>"
    return f"<b style='color:{color}'>{text}</b>"


class AltseasonLegendDialog(QDialog):
    """Немодальная легенда-шпаргалка по метрикам, графикам и таблице.

    Окно можно держать открытым рядом с основной страницей: настройки,
    пороги и значения объясняются на 4 вкладках без захламления главного экрана.
    """

    WIDTH = 760
    HEIGHT = 620

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AltseasonLegendDialog")
        self.setWindowTitle("Альтсезон — легенда и шпаргалка")
        self.setModal(False)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(self.WIDTH, self.HEIGHT)
        self.setMinimumSize(560, 420)
        self.setStyleSheet(_DIALOG_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.addTab(
            self._scroll_tab(self._build_quick_tab()), "Как читать (30 сек)"
        )
        self._tabs.addTab(
            self._scroll_tab(self._build_cards_tab()), "Карточки и настройки"
        )
        self._tabs.addTab(self._scroll_tab(self._build_charts_tab()), "Графики")
        self._tabs.addTab(
            self._scroll_tab(self._build_table_tab()), "Таблица монет"
        )
        root.addWidget(self._tabs, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self._close_btn = QPushButton("Закрыть")
        self._close_btn.setObjectName("SecondaryBtn")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.close)
        bottom.addWidget(self._close_btn)
        root.addLayout(bottom)

    # -------------------- СТРУКТУРА --------------------

    @staticmethod
    def _tab_page() -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        # Стиль задаётся в _DIALOG_QSS по objectName (QWidget#AltLegendTab):
        # нескоупленный локальный stylesheet унаследовался бы QTipLabel.
        page.setObjectName("AltLegendTab")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)
        return page, lay

    @staticmethod
    def _scroll_tab(content: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scroll.setWidget(content)
        return scroll

    def _card(self, title: str, body_html: str) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(6)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("AltLegendTitle")
        lay.addWidget(title_lbl)
        body = QLabel(body_html)
        body.setObjectName("AltLegendBody")
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setWordWrap(True)
        lay.addWidget(body)
        return card

    # -------------------- ВКЛАДКА 1: КАК ЧИТАТЬ --------------------

    def _build_quick_tab(self) -> QWidget:
        page, lay = self._tab_page()
        ok = PALETTE["ok"]
        warn = PALETTE["warn"]
        accent = PALETTE["accent"]

        checklist = (
            f"<p style='margin:0 0 6px 0'>"
            f"<b>1. Фон и режим.</b> Посмотри {_b('Altseason Score')} и цвет "
            f"режима под ним. Проверь {_b('Stablecoins 30D')}: "
            f"{_b('+2% и выше', ok)} — приток новых денег, "
            f"{_b('≤0%', warn)} — перекладка без притока.<br>"
            f"<b>2. Широта и деривативы.</b> {_b('ASI 30D/90D', accent)} — "
            f"сколько альтов обгоняет BTC; {_b('Alt Z')} — всплеск оборота в "
            f"альтах; {_b('Spread APR')} и {_b('OI Share')} — не перегрето ли "
            f"плечо.<br>"
            f"<b>3. Отбор монет.</b> В таблице сортируй по {_b('30D/BTC')}, "
            f"возьми квадранты {_b('Лидер')} / {_b('Набирает силу')}; двойной "
            f"клик — сделать тикер текущим, правый клик — "
            f"«Открыть в CVD &amp; OI Flow» и проверить поток.</p>"
        )
        lay.addWidget(self._card("Ежедневный чек-лист (3 шага)", checklist))

        regime_rows: list[str] = []
        for regime in _REGIME_ORDER:
            label = REGIME_LABELS.get(regime, regime.value)
            color = REGIME_COLORS.get(regime, PALETTE["text_secondary"])
            meaning = _REGIME_MEANINGS[regime]
            regime_rows.append(
                f"<p style='margin:0 0 8px 0'>{_b(label, color)}<br>"
                f"{meaning}</p>"
            )
        lay.addWidget(
            self._card(
                "6 режимов рынка (цвет совпадает с KPI-карточкой)",
                "".join(regime_rows),
            )
        )
        lay.addStretch(1)
        return page

    # -------------------- ВКЛАДКА 2: КАРТОЧКИ И НАСТРОЙКИ --------------------

    def _build_cards_tab(self) -> QWidget:
        page, lay = self._tab_page()
        ok = PALETTE["ok"]
        warn = PALETTE["warn"]
        err = PALETTE["err"]
        accent = PALETTE["accent"]
        muted = PALETTE["text_secondary"]

        settings = (
            f"<p style='margin:0'>"
            f"{_b('Универсум')} — число альт-монет в корзине "
            f"(30 / 50 / 75 / 100) по капитализации. BTC всегда отдельный "
            f"бенчмарк, ETH входит в корзину как Major.<br>"
            f"{_b('Окно')} — глубина истории (90Д / 180Д / 365Д) для графика "
            f"и метрик: короче — чувствительнее к текущей ротации, длиннее — "
            f"контекст цикла.<br>"
            f"{_b('Объём')} — база для BTC Volume Share: "
            f"{_b('Спот')}, {_b('Фьючерсы')} или {_b('Оба')} (среднее 50/50)."
            f"</p>"
        )
        lay.addWidget(self._card("Верхняя панель", settings))

        score = (
            f"<p style='margin:0'>"
            f"{_b('Altseason Score')} — итоговая оценка среды для альтов "
            f"от 0 до 100:<br>"
            f"{_b('Широта 35%', accent)} · "
            f"{_b('Относительная сила 25%', accent)} · "
            f"{_b('Объём 25%', accent)} · "
            f"{_b('Макро/Деривативы 15%', accent)}.<br>"
            f"Вес и вклад каждого блока показаны строкой под карточками "
            f"(«Широта: … · Отн. сила: … · Объём: … · Макро/Дерив.: …»). "
            f"Рядом с числом цветом выводится режим рынка.<br>"
            f"Ориентир: {_b('≥70', ok)} — благоприятная среда, "
            f"{_b('40–70', muted)} — смешанная, "
            f"{_b('≤30', err)} — пресс на альты.</p>"
        )
        lay.addWidget(self._card("Altseason Score (0–100)", score))

        breadth = (
            f"<p style='margin:0'>"
            f"{_b('ASI 90D / 30D')} — доля альтов, обгоняющих BTC за 90 и 30 "
            f"дней:<br>"
            f"{_b('≥75', ok)} — широкий альтсезон · "
            f"{_b('45–55', muted)} — нейтрально · "
            f"{_b('≤25', err)} — биткоин-сезон.<br>"
            f"Если ASI 30D растёт и обгоняет ASI 90D — ротация ускоряется. "
            f"Пороги режимов: ALTSEASON при ASI 90D ≥75 и ASI 30D ≥65; "
            f"EARLY_ROTATION при ASI 30D ≥55.<br>"
            f"{_b('SMA20 / SMA50')} — доля альтов выше своей 20/50-дневной "
            f"скользящей средней: {_b('&gt; 50%', ok)} — тренд восходящий, "
            f"{_b('&lt; 50%', warn)} — слабость.</p>"
        )
        lay.addWidget(self._card("Широта рынка", breadth))

        volume = (
            f"<p style='margin:0'>"
            f"{_b('Spot / Fut BTC Share 7D')} — чистая доля BTC в 7-дневном "
            f"обороте (стейблы исключены): {_b('чем ниже', ok)} — тем больше "
            f"денег уходит в альты.<br>"
            f"{_b('Alt Z')} — z-score доли объёма альтов к 60-дневной базе: "
            f"{_b('0', muted)} норма, {_b('≥ +1.0', ok)} всплеск в альты, "
            f"{_b('≤ −1.0', warn)} уход в BTC.<br>"
            f"{_b('S/F')} — отношение спотового объёма к фьючерсному: "
            f"{_b('&gt; 1.0x', ok)} спрос на споте (здоровее), "
            f"{_b('&lt; 0.9x', warn)} перевес фьючерсов (леверидж).</p>"
        )
        lay.addWidget(self._card("Ротация объёма", volume))

        macro = (
            f"<p style='margin:0'>"
            f"{_b('BTC.D')} — доминация BTC на всём крипторынке (%).<br>"
            f"{_b('ex-st')} — «чистая» доминация без стейблов: "
            f"BTC / (Весь рынок − Стейблы).<br>"
            f"{_b('Stablecoins 30D')} — прирост капитализации стейблов за 30 "
            f"дней: {_b('+2% и выше', ok)} — приток новых денег, "
            f"{_b('≤ 0%', warn)} — перекладка без притока.<br>"
            f"«н/д» в карточке означает, что источник (CoinGecko / DefiLlama) "
            f"не ответил — метрика не участвует в скоре.</p>"
        )
        lay.addWidget(self._card("Макро и ликвидность", macro))

        heat_rows: list[str] = []
        for heat in _HEAT_ORDER:
            label = HEAT_LABELS.get(heat, str(heat))
            color = HEAT_COLORS.get(heat, PALETTE["text_secondary"])
            heat_rows.append(
                f"<p style='margin:0 0 6px 0'>{_b(label, color)} — "
                f"{_HEAT_MEANINGS[heat]}</p>"
            )
        deriv = (
            f"<p style='margin:0 0 8px 0'>"
            f"{_b('Spread APR')} — средний фандинг альтов минус фандинг BTC, "
            f"в годовых:<br>"
            f"{_b('0..+10%', ok)} спокойно · "
            f"{_b('+10..+25%', warn)} много плеч · "
            f"{_b('&gt; +25%', err)} перегрев / риск сквиза.<br>"
            f"{_b('OI Share')} — доля открытого интереса, приходящаяся на "
            f"альты (0–100%).<br>"
            f"Бейдж статуса (цвет совпадает с карточкой):</p>"
            + "".join(heat_rows)
        )
        lay.addWidget(self._card("Деривативы", deriv))
        lay.addStretch(1)
        return page

    # -------------------- ВКЛАДКА 3: ГРАФИКИ --------------------

    def _build_charts_tab(self) -> QWidget:
        page, lay = self._tab_page()
        ok = PALETTE["ok"]
        err = PALETTE["err"]
        accent = PALETTE["accent"]
        spot = PALETTE["spot"]
        fut = PALETTE["fut"]
        muted = PALETTE["text_muted"]

        panel1 = (
            f"<p style='margin:0'>"
            f"Заголовок: {_b('Altseason Score · ASI 90D / 30D')}.<br>"
            f"{_b('Score', accent)} (толстая синяя) — итоговый скор 0–100 · "
            f"{_b('ASI90', ok)} (зелёная) — широта 90D · "
            f"{_b('ASI30', spot)} (оранжевая) — широта 30D.<br>"
            f"{_b('Зелёная зона ≥75', ok)} — альтсезон, "
            f"{_b('красная зона ≤25', err)} — биткоин-сезон.<br>"
            f"Когда ASI 30D пересекает ASI 90D снизу вверх — ротация в альты "
            f"ускоряется; обратное пересечение — импульс гаснет.</p>"
        )
        lay.addWidget(self._card("Панель 1 — Altseason Score", panel1))

        panel2 = (
            f"<p style='margin:0'>"
            f"Заголовок: {_b('Clean BTC Volume Share 7D')}.<br>"
            f"{_b('Spot', spot)} — доля BTC в спотовом обороте · "
            f"{_b('Futures', fut)} — доля BTC во фьючерсном обороте · "
            f"серый пунктир {_b('Base 60D', muted)} — среднее за 60 дней.<br>"
            f"Линии {_b('ниже пунктира', ok)} — оборот уходит из BTC в альты "
            f"(ротация); устойчивый рост выше базы — защитный спрос на BTC.<br>"
            f"Какую линию считать «активной» (спот / фьючерсы / среднее) "
            f"задаёт настройка {_b('Объём')} на верхней панели.</p>"
        )
        lay.addWidget(self._card("Панель 2 — BTC Volume Share", panel2))

        panel3 = (
            f"<p style='margin:0'>"
            f"Заголовок: {_b('Rotation Cascade (индекс = 100)')}.<br>"
            f"{_b('ETH/BTC', accent)} (синяя) → {_b('Top-10/BTC', ok)} "
            f"(зелёная, корзина Major) → {_b('Mid-Cap/BTC', spot)} "
            f"(оранжевая, корзина Mid) — все индексы пересчитаны к 100 на "
            f"первом дне окна.<br>"
            f"Серый пунктир — {_b('BTC', muted)} в USD (к 100) для справки; "
            f"тонкая горизонтальная пунктирная линия — уровень 100.<br>"
            f"{_b('Порядок каскада', accent)}: сначала растёт ETH/BTC, затем "
            f"Top-10, затем Mid-Cap. Если вверх идёт только ETH/BTC — "
            f"ротация ограничена крупнейшими альтами; если подтягиваются "
            f"Mid-Cap — она широкая.</p>"
        )
        lay.addWidget(self._card("Панель 3 — Rotation Cascade", panel3))

        hover = (
            "<p style='margin:0'>"
            "Наведи мышь на график — появится вертикальный crosshair и "
            "подсказка по дню: дата, режим рынка, Score / ASI 90D / ASI 30D, "
            "BTC Vol Share Spot и Fut, индексы каскада (ETH/BTC, Top-10, "
            "Mid-Cap), медиана Alt/BTC 30D и цена BTC.</p>"
        )
        lay.addWidget(self._card("Наведение мыши и crosshair", hover))
        lay.addStretch(1)
        return page

    # -------------------- ВКЛАДКА 4: ТАБЛИЦА МОНЕТ --------------------

    def _build_table_tab(self) -> QWidget:
        page, lay = self._tab_page()
        ok = PALETTE["ok"]
        warn = PALETTE["warn"]
        accent = PALETTE["accent"]
        muted = PALETTE["text_secondary"]

        quadrant_rows: list[str] = []
        for quadrant in _QUADRANT_ORDER:
            label = QUADRANT_LABELS.get(quadrant, quadrant.value)
            color = QUADRANT_COLORS.get(quadrant, PALETTE["text_secondary"])
            quadrant_rows.append(
                f"<p style='margin:0 0 6px 0'>{_b(label, color)} — "
                f"{_QUADRANT_MEANINGS[quadrant]}</p>"
            )
        lay.addWidget(
            self._card(
                "4 квадранта ротации (7D/BTC × 30D/BTC)",
                "".join(quadrant_rows),
            )
        )

        columns = (
            f"<p style='margin:0'>"
            f"{_b('Тикер')} — монета; двойной клик — сделать текущим тикером "
            f"приложения.<br>"
            f"{_b('Tier')} — Major (крупные, включая ETH) или Mid (средние).<br>"
            f"{_b('7D / 30D / 90D USD')} — доходность в долларах за 7/30/90 "
            f"дней.<br>"
            f"{_b('7D / 30D / 90D /BTC')} — точная относительная доходность к "
            f"BTC: (1+ret_alt)/(1+ret_btc)−1. Больше нуля — монета обгоняет "
            f"BTC.<br>"
            f"{_b('&gt;SMA20 / &gt;SMA50')} — «Да», если цена выше "
            f"20/50-дневной скользящей средней.<br>"
            f"{_b('Объём 7D')} — суммарный объём торгов за 7 дней (USD).<br>"
            f"{_b('VolAccel')} — ускорение объёма (7D к среднему за 30 дней): "
            f"{_b('&gt; 1.3x', ok)} всплеск интереса, "
            f"{_b('&lt; 0.8x', warn)} затухание.<br>"
            f"{_b('Funding APR')} — годовой фандинг фьючерсов: >0 — лонги "
            f"платят шортам (перегрев лонгов), &lt;0 — наоборот.<br>"
            f"{_b('Квадрант')} — фаза ротации по 7D/BTC и 30D/BTC (см. выше)."
            f"</p>"
        )
        lay.addWidget(self._card("Колонки таблицы", columns))

        controls = (
            f"<p style='margin:0'>"
            f"{_b('Двойной клик по строке', accent)} — сделать тикер текущим в "
            f"приложении.<br>"
            f"{_b('Правый клик по строке', accent)} — «Сделать текущим тикером» "
            f"или {_b('«Открыть в CVD &amp; OI Flow»', accent)} для проверки "
            f"потока.<br>"
            f"{_b('Поиск')} — фильтр по тикеру; {_b('чипы квадрантов')} "
            f"(Все / Лидер / Набирает силу / Слабеет / Аутсайдер) — быстрый "
            f"срез таблицы.<br>"
            f"{_b('Клик по заголовку колонки')} — сортировка (по умолчанию "
            f"30D/BTC по убыванию). {_b('Обновить', muted)} — полное "
            f"обновление данных, включая деривативы и макро.</p>"
        )
        lay.addWidget(self._card("Управление таблицей", controls))
        lay.addStretch(1)
        return page
