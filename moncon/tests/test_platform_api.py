"""Platform API parsing and request tests, using the repo's test-data fixtures."""

import json
from pathlib import Path

import httpx
import pytest

from moncon.models import DeviceInfo
from moncon.protocol.platform_api import (
    PlatformClient,
    PlatformError,
    parse_devices,
    parse_state,
    scenes_from_capabilities,
)
from moncon.protocol.scene_library import parse_library

TEST_DATA = Path(__file__).resolve().parents[2] / "test-data"


def load(name):
    return json.loads((TEST_DATA / name).read_text(encoding="utf-8"))


def test_parse_device_list_fixture():
    devices = parse_devices(load("list_devices.json"))
    assert devices
    h6601 = next(d for d in devices if d.sku == "H6601")
    assert h6601.supports("powerSwitch")
    assert h6601.capability("gradientToggle").enum_value("on") == 1
    assert h6601.brightness_range() == (1, 100)
    assert h6601.segments() == list(range(15))


def test_segments_from_size_and_element_range():
    info = DeviceInfo.parse({
        "sku": "HX", "device": "d",
        "capabilities": [{
            "type": "devices.capabilities.segment_color_setting", "instance": "segmentedColorRgb",
            "parameters": {"dataType": "STRUCT", "fields": [
                {"fieldName": "segment", "dataType": "Array", "size": {"min": 1, "max": 4},
                 "elementRange": {"min": 0, "max": 3}},
            ]},
        }],
    })
    assert info.segments() == [0, 1, 2, 3]


def test_bad_capability_is_skipped():
    info = DeviceInfo.parse({"sku": "HX", "device": "d", "capabilities": [{"nope": 1},
                             {"type": "devices.capabilities.on_off", "instance": "powerSwitch"}]})
    assert [c.instance for c in info.capabilities] == ["powerSwitch"]


def test_localized_option_names():
    info = DeviceInfo.parse({"sku": "HX", "device": "d", "capabilities": [{
        "type": "devices.capabilities.mode", "instance": "m",
        "parameters": {"dataType": "ENUM", "options": [{"name": {"en": "Reading", "de": "Lesen"}, "value": 3}]},
    }]})
    assert info.capability("m").enum_options()[0].name == "Reading"


def test_parse_state_fixture():
    state = parse_state(load("get_device_state.json"))
    assert state.on is False
    assert state.online is False
    assert state.brightness == 5
    assert state.rgb == (255, 255, 255)
    assert state.capabilities["nightlightToggle"] == 1


def test_scene_extraction_from_scene_fixture():
    devices = parse_devices(load("list_devices.json"))
    scenes = [s for d in devices for s in scenes_from_capabilities(d.capabilities, "scene")]
    assert all(s.name for s in scenes)


def test_parse_scene_library_fixture():
    scenes = parse_library(load("light-effect-library-h6072.json"))
    assert scenes
    sunrise = next(s for s in scenes if s.name == "Sunrise")
    assert sunrise.scene_code == 2099 and sunrise.scence_param


def _client(handler):
    return PlatformClient("KEY", transport=httpx.MockTransport(handler))


async def test_control_request_shape():
    seen = {}

    def handler(request: httpx.Request):
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"requestId": "x", "code": 200, "msg": "success", "capability": {}})

    info = parse_devices(load("list_devices.json"))[0]
    client = _client(handler)
    await client.set_brightness(info, 500)
    await client.aclose()
    assert seen["headers"]["Govee-API-Key"] == "KEY"
    cap = seen["body"]["payload"]["capability"]
    assert cap == {"type": "devices.capabilities.range", "instance": "brightness", "value": 100}
    assert seen["body"]["payload"]["sku"] == info.sku


async def test_embedded_error_code_raises():
    client = _client(lambda r: httpx.Response(200, json={"code": 400, "msg": "bad"}))
    with pytest.raises(PlatformError):
        await client.get_devices()
    await client.aclose()


async def test_scenes_400_means_none():
    client = _client(lambda r: httpx.Response(400, json={"code": 400, "msg": "devices not support"}))
    assert await client.get_scenes("H2800", "d") == []
    await client.aclose()
