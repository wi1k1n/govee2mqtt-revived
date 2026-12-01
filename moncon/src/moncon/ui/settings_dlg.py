"""Settings dialog for LAN, Platform API key, Kelvin range, and tray behavior."""

from __future__ import annotations

from dataclasses import asdict

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..config import Config


class SettingsDialog(QDialog):
    def __init__(self, config: Config, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("moncon Settings")
        self.setMinimumWidth(420)
        self._orig = config

        root = QVBoxLayout(self)
        root.setSpacing(10)

        # ---- Target Device ----
        dev_box = QGroupBox("Target Light Bar")
        dev_form = QFormLayout(dev_box)
        self._sku = QLineEdit(config.sku)
        self._device_id = QLineEdit(config.device_id)
        self._device_id.setPlaceholderText("Optional (auto-matches first H2800)")
        self._device_ip = QLineEdit(config.device_ip)
        self._device_ip.setPlaceholderText("Optional static IP, e.g. 192.168.1.50")
        dev_form.addRow("SKU:", self._sku)
        dev_form.addRow("Device ID:", self._device_id)
        dev_form.addRow("Static LAN IP:", self._device_ip)
        root.addWidget(dev_box)

        # ---- LAN ----
        lan_box = QGroupBox("LAN Control (Local UDP 4001-4003)")
        lan_form = QFormLayout(lan_box)
        self._lan_enabled = QCheckBox("Enable LAN control (fastest, no cloud)")
        self._lan_enabled.setChecked(config.lan_enabled)
        self._lan_multicast = QCheckBox("Use multicast discovery (239.255.255.250)")
        self._lan_multicast.setChecked(config.lan_multicast)
        self._lan_bcast_all = QCheckBox("Broadcast to each local subnet")
        self._lan_bcast_all.setChecked(config.lan_broadcast_all)
        self._lan_global = QCheckBox("Global broadcast (255.255.255.255)")
        self._lan_global.setChecked(config.lan_global_broadcast)
        self._lan_poll = QSpinBox()
        self._lan_poll.setRange(3, 300)
        self._lan_poll.setSuffix(" s")
        self._lan_poll.setValue(config.lan_poll_seconds)
        lan_form.addRow(self._lan_enabled)
        lan_form.addRow(self._lan_multicast)
        lan_form.addRow(self._lan_bcast_all)
        lan_form.addRow(self._lan_global)
        lan_form.addRow("Poll interval:", self._lan_poll)
        root.addWidget(lan_box)

        # ---- Platform API ----
        cloud_box = QGroupBox("Govee Platform API (Capabilities, Scenes & Fallback)")
        cloud_form = QFormLayout(cloud_box)
        self._cloud_enabled = QCheckBox("Enable Platform API")
        self._cloud_enabled.setChecked(config.cloud_enabled)
        self._orig_key = config.api_key()
        self._api_key = QLineEdit(self._orig_key)
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setPlaceholderText("Stored in Windows Credential Manager")
        self._lib_scenes = QCheckBox("Fetch Govee scene library (for LAN scenes)")
        self._lib_scenes.setChecked(config.library_scenes)
        self._prefer_lan_scenes = QCheckBox("Prefer LAN ptReal for scenes (experimental)")
        self._prefer_lan_scenes.setChecked(config.prefer_lan_scenes)
        cloud_form.addRow(self._cloud_enabled)
        cloud_form.addRow("API Key:", self._api_key)
        cloud_form.addRow(self._lib_scenes)
        cloud_form.addRow(self._prefer_lan_scenes)
        root.addWidget(cloud_box)

        # ---- App & Kelvin override ----
        app_box = QGroupBox("Desktop & Range")
        app_form = QFormLayout(app_box)
        self._close_to_tray = QCheckBox("Minimize to system tray when closing window")
        self._close_to_tray.setChecked(config.close_to_tray)

        k_row = QHBoxLayout()
        self._k_min = QSpinBox()
        self._k_min.setRange(0, 9000)
        self._k_min.setSpecialValueText("Auto")
        self._k_min.setValue(config.kelvin_min)
        self._k_max = QSpinBox()
        self._k_max.setRange(0, 9000)
        self._k_max.setSpecialValueText("Auto")
        self._k_max.setValue(config.kelvin_max)
        k_row.addWidget(self._k_min)
        k_row.addWidget(QLabel("to"))
        k_row.addWidget(self._k_max)
        k_row.addWidget(QLabel("K"))
        app_form.addRow(self._close_to_tray)
        app_form.addRow("Kelvin override:", k_row)
        root.addWidget(app_box)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def build_config(self) -> Config:
        data = asdict(self._orig)
        cfg = Config(**{k: v for k, v in data.items() if k != "presets"})
        cfg.presets = list(self._orig.presets)
        cfg.sku = self._sku.text().strip() or "H2800"
        cfg.device_id = self._device_id.text().strip()
        cfg.device_ip = self._device_ip.text().strip()
        cfg.lan_enabled = self._lan_enabled.isChecked()
        cfg.lan_multicast = self._lan_multicast.isChecked()
        cfg.lan_broadcast_all = self._lan_bcast_all.isChecked()
        cfg.lan_global_broadcast = self._lan_global.isChecked()
        cfg.lan_poll_seconds = self._lan_poll.value()
        cfg.cloud_enabled = self._cloud_enabled.isChecked()
        cfg.library_scenes = self._lib_scenes.isChecked()
        cfg.prefer_lan_scenes = self._prefer_lan_scenes.isChecked()
        cfg.close_to_tray = self._close_to_tray.isChecked()
        cfg.kelvin_min = self._k_min.value()
        cfg.kelvin_max = self._k_max.value()
        if self._api_key.text() != self._orig_key:
            cfg.set_api_key(self._api_key.text())
        return cfg
