"""Инструмент визуального редактирования config.json."""

from typing import Any, cast

from PySide6.QtWidgets import QWidget

from app.core.tools import BaseTool, register_tool
from app.tools.settings.page import SettingsPage


@register_tool
class SettingsTool(BaseTool):
    """Инструмент настроек config.json."""

    tool_id = "settings"
    title = "Настройки (config.json)"
    nav_label = "⚙  Настройки"
    nav_group = "СИСТЕМА"
    order = 900

    @property
    def page(self) -> SettingsPage:
        return cast(SettingsPage, self.widget)

    def create_widget(self) -> QWidget:
        page = SettingsPage(self.context.config)
        page.saved.connect(self._on_saved)
        page.toast_requested.connect(self.context.host.show_toast)
        return page

    def on_shown(self) -> None:
        """Подтягивает актуальный config.json при каждом показе вкладки настроек."""
        if self.is_widget_created:
            self.page.load_from_disk()

    def shutdown(self, timeout: float = 1.0) -> None:
        super().shutdown(timeout)

    def _on_saved(self, cfg: dict[str, Any], recalculate: bool) -> None:
        self.context.host.set_symbol(str(cfg.get("SYMBOL", self.context.config.current.symbol)))
        # Единая шина: инструменты сами решают, изменились ли их параметры.
        self.context.events.emit_config_changed(self.context.config.current)
        if recalculate:
            self.context.host.switch_tool("calibrator")
        if self.context.commands.is_registered("calibration.mark_stale"):
            self.context.commands.invoke("calibration.mark_stale")
        if recalculate:
            self.context.host.show_toast(
                "✓ Настройки сохранены — нажмите «Пересчитать» в Calibrator"
            )
        else:
            self.context.host.show_toast("✓ Настройки сохранены в config.json")
