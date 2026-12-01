"""System tray icon with quick power toggle and presets menu."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from ..config import Preset
from ..models import DeviceState
from .theme import make_app_icon


class TrayController(QSystemTrayIcon):
    show_toggle_requested = pyqtSignal()
    power_toggle_requested = pyqtSignal()
    preset_requested = pyqtSignal(object)  # Preset
    refresh_requested = pyqtSignal()
    quit_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(make_app_icon(on=True), parent)
        self.setToolTip("moncon — Govee H2800")

        self._menu = QMenu(parent)
        self._show_action = self._menu.addAction("Show / Hide moncon")
        self._show_action.triggered.connect(self.show_toggle_requested.emit)

        self._power_action = self._menu.addAction("Toggle Power")
        self._power_action.triggered.connect(self.power_toggle_requested.emit)

        self._presets_menu = self._menu.addMenu("Presets")

        self._menu.addSeparator()
        refresh_action = self._menu.addAction("Refresh State")
        refresh_action.triggered.connect(self.refresh_requested.emit)
        quit_action = self._menu.addAction("Quit")
        quit_action.triggered.connect(self.quit_requested.emit)

        self.setContextMenu(self._menu)
        self.activated.connect(self._on_activated)

    def set_presets(self, presets: list[Preset]) -> None:
        self._presets_menu.clear()
        for preset in presets:
            act = self._presets_menu.addAction(preset.name)
            act.triggered.connect(lambda _=False, p=preset: self.preset_requested.emit(p))

    def update_state(self, state: DeviceState) -> None:
        is_on = True if state.on is None else state.on
        self.setIcon(make_app_icon(on=is_on, rgb=state.rgb))
        self._power_action.setText("Turn Off" if is_on else "Turn On")
        parts = ["moncon — Govee H2800"]
        if state.on is not None:
            parts.append("ON" if state.on else "OFF")
        if state.brightness is not None:
            parts.append(f"{state.brightness}%")
        if state.kelvin is not None:
            parts.append(f"{state.kelvin}K")
        self.setToolTip(" · ".join(parts))

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_toggle_requested.emit()
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self.power_toggle_requested.emit()
