"""Controller routing, Kelvin clamping, coalescing, and probe redaction tests."""

import asyncio
import json

import httpx
import pytest

from moncon.config import Config, Preset
from moncon.controller import LightController
from moncon.models import H2800_DEFAULT_KELVIN_RANGE, Scene
from moncon.probe import redact_probe_report
from moncon.protocol.lan import LanClient, LanDevice
from moncon.protocol.platform_api import PlatformClient


@pytest.fixture(autouse=True)
def _no_real_keyring(monkeypatch):
    monkeypatch.setattr(Config, "api_key", lambda self: self.api_key_fallback)


class FakeLan(LanClient):
    """In-memory LAN client that records outgoing commands."""

    def __init__(self, device: LanDevice | None = None):
        super().__init__()
        self._fake_started = False
        self._fake_device = device
        self.calls: list[tuple] = []

    @property
    def started(self) -> bool:
        return self._fake_started

    async def start(self) -> None:
        self._fake_started = True

    def close(self) -> None:
        self._fake_started = False

    async def discover(self, *args, **kwargs):
        if self._fake_device:
            for cb in list(self.on_device):
                cb(self._fake_device)
            return [self._fake_device]
        return []

    async def scan_ip(self, ip: str, timeout: float = 3.0):
        if self._fake_device and self._fake_device.ip == ip:
            return self._fake_device
        return None

    async def query_status(self, ip: str, respect_breaker: bool = False):
        from moncon.protocol.lan import LanStatus

        return LanStatus(on=True, brightness=50, rgb=(0, 0, 0), kelvin=4000)

    def turn(self, ip: str, on: bool) -> None:
        self.calls.append(("turn", ip, on))

    def brightness(self, ip: str, percent: int) -> None:
        self.calls.append(("brightness", ip, percent))

    def color_rgb(self, ip: str, rgb: tuple[int, int, int]) -> None:
        self.calls.append(("rgb", ip, rgb))

    def color_kelvin(self, ip: str, kelvin: int) -> None:
        self.calls.append(("kelvin", ip, kelvin))

    def pt_real(self, ip: str, frames: list[str]) -> None:
        self.calls.append(("ptReal", ip, frames))


def _mock_platform_factory(recorded: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/router/api/v1/user/devices":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "success",
                    "data": [
                        {
                            "sku": "H2800",
                            "device": "AA:BB:CC:DD:EE:FF:00:11",
                            "deviceName": "Monitor Light Bar",
                            "type": "devices.types.light",
                            "capabilities": [
                                {
                                    "type": "devices.capabilities.on_off",
                                    "instance": "powerSwitch",
                                    "parameters": {
                                        "dataType": "ENUM",
                                        "options": [{"name": "on", "value": 1}, {"name": "off", "value": 0}],
                                    },
                                },
                                {
                                    "type": "devices.capabilities.range",
                                    "instance": "brightness",
                                    "parameters": {
                                        "dataType": "INTEGER",
                                        "range": {"min": 1, "max": 100, "precision": 1},
                                    },
                                },
                                {
                                    "type": "devices.capabilities.color_setting",
                                    "instance": "colorTemperatureK",
                                    "parameters": {
                                        "dataType": "INTEGER",
                                        "range": {"min": 2700, "max": 6500, "precision": 1},
                                    },
                                },
                                {
                                    "type": "devices.capabilities.color_setting",
                                    "instance": "colorRgb",
                                    "parameters": {
                                        "dataType": "INTEGER",
                                        "range": {"min": 0, "max": 16777215, "precision": 1},
                                    },
                                },
                                {
                                    "type": "devices.capabilities.toggle",
                                    "instance": "backgroundLightToggle",
                                    "parameters": {
                                        "dataType": "ENUM",
                                        "options": [{"name": "on", "value": 1}, {"name": "off", "value": 0}],
                                    },
                                },
                            ],
                        }
                    ],
                },
            )
        if request.url.path == "/router/api/v1/device/state":
            return httpx.Response(
                200,
                json={
                    "requestId": "r",
                    "code": 200,
                    "msg": "success",
                    "payload": {
                        "sku": "H2800",
                        "device": "AA:BB:CC:DD:EE:FF:00:11",
                        "capabilities": [
                            {"type": "devices.capabilities.on_off", "instance": "powerSwitch", "state": {"value": 1}},
                            {"type": "devices.capabilities.range", "instance": "brightness", "state": {"value": 60}},
                        ],
                    },
                },
            )
        if request.url.path in ("/router/api/v1/device/scenes", "/router/api/v1/device/diy-scenes"):
            return httpx.Response(
                200,
                json={"requestId": "r", "code": 200, "msg": "success", "payload": {"sku": "H2800", "device": "x", "capabilities": []}},
            )
        if request.url.path == "/router/api/v1/device/control":
            body = json.loads(request.content)
            recorded.append(body["payload"]["capability"])
            return httpx.Response(200, json={"requestId": "r", "code": 200, "msg": "success", "capability": {}})
        return httpx.Response(404)

    return lambda key: PlatformClient(key, transport=httpx.MockTransport(handler))


async def _no_library(_sku: str):
    return []


