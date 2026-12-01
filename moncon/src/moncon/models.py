"""Data models shared by the protocol clients, the controller and the UI.

The Platform API capability shapes follow ``src/platform_api.rs``. Parsing is
lenient on purpose: Govee's metadata varies by SKU and changes without
notice, so one odd capability must never break the rest.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

# Capability type strings (DeviceCapabilityKind in platform_api.rs)
ON_OFF = "devices.capabilities.on_off"
TOGGLE = "devices.capabilities.toggle"
RANGE = "devices.capabilities.range"
MODE = "devices.capabilities.mode"
COLOR_SETTING = "devices.capabilities.color_setting"
SEGMENT_COLOR_SETTING = "devices.capabilities.segment_color_setting"
MUSIC_SETTING = "devices.capabilities.music_setting"
DYNAMIC_SCENE = "devices.capabilities.dynamic_scene"
WORK_MODE = "devices.capabilities.work_mode"
DYNAMIC_SETTING = "devices.capabilities.dynamic_setting"
TEMPERATURE_SETTING = "devices.capabilities.temperature_setting"
ONLINE = "devices.capabilities.online"
PROPERTY = "devices.capabilities.property"
EVENT = "devices.capabilities.event"

SCENE_KINDS = {DYNAMIC_SCENE, DYNAMIC_SETTING, MODE}

# The H2800's white light is specified as 2700-6500 K. Sending a value
# outside a model's declared range can black the light out instead of
# clamping (docs/FIELD_NOTES.md), so this is the fallback until the
# Platform API reports the real range.
H2800_DEFAULT_KELVIN_RANGE = (2700, 6500)


def short_type(kind: str) -> str:
    return kind.rsplit(".", 1)[-1]


@dataclass
class EnumOption:
    name: str
    value: Any

    @staticmethod
    def parse(raw: dict) -> "EnumOption":
        name = raw.get("name", "")
        if isinstance(name, dict):  # localized names: prefer English
            name = name.get("en") or name.get("key") or str(name)
        return EnumOption(name=str(name), value=raw.get("value"))


@dataclass
class Capability:
    kind: str
    instance: str
    parameters: dict | None = None
    raw: dict = field(default_factory=dict)

    @staticmethod
    def parse(raw: dict) -> "Capability":
        if not isinstance(raw, dict) or "type" not in raw or "instance" not in raw:
            raise ValueError(f"not a capability: {raw!r}")
        params = raw.get("parameters")
        return Capability(
            kind=str(raw["type"]),
            instance=str(raw["instance"]),
            parameters=params if isinstance(params, dict) else None,
            raw=raw,
        )

    @property
    def data_type(self) -> str | None:
        return (self.parameters or {}).get("dataType")

    def enum_options(self) -> list[EnumOption]:
        if self.data_type != "ENUM":
            return []
        out = []
        for opt in (self.parameters or {}).get("options", []) or []:
            if isinstance(opt, dict):
                out.append(EnumOption.parse(opt))
        return out

    def enum_value(self, name: str) -> Any | None:
        for opt in self.enum_options():
            if opt.name.lower() == name.lower():
                return opt.value
        return None

    def int_range(self) -> tuple[int, int] | None:
        if self.data_type != "INTEGER":
            return None
        rng = (self.parameters or {}).get("range") or {}
        try:
            return int(rng["min"]), int(rng["max"])
        except (KeyError, TypeError, ValueError):
            return None

    def struct_fields(self) -> list[dict]:
        if self.data_type != "STRUCT":
            return []
        return [f for f in (self.parameters or {}).get("fields", []) or [] if isinstance(f, dict)]

    def struct_field(self, name: str) -> dict | None:
        for f in self.struct_fields():
            if f.get("fieldName") == name:
                return f
        return None

    @property
    def label(self) -> str:
        return humanize(self.instance)


def humanize(instance: str) -> str:
    """``backgroundLightToggle`` -> ``Background Light Toggle``."""
    out = []
    for i, ch in enumerate(instance):
        if ch.isupper() and i and not instance[i - 1].isupper():
            out.append(" ")
        out.append(ch)
    text = "".join(out).replace("_", " ")
    return text[:1].upper() + text[1:]


def field_int_range(f: dict) -> tuple[int, int] | None:
    rng = f.get("range") or {}
    try:
        return int(rng["min"]), int(rng["max"])
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class DeviceInfo:
    """A device as described by the Platform API ``/user/devices`` list."""

    sku: str
    device: str
    name: str = ""
    device_type: str = ""
    capabilities: list[Capability] = field(default_factory=list)

    @staticmethod
    def parse(raw: dict) -> "DeviceInfo":
        caps = []
        for item in raw.get("capabilities", []) or []:
            try:
                caps.append(Capability.parse(item))
            except ValueError as err:
                log.warning("ignoring capability that cannot be parsed: %s", err)
        return DeviceInfo(
            sku=str(raw.get("sku", "")),
            device=str(raw.get("device", "")),
            name=str(raw.get("deviceName", "") or ""),
            device_type=str(raw.get("type", "") or ""),
            capabilities=caps,
        )

    def capability(self, instance: str) -> Capability | None:
        for cap in self.capabilities:
            if cap.instance.lower() == instance.lower():
                return cap
        return None

    def capabilities_of(self, *kinds: str) -> list[Capability]:
        return [c for c in self.capabilities if c.kind in kinds]

    def kelvin_range(self) -> tuple[int, int] | None:
        cap = self.capability("colorTemperatureK")
        return cap.int_range() if cap else None

    def brightness_range(self) -> tuple[int, int]:
        cap = self.capability("brightness")
        return (cap.int_range() if cap else None) or (1, 100)

    def supports(self, instance: str) -> bool:
        return self.capability(instance) is not None

    def segments(self) -> list[int]:
        """0-based segment indices from ``segmentedColorRgb``.

        Govee describes these two ways: an explicit ``options`` list, or a
        ``size`` (1-based labels) plus ``elementRange`` (0-based indices).
        """
        cap = self.capability("segmentedColorRgb")
        if not cap:
            return []
        seg = cap.struct_field("segment")
        if not seg:
            return []
        options = seg.get("options") or []
        values = [o.get("value") for o in options if isinstance(o, dict) and isinstance(o.get("value"), int)]
        if values:
            return sorted(set(values))
        size = seg.get("size") or {}
        elem = seg.get("elementRange") or {}
        try:
            count = 1 + int(size["max"]) - int(size["min"])
            start = int(elem["min"])
        except (KeyError, TypeError, ValueError):
            return []
        return list(range(start, start + max(0, count)))

    def segment_brightness_range(self) -> tuple[int, int] | None:
        cap = self.capability("segmentedBrightness")
        if not cap:
            return None
        f = cap.struct_field("brightness")
        return field_int_range(f) if f else None


@dataclass
class Scene:
    """A selectable effect: a Platform scene/DIY/snapshot, or a library scene."""

    name: str
    source: str  # "scene", "diy", "snapshot", "library", "mode:<instance>"
    kind: str = DYNAMIC_SCENE
    instance: str = "lightScene"
    value: Any = None
    # Library-only fields, for local ptReal playback
    scene_code: int = 0
    scence_param: str = ""

    @property
    def key(self) -> str:
        return f"{self.source}:{self.name}"


@dataclass
class DeviceState:
    on: bool | None = None
    brightness: int | None = None
    rgb: tuple[int, int, int] | None = None
    kelvin: int | None = None
    online: bool | None = None
    source: str = ""
    updated: float = field(default_factory=time.time)
    # Raw Platform capability states, keyed by instance, for toggles etc.
    capabilities: dict[str, Any] = field(default_factory=dict)

    def copy(self) -> "DeviceState":
        return DeviceState(
            on=self.on,
            brightness=self.brightness,
            rgb=self.rgb,
            kelvin=self.kelvin,
            online=self.online,
            source=self.source,
            updated=self.updated,
            capabilities=dict(self.capabilities),
        )


@dataclass
class ConnectionStatus:
    lan: str = "off"  # off | searching | ok | error
    lan_detail: str = ""
    cloud: str = "off"  # off | ok | error
    cloud_detail: str = ""
    device_name: str = ""
    ip: str = ""


def rgb_to_int(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    return ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def int_to_rgb(value: int) -> tuple[int, int, int]:
    value = int(value)
    return (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF


def clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))
