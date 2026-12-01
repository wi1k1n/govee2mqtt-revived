"""Main PyQt6 window tying together controls, presets, zones, scenes, and tray."""

from __future__ import annotations

import base64

from PyQt6.QtCore import QByteArray
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..bridge import AsyncBridge
from ..config import Config, Preset
from ..models import ConnectionStatus, DeviceInfo, DeviceState, Scene
from .light_panel import LightPanel
from .presets_bar import PresetsBar
from .scenes_panel import ScenesPanel
from .settings_dlg import SettingsDialog
from .theme import make_app_icon
from .tray import TrayController
from .zones_panel import ZonesPanel


def _badge_style(state: str) -> str:
    colors = {
        "ok": ("#153322", "#4ade80"),
        "searching": ("#332a14", "#facc15"),
        "error": ("#381a1c", "#f87171"),
        "off": ("#242832", "#8f98a8"),
    }
    bg, fg = colors.get(state, colors["off"])
    return f"background-color: {bg}; color: {fg}; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;"


class MainWindow(QMainWindow):
    def __init__(self, config: Config, *, start_bridge: bool = True):
        super().__init__()
        self.config = config
        self._quitting = False
        self._last_state = DeviceState()

        self.setWindowTitle("moncon — Govee H2800")
        self.setWindowIcon(make_app_icon(on=True))
        self.resize(450, 620)
        self._restore_geometry()

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 8)
        root.setSpacing(8)

        # ---- Header: Device Name + LAN/Cloud status pills + buttons ----
        header = QHBoxLayout()
        header.setSpacing(6)
        self._title_lbl = QLabel(config.sku)
        self._title_lbl.setStyleSheet("font-size: 15px; font-weight: 700;")
        header.addWidget(self._title_lbl)

        self._lan_badge = QLabel("LAN")
        self._cloud_badge = QLabel("Cloud")
        self._lan_badge.setStyleSheet(_badge_style("off"))
        self._cloud_badge.setStyleSheet(_badge_style("off"))
        header.addWidget(self._lan_badge)
        header.addWidget(self._cloud_badge)
        header.addStretch(1)

        refresh_btn = QPushButton("↻")
        refresh_btn.setToolTip("Refresh status")
        refresh_btn.setFixedWidth(32)
        settings_btn = QPushButton("⚙")
        settings_btn.setToolTip("Settings")
        settings_btn.setFixedWidth(32)
        header.addWidget(refresh_btn)
        header.addWidget(settings_btn)
        root.addLayout(header)

        # ---- Quick Presets Bar ----
        self.presets_bar = PresetsBar()
        self.presets_bar.set_presets(config.presets)
        root.addWidget(self.presets_bar)

        # ---- Tabs ----
        self.tabs = QTabWidget()
        self.light_panel = LightPanel()
        self.zones_panel = ZonesPanel()
        self.scenes_panel = ScenesPanel()
        self.scenes_panel.set_favorites(config.favorite_scenes)

        self.tabs.addTab(self.light_panel, "Light")
        self.tabs.addTab(self.zones_panel, "Zones & Segments")
        self.tabs.addTab(self.scenes_panel, "Scenes")
        root.addWidget(self.tabs, 1)

        self.statusBar().showMessage("Starting...")

        # ---- System Tray ----
        self.tray: TrayController | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = TrayController(self)
            self.tray.set_presets(config.presets)
            self.tray.show_toggle_requested.connect(self.toggle_visibility)
            self.tray.power_toggle_requested.connect(lambda: self.bridge.toggle_power())
            self.tray.preset_requested.connect(lambda p: self.bridge.apply_preset(p))
            self.tray.refresh_requested.connect(lambda: self.bridge.refresh_now())
            self.tray.quit_requested.connect(self.quit_app)
            self.tray.show()

        # ---- Asyncio Bridge ----
        self.bridge = AsyncBridge(config, self)
        self.bridge.state_changed.connect(self._on_state)
        self.bridge.status_changed.connect(self._on_status)
        self.bridge.device_info_changed.connect(self._on_device_info)
        self.bridge.scenes_changed.connect(self._on_scenes)
        self.bridge.error_occurred.connect(self._on_error)
        self.bridge.log_message.connect(self._on_log)

        # ---- Wire UI signals -> Bridge ----
        refresh_btn.clicked.connect(self.bridge.refresh_now)
        settings_btn.clicked.connect(self._open_settings)

        self.light_panel.power_toggled.connect(self.bridge.set_power)
        self.light_panel.brightness_changed.connect(self.bridge.schedule_brightness)
        self.light_panel.kelvin_changed.connect(self.bridge.schedule_kelvin)
        self.light_panel.rgb_changed.connect(self.bridge.schedule_rgb)

        self.presets_bar.preset_clicked.connect(self.bridge.apply_preset)
        self.presets_bar.save_requested.connect(self._save_preset)
        self.presets_bar.delete_requested.connect(self._delete_preset)

        self.zones_panel.toggle_changed.connect(self.bridge.set_toggle)
        self.zones_panel.capability_changed.connect(self.bridge.set_capability)
        self.zones_panel.segment_rgb_requested.connect(self.bridge.set_segment_rgb)
        self.zones_panel.segment_brightness_requested.connect(self.bridge.set_segment_brightness)
        self.zones_panel.raw_pt_real_requested.connect(self.bridge.send_raw_pt_real_hex)

        self.scenes_panel.scene_activated.connect(self.bridge.activate_scene)
        self.scenes_panel.favorite_toggled.connect(self._toggle_favorite_scene)

        if start_bridge:
            self.bridge.start()

    # ----------------------------------------------------- bridge slots

    def _on_state(self, state: DeviceState) -> None:
        self._last_state = state
        self.light_panel.apply_state(state)
        self.zones_panel.apply_state(state)
        is_on = True if state.on is None else state.on
        self.setWindowIcon(make_app_icon(on=is_on, rgb=state.rgb))
        if self.tray:
            self.tray.update_state(state)

    def _on_status(self, st: ConnectionStatus) -> None:
        self._title_lbl.setText(st.device_name or self.config.sku)
        self._lan_badge.setStyleSheet(_badge_style(st.lan))
        self._lan_badge.setToolTip(f"LAN: {st.lan_detail or st.lan}")
        self._cloud_badge.setStyleSheet(_badge_style(st.cloud))
        self._cloud_badge.setToolTip(f"Platform API: {st.cloud_detail or st.cloud}")
        if st.lan == "ok":
            self.statusBar().showMessage(f"Connected via LAN ({st.ip})")
        elif st.cloud == "ok":
            self.statusBar().showMessage(f"Connected via Platform API ({st.cloud_detail})")
        elif st.lan_detail:
            self.statusBar().showMessage(st.lan_detail)

    def _on_device_info(self, info: DeviceInfo | None) -> None:
        lo, hi = self.bridge.controller.kelvin_range()
        self.light_panel.set_kelvin_range(lo, hi)
        blo, bhi = self.bridge.controller.brightness_range()
        self.light_panel.set_brightness_range(blo, bhi)
        self.zones_panel.set_device_info(info)

    def _on_scenes(self, scenes: list[Scene]) -> None:
        self.scenes_panel.set_scenes(scenes)

    def _on_error(self, msg: str) -> None:
        self.statusBar().showMessage(f"Error: {msg}", 8000)

    def _on_log(self, msg: str) -> None:
        self.statusBar().showMessage(msg, 4000)

    # ----------------------------------------------------- user actions

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.config, self)
        if dlg.exec():
            self.config = dlg.build_config()
            self.config.save()
            lo, hi = self.bridge.controller.kelvin_range()
            self.light_panel.set_kelvin_range(lo, hi)
            self.statusBar().showMessage("Reconnecting with updated settings...", 4000)
            self.bridge.reconfigure(self.config)

    def _save_preset(self, name: str) -> None:
        st = self._last_state
        preset = Preset(
            name=name,
            on=True if st.on is None else st.on,
            brightness=st.brightness,
            kelvin=st.kelvin,
            rgb=list(st.rgb) if st.rgb else None,
        )
        self.config.presets = [p for p in self.config.presets if p.name != name] + [preset]
        self.config.save()
        self.presets_bar.set_presets(self.config.presets)
        if self.tray:
            self.tray.set_presets(self.config.presets)
        self.statusBar().showMessage(f"Saved preset '{name}'", 3000)

    def _delete_preset(self, name: str) -> None:
        self.config.presets = [p for p in self.config.presets if p.name != name]
        self.config.save()
        self.presets_bar.set_presets(self.config.presets)
        if self.tray:
            self.tray.set_presets(self.config.presets)
        self.statusBar().showMessage(f"Removed preset '{name}'", 3000)

    def _toggle_favorite_scene(self, key: str) -> None:
        if key in self.config.favorite_scenes:
            self.config.favorite_scenes.remove(key)
        else:
            self.config.favorite_scenes.append(key)
        self.config.save()

    # ------------------------------------------------------- lifecycle

    def toggle_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _restore_geometry(self) -> None:
        if self.config.window_geometry:
            try:
                raw = base64.b64decode(self.config.window_geometry)
                self.restoreGeometry(QByteArray(raw))
            except Exception:
                pass

    def _save_geometry(self) -> None:
        self.config.window_geometry = base64.b64encode(bytes(self.saveGeometry())).decode("ascii")
        try:
            self.config.save()
        except OSError:
            pass

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._quitting and self.config.close_to_tray and self.tray and self.tray.isVisible():
            event.ignore()
            self.hide()
            return
        self._save_geometry()
        self.bridge.stop()
        if self.tray:
            self.tray.hide()
        event.accept()

    def quit_app(self) -> None:
        self._quitting = True
        self.close()
        app = QApplication.instance()
        if app:
            app.quit()