async def test_prefers_lan_and_clamps_kelvin():
    lan = FakeLan(LanDevice(ip="192.168.1.50", device="AA:BB", sku="H2800"))
    cloud_calls: list[dict] = []
    cfg = Config(sku="H2800", lan_enabled=True, cloud_enabled=True, library_scenes=False, api_key_fallback="KEY")
    ctrl = LightController(
        cfg,
        lan=lan,
        platform_factory=_mock_platform_factory(cloud_calls),
        library_fetcher=_no_library,
        lan_debounce=0.02,
    )
    await ctrl.start()
    try:
        assert ctrl.kelvin_range() == H2800_DEFAULT_KELVIN_RANGE
        await ctrl.set_kelvin(1000)  # clamped to 2700
        await ctrl.set_kelvin(9000)  # clamped to 6500
        await ctrl.set_brightness(80)
        assert ("kelvin", "192.168.1.50", 2700) in lan.calls
        assert ("kelvin", "192.168.1.50", 6500) in lan.calls
        assert ("brightness", "192.168.1.50", 80) in lan.calls
        # Cloud was not used for basic LAN-capable controls
        assert cloud_calls == []

        # Toggle goes to Platform API
        await ctrl.set_toggle("backgroundLightToggle", True)
        assert cloud_calls[-1]["instance"] == "backgroundLightToggle"
        assert cloud_calls[-1]["value"] == 1
    finally:
        await ctrl.stop()


async def test_falls_back_to_cloud_when_lan_disabled():
    lan = FakeLan()
    cloud_calls: list[dict] = []
    cfg = Config(sku="H2800", lan_enabled=False, cloud_enabled=True, library_scenes=False, api_key_fallback="KEY")
    ctrl = LightController(
        cfg,
        lan=lan,
        platform_factory=_mock_platform_factory(cloud_calls),
        library_fetcher=_no_library,
    )
    await ctrl.start()
    try:
        await ctrl.set_power(True)
        await ctrl.set_rgb((10, 20, 30))
        assert [c["instance"] for c in cloud_calls] == ["powerSwitch", "colorRgb"]
    finally:
        await ctrl.stop()


async def test_slider_coalescing_sends_only_latest():
    lan = FakeLan(LanDevice(ip="192.168.1.50", device="AA:BB", sku="H2800"))
    cfg = Config(sku="H2800", lan_enabled=True, cloud_enabled=False, library_scenes=False)
    ctrl = LightController(cfg, lan=lan, library_fetcher=_no_library, lan_debounce=0.04)
    await ctrl.start()
    try:
        for v in (10, 20, 30, 40, 77):
            ctrl.schedule_brightness(v)
        await asyncio.sleep(0.1)
        bri_calls = [c for c in lan.calls if c[0] == "brightness"]
        assert bri_calls == [("brightness", "192.168.1.50", 77)]
    finally:
        await ctrl.stop()


async def test_apply_preset_and_lan_scene():
    lan = FakeLan(LanDevice(ip="192.168.1.50", device="AA:BB", sku="H2800"))
    cfg = Config(sku="H2800", lan_enabled=True, cloud_enabled=False, library_scenes=False, prefer_lan_scenes=True)
    ctrl = LightController(cfg, lan=lan, library_fetcher=_no_library)
    await ctrl.start()
    try:
        await ctrl.apply_preset(Preset("Warm", on=True, brightness=45, kelvin=3200))
        assert ("turn", "192.168.1.50", True) in lan.calls
        assert ("brightness", "192.168.1.50", 45) in lan.calls
        assert ("kelvin", "192.168.1.50", 3200) in lan.calls

        scene = Scene(name="Forest", source="library", scene_code=212, scence_param="")
        await ctrl.activate_scene(scene)
        assert any(c[0] == "ptReal" for c in lan.calls)
    finally:
        await ctrl.stop()


def test_probe_redaction():
    raw = {
        "lan_devices": [{"ip": "10.0.0.42", "device": "AA:BB:CC:DD:EE:FF:12:34", "sku": "H2800"}],
        "platform_devices": [{"device": "AA:BB:CC:DD:EE:FF:12:34", "sku": "H2800"}],
        "platform_state": {"payload": {"device": "AA:BB:CC:DD:EE:FF:12:34"}},
    }
    redacted = redact_probe_report(raw)
    assert redacted["lan_devices"][0]["ip"] == "192.0.2.1"
    assert "AA:BB:CC:DD" not in json.dumps(redacted)
    assert redacted["lan_devices"][0]["device"].endswith("12:34")


async def test_h2800_zones_gradient_and_segments_work_in_lan_only_mode():
    from moncon.protocol import ble

    lan = FakeLan(LanDevice(ip="192.168.1.50", device="AA:BB", sku="H2800"))
    cfg = Config(sku="H2800", lan_enabled=True, cloud_enabled=False, library_scenes=False)
    ctrl = LightController(cfg, lan=lan, library_fetcher=_no_library)
    await ctrl.start()
    try:
        await ctrl.set_toggle("ambientLightToggle", False)
        await ctrl.set_toggle("wallWashingLightToggle", True)
        await ctrl.set_toggle("deskLightToggle", False)
        await ctrl.set_toggle("gradientToggle", True)
        await ctrl.set_segment_rgb([0], (0x12, 0x34, 0x56))
        await ctrl.set_segment_brightness([0], 42)

        pt_frames = [c[2][0] for c in lan.calls if c[0] == "ptReal"]
        assert pt_frames == [
            ble.to_base64_frames(ble.encode_h2800_zone_toggle("ambientLightToggle", False))[0],
            ble.to_base64_frames(ble.encode_h2800_zone_toggle("wallWashingLightToggle", True))[0],
            ble.to_base64_frames(ble.encode_h2800_zone_toggle("deskLightToggle", False))[0],
            ble.to_base64_frames(ble.encode_h2800_gradient(True))[0],
            ble.to_base64_frames(ble.encode_h2800_segment_rgb([0], 0x12, 0x34, 0x56))[0],
            ble.to_base64_frames(ble.encode_h2800_segment_brightness([0], 42))[0],
        ]
    finally:
        await ctrl.stop()
