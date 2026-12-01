"""Offscreen PyQt6 smoke tests for MainWindow and child panels."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from moncon.config import Config
from moncon.models import ConnectionStatus, DeviceInfo, DeviceState, Scene
from moncon.ui.main_window import MainWindow
from moncon.ui.settings_dlg import SettingsDialog
from moncon.ui.theme import DARK_QSS


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(DARK_QSS)
    return app


def test_main_window_renders_and_syncs_state(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(Config, "api_key", lambda self: "")
    monkeypatch.setattr(Config, "set_api_key", lambda self, key: "mock")
    cfg = Config(sku="H2800", lan_enabled=False, cloud_enabled=False)
    win = MainWindow(cfg, start_bridge=False)
    try:
        # Push synthetic H2800 DeviceInfo with toggles + segments
        info = DeviceInfo.parse(
            {
                "sku": "H2800",
                "device": "XX:XX:XX:XX:XX:XX:12:34",
                "deviceName": "Desk Light Bar",
                "type": "devices.types.light",
                "capabilities": [
                    {
                        "type": "devices.capabilities.color_setting",
                        "instance": "colorTemperatureK",
                        "parameters": {"dataType": "INTEGER", "range": {"min": 2700, "max": 6500, "precision": 1}},
                    },
                    {
                        "type": "devices.capabilities.toggle",
                        "instance": "backgroundLightToggle",
                        "parameters": {
                            "dataType": "ENUM",
                            "options": [{"name": "on", "value": 1}, {"name": "off", "value": 0}],
                        },
                    },
                    {
                        "type": "devices.capabilities.segment_color_setting",
                        "instance": "segmentedColorRgb",
                        "parameters": {
                            "dataType": "STRUCT",
                            "fields": [
                                {
                                    "fieldName": "segment",
                                    "dataType": "Array",
                                    "options": [{"value": i} for i in range(6)],
                                }
                            ],
                        },
                    },
                ],
            }
        )
        win._on_device_info(info)
        win._on_status(ConnectionStatus(lan="ok", lan_detail="H2800 @ 192.0.2.1", ip="192.0.2.1", device_name="Desk Light Bar"))
        win._on_state(
            DeviceState(
                on=True,
                brightness=72,
                kelvin=4200,
                source="lan",
                capabilities={"backgroundLightToggle": 1},
            )
        )
        win._on_scenes([Scene(name="Sunrise", source="scene", value={"id": 1}), Scene(name="Aurora", source="library", scene_code=10)])

        assert win.light_panel.power_btn.isChecked()
        assert win.light_panel.bri_slider.value() == 72
        assert win.light_panel.kel_slider.value() == 4200
        assert "backgroundLightToggle" in win.zones_panel._cap_widgets
        assert len(win.zones_panel._seg_buttons) == 6
        assert win.scenes_panel._list.count() == 2

        # Settings dialog round-trip
        dlg = SettingsDialog(cfg, win)
        built = dlg.build_config()
        assert built.sku == "H2800"
        dlg.close()
    finally:
        win._quitting = True
        win.close()
