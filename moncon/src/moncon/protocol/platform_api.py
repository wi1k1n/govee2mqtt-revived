"""Govee Platform API v1 client (``https://openapi.api.govee.com``).

Ported from ``src/platform_api.rs``. Authenticated by an API key from the
Govee Home app (Profile -> Settings -> Apply for API Key). It is rate
limited (Govee documents 10,000 requests a day per account), so the
controller only uses it for discovery, scenes, extras the LAN API lacks, and
as a fallback when LAN is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import httpx

from ..models import (
    DYNAMIC_SCENE,
    MODE,
    DYNAMIC_SETTING,
    Capability,
    DeviceInfo,
    DeviceState,
    Scene,
    clamp,
    int_to_rgb,
    rgb_to_int,
)

log = logging.getLogger(__name__)

SERVER = "https://openapi.api.govee.com"


class PlatformError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class RateLimited(PlatformError):
    def __init__(self, message: str, retry_after: float | None):
        super().__init__(message, 429)
        self.retry_after = retry_after


def _request_id() -> str:
    return str(uuid.uuid4())


def parse_devices(body: dict) -> list[DeviceInfo]:
    out = []
    for raw in body.get("data", []) or []:
        try:
            out.append(DeviceInfo.parse(raw))
        except Exception as err:  # one bad device must not hide the rest
            log.warning("ignoring device that cannot be parsed: %s", err)
    return out


def parse_state(body: dict) -> DeviceState:
    """Turn a ``/device/state`` payload into a DeviceState."""
    payload = body.get("payload") or {}
    state = DeviceState(source="cloud")
    for cap in payload.get("capabilities", []) or []:
        if not isinstance(cap, dict):
            continue
        instance = str(cap.get("instance", ""))
        value = (cap.get("state") or {}).get("value")
        state.capabilities[instance] = value
        if value in ("", None):
            continue
        try:
            if instance == "online":
                state.online = bool(value)
            elif instance == "powerSwitch":
                state.on = bool(int(value))
            elif instance == "brightness":
                state.brightness = int(value)
            elif instance == "colorRgb":
                state.rgb = int_to_rgb(int(value))
            elif instance == "colorTemperatureK":
                state.kelvin = int(value) or None
        except (TypeError, ValueError):
            log.debug("odd state value for %s: %r", instance, value)
    # Govee reports both colour fields; when a colour temperature is active
    # the RGB value is stale, and vice versa a 0 K means RGB mode.
    if state.kelvin:
        state.rgb = None
    return state


def scenes_from_capabilities(caps: list[Capability], source: str) -> list[Scene]:
    out = []
    for cap in caps:
        if cap.kind not in (DYNAMIC_SCENE, DYNAMIC_SETTING, MODE):
            continue
        src = source
        if cap.instance == "snapshot":
            src = "snapshot"
        elif cap.instance == "diyScene":
            src = "diy"
        for opt in cap.enum_options():
            out.append(Scene(name=opt.name, source=src, kind=cap.kind, instance=cap.instance, value=opt.value))
    return out


# ---------------------------------------------------------------- values


def toggle_value(cap: Capability, on: bool) -> Any:
    value = cap.enum_value("on" if on else "off")
    if value is None:
        value = 1 if on else 0
    return value


def brightness_value(cap: Capability | None, percent: int) -> int:
    lo, hi = (cap.int_range() if cap else None) or (1, 100)
    return clamp(percent, lo, hi)


def kelvin_value(cap: Capability | None, kelvin: int, fallback: tuple[int, int]) -> int:
    lo, hi = (cap.int_range() if cap else None) or fallback
    return clamp(kelvin, lo, hi)


class PlatformClient:
    def __init__(self, api_key: str, base_url: str = SERVER, timeout: float = 15.0, transport: Any = None):
        if not api_key:
            raise ValueError("a Govee API key is required")
        self._key = api_key
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            headers={"Govee-API-Key": api_key, "Content-Type": "application/json"},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, url: str, json_body: dict | None = None, retry: bool = True) -> dict:
        try:
            resp = await self._client.request(method, url, json=json_body)
        except httpx.HTTPError as err:
            raise PlatformError(f"{method} {url}: {err}") from err

        if resp.status_code == 429:
            retry_after = None
            try:
                retry_after = float(resp.headers.get("Retry-After", ""))
            except ValueError:
                pass
            if retry and retry_after is not None and retry_after <= 10:
                log.warning("Govee says too many requests; retrying in %ss", retry_after)
                await asyncio.sleep(retry_after)
                return await self._request(method, url, json_body, retry=False)
            raise RateLimited("Govee Platform API rate limit reached", retry_after)

        try:
            body = resp.json()
        except ValueError:
            body = None

        if resp.status_code >= 400:
            msg = (body or {}).get("msg") or (body or {}).get("message") or resp.reason_phrase
            # Never include the key or the full request in errors
            raise PlatformError(f"{method} {url} failed: HTTP {resp.status_code} {msg}", resp.status_code)
        if not isinstance(body, dict):
            raise PlatformError(f"{method} {url}: response is not JSON")

        # Govee can answer HTTP 200 with an error code in the body
        code = body.get("code", body.get("status", 200))
        if isinstance(code, int) and code != 200:
            msg = body.get("msg") or body.get("message") or ""
            raise PlatformError(f"{method} {url} failed: code {code} {msg}", code)
        return body

    # ------------------------------------------------------------ queries

    async def get_devices(self) -> list[DeviceInfo]:
        return parse_devices(await self._request("GET", "/router/api/v1/user/devices"))

    async def get_devices_raw(self) -> dict:
        return await self._request("GET", "/router/api/v1/user/devices")

    async def get_state_raw(self, sku: str, device: str) -> dict:
        body = {"requestId": _request_id(), "payload": {"sku": sku, "device": device}}
        return await self._request("POST", "/router/api/v1/device/state", body)

    async def get_state(self, sku: str, device: str) -> DeviceState:
        return parse_state(await self.get_state_raw(sku, device))

    async def _scene_caps(self, path: str, sku: str, device: str) -> list[Capability]:
        body = {"requestId": _request_id(), "payload": {"sku": sku, "device": device}}
        try:
            resp = await self._request("POST", path, body)
        except PlatformError as err:
            # 400 means "this model has no scenes of that kind"
            if err.status == 400:
                return []
            raise
        caps = []
        for raw in (resp.get("payload") or {}).get("capabilities", []) or []:
            try:
                caps.append(Capability.parse(raw))
            except ValueError:
                pass
        return caps

    async def get_scenes(self, sku: str, device: str) -> list[Scene]:
        caps = await self._scene_caps("/router/api/v1/device/scenes", sku, device)
        return scenes_from_capabilities(caps, "scene")

    async def get_diy_scenes(self, sku: str, device: str) -> list[Scene]:
        caps = await self._scene_caps("/router/api/v1/device/diy-scenes", sku, device)
        return scenes_from_capabilities(caps, "diy")

    # ------------------------------------------------------------ control

    async def control(self, sku: str, device: str, kind: str, instance: str, value: Any) -> dict:
        body = {
            "requestId": _request_id(),
            "payload": {
                "sku": sku,
                "device": device,
                "capability": {"type": kind, "instance": instance, "value": value},
            },
        }
        resp = await self._request("POST", "/router/api/v1/device/control", body)
        log.info("control %s=%r -> %s", instance, value, resp.get("msg"))
        return resp

    async def control_cap(self, info: DeviceInfo, instance: str, value: Any) -> dict:
        cap = info.capability(instance)
        if cap is None:
            raise PlatformError(f"{info.sku} has no {instance} capability")
        return await self.control(info.sku, info.device, cap.kind, cap.instance, value)

    async def set_toggle(self, info: DeviceInfo, instance: str, on: bool) -> dict:
        cap = info.capability(instance)
        if cap is None:
            raise PlatformError(f"{info.sku} has no {instance} capability")
        return await self.control(info.sku, info.device, cap.kind, cap.instance, toggle_value(cap, on))

    async def set_power(self, info: DeviceInfo, on: bool) -> dict:
        return await self.set_toggle(info, "powerSwitch", on)

    async def set_brightness(self, info: DeviceInfo, percent: int) -> dict:
        return await self.control_cap(info, "brightness", brightness_value(info.capability("brightness"), percent))

    async def set_rgb(self, info: DeviceInfo, rgb: tuple[int, int, int]) -> dict:
        return await self.control_cap(info, "colorRgb", rgb_to_int(rgb))

    async def set_kelvin(self, info: DeviceInfo, kelvin: int, fallback: tuple[int, int]) -> dict:
        cap = info.capability("colorTemperatureK")
        return await self.control_cap(info, "colorTemperatureK", kelvin_value(cap, kelvin, fallback))

    async def set_segment_rgb(self, info: DeviceInfo, segments: list[int], rgb: tuple[int, int, int]) -> dict:
        return await self.control_cap(info, "segmentedColorRgb", {"segment": list(segments), "rgb": rgb_to_int(rgb)})

    async def set_segment_brightness(self, info: DeviceInfo, segments: list[int], percent: int) -> dict:
        lo, hi = info.segment_brightness_range() or (0, 100)
        return await self.control_cap(
            info, "segmentedBrightness", {"segment": list(segments), "brightness": clamp(percent, lo, hi)}
        )

    async def set_scene(self, info: DeviceInfo, scene: Scene) -> dict:
        return await self.control(info.sku, info.device, scene.kind, scene.instance, scene.value)
