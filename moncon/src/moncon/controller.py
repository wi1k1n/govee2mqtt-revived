"""Core H2800 controller: transport routing, slider coalescing, state merging.

UI-agnostic and pure asyncio so it can be unit tested without Qt and driven
from the background asyncio thread in :mod:`moncon.bridge`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from .config import Config, Preset
from .models import (
    H2800_DEFAULT_KELVIN_RANGE,
    ConnectionStatus,
    DeviceInfo,
    DeviceState,
    Scene,
    clamp,
)
from .protocol import ble
from .protocol.lan import LanBindError, LanClient, LanDevice, LanTimeout
from .protocol.platform_api import PlatformClient, PlatformError, scenes_from_capabilities
from .protocol.scene_library import fetch_library

log = logging.getLogger(__name__)


class Coalescer:
    """Coalesce rapid slider updates so dragging never floods UDP or HTTP.

    Runs the latest scheduled coroutine after a short delay; calling
    ``schedule()`` again replaces any pending unsent call.
    """

    def __init__(self, delay_fn: Callable[[], float]):
        self._delay_fn = delay_fn
        self._tasks: dict[str, asyncio.Task] = {}

    def schedule(self, key: str, coro_factory: Callable[[], Any]) -> None:
        old = self._tasks.get(key)
        if old and not old.done():
            old.cancel()

        async def _runner() -> None:
            try:
                await asyncio.sleep(self._delay_fn())
                await coro_factory()
            except asyncio.CancelledError:
                return

        self._tasks[key] = asyncio.create_task(_runner())

    def cancel_all(self) -> None:
        for t in self._tasks.values():
            if not t.done():
                t.cancel()
        self._tasks.clear()


class LightController:
    """Coordinates LAN UDP, Platform API, and scene library for one Govee bar."""

    def __init__(
        self,
        config: Config,
        *,
        lan: LanClient | None = None,
        platform_factory: Callable[[str], PlatformClient] | None = None,
        library_fetcher: Callable[[str], Any] | None = None,
        lan_debounce: float = 0.075,
        cloud_debounce: float = 0.35,
    ):
        self.config = config
        self._lan = lan if lan is not None else LanClient()
        self._platform_factory = platform_factory or (lambda key: PlatformClient(key))
        self._library_fetcher = library_fetcher or fetch_library
        self._lan_debounce = lan_debounce
        self._cloud_debounce = cloud_debounce

        self._platform: PlatformClient | None = None
        self.lan_device: LanDevice | None = None
        self.device_info: DeviceInfo | None = None
        self.state = DeviceState()
        self.scenes: list[Scene] = []
        self.status = ConnectionStatus()

        self._running = False
        self._poll_task: asyncio.Task | None = None
        self._confirm_task: asyncio.Task | None = None
        self._last_cloud_poll = 0.0
        self._coalescer = Coalescer(self._current_debounce)

        # UI / observer callbacks
        self.on_state: list[Callable[[DeviceState], None]] = []
        self.on_status: list[Callable[[ConnectionStatus], None]] = []
        self.on_device_info: list[Callable[[DeviceInfo | None], None]] = []
        self.on_scenes: list[Callable[[list[Scene]], None]] = []
        self.on_error: list[Callable[[str], None]] = []
        self.on_log: list[Callable[[str], None]] = []

    # ------------------------------------------------------------ helpers

    @property
    def target_ip(self) -> str:
        if self.lan_device and self.lan_device.ip:
            return self.lan_device.ip
        return self.config.device_ip.strip()

    @property
    def lan_ready(self) -> bool:
        return self.config.lan_enabled and self._lan.started and bool(self.target_ip)

    @property
    def cloud_ready(self) -> bool:
        return self.config.cloud_enabled and self._platform is not None and self.device_info is not None

    def kelvin_range(self) -> tuple[int, int]:
        override = self.config.kelvin_override()
        if override:
            return override
        if self.device_info:
            rng = self.device_info.kelvin_range()
            if rng:
                return rng
        return H2800_DEFAULT_KELVIN_RANGE

    def brightness_range(self) -> tuple[int, int]:
        if self.device_info:
            return self.device_info.brightness_range()
        return (1, 100)

    def _current_debounce(self) -> float:
        return self._lan_debounce if self.lan_ready else self._cloud_debounce

    def _emit(self, listeners: list[Callable], arg: Any) -> None:
        for cb in list(listeners):
            try:
                cb(arg)
            except Exception:
                log.exception("controller callback failed")

    def _log(self, msg: str) -> None:
        log.info("%s", msg)
        self._emit(self.on_log, msg)

    def _err(self, msg: str) -> None:
        log.warning("%s", msg)
        self._emit(self.on_error, msg)

    def _emit_status(self) -> None:
        self.status.ip = self.target_ip
        if self.device_info and self.device_info.name:
            self.status.device_name = self.device_info.name
        elif self.lan_device:
            self.status.device_name = f"{self.lan_device.sku} ({self.lan_device.ip})"
        else:
            self.status.device_name = self.config.sku
        self._emit(self.on_status, ConnectionStatus(**self.status.__dict__))

    def _merge_state(self, incoming: DeviceState) -> None:
        if incoming.on is not None:
            self.state.on = incoming.on
        if incoming.brightness is not None:
            self.state.brightness = incoming.brightness
        if incoming.kelvin is not None:
            self.state.kelvin = incoming.kelvin
            self.state.rgb = None
        elif incoming.rgb is not None:
            self.state.rgb = incoming.rgb
            self.state.kelvin = None
        if incoming.online is not None:
            self.state.online = incoming.online
        if incoming.capabilities:
            self.state.capabilities.update(incoming.capabilities)
        if incoming.source:
            self.state.source = incoming.source
        self.state.updated = time.time()
        self._emit(self.on_state, self.state.copy())

    @property
    def _is_h2800(self) -> bool:
        sku = (
            (self.device_info.sku if self.device_info else None)
            or (self.lan_device.sku if self.lan_device else None)
            or self.config.sku
        )
        return sku.upper() == "H2800"

    def _matches_target(self, sku: str, device_id: str) -> bool:
        if self.config.device_id:
            return device_id.lower() == self.config.device_id.lower()
        return sku.upper() == self.config.sku.upper()

    # ---------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._lan.on_device.append(self._on_lan_discovered)

        # 1. Start LAN listener if enabled
        if self.config.lan_enabled:
            self.status.lan = "searching"
            self.status.lan_detail = "Listening on UDP 4002..."
            self._emit_status()
            try:
                await self._lan.start()
            except LanBindError as err:
                self.status.lan = "error"
                self.status.lan_detail = str(err)
                self._err(str(err))
                self._emit_status()
            else:
                await self._discover_lan(timeout=2.5)
        else:
            self.status.lan = "off"
            self.status.lan_detail = "Disabled"
            self._emit_status()

        # 2. Start Platform API client if enabled + API key present
        api_key = self.config.api_key()
        if self.config.cloud_enabled and api_key:
            self._platform = self._platform_factory(api_key)
            await self._discover_cloud()
        elif self.config.cloud_enabled:
            self.status.cloud = "off"
            self.status.cloud_detail = "No API key configured"
            self._emit_status()
        else:
            self.status.cloud = "off"
            self.status.cloud_detail = "Disabled"
            self._emit_status()

        # 3. Load scenes (Platform + optional library)
        await self.refresh_scenes()

        # 4. Initial status poll
        await self.refresh_state(force_cloud=True)

        # 5. Background polling loop
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._running = False
        self._coalescer.cancel_all()
        for t in (self._poll_task, self._confirm_task):
            if t and not t.done():
                t.cancel()
        self._poll_task = None
        self._confirm_task = None
        if self._on_lan_discovered in self._lan.on_device:
            self._lan.on_device.remove(self._on_lan_discovered)
        self._lan.close()
        if self._platform is not None:
            await self._platform.aclose()
            self._platform = None

    async def reconfigure(self, new_config: Config) -> None:
        await self.stop()
        self.config = new_config
        self.lan_device = None
        self.device_info = None
        self.scenes = []
        self.status = ConnectionStatus()
        await self.start()

    # ---------------------------------------------------------- discovery

    def _on_lan_discovered(self, dev: LanDevice) -> None:
        if self._matches_target(dev.sku, dev.device):
            self.lan_device = dev
            self.status.lan = "ok"
            self.status.lan_detail = f"{dev.sku} @ {dev.ip}"
            self._log(f"LAN discovered {dev.sku} at {dev.ip}")
            self._emit_status()

    async def _discover_lan(self, timeout: float = 3.0) -> None:
        if not self._lan.started:
            return
        ip = self.config.device_ip.strip()
        if ip:
            dev = await self._lan.scan_ip(ip, timeout=min(timeout, 2.0))
            if dev:
                self._on_lan_discovered(dev)
                return
            # Even if scan_ip timed out, keep the static IP usable for direct UDP commands
            self.status.lan = "searching"
            self.status.lan_detail = f"Static IP {ip} (no scan reply yet)"
            self._emit_status()
            return

        found = await self._lan.discover(
            timeout=timeout,
            multicast=self.config.lan_multicast,
            broadcast_all=self.config.lan_broadcast_all,
            global_broadcast=self.config.lan_global_broadcast,
            stop_when=lambda d: self._matches_target(d.sku, d.device),
        )
        if not self.lan_device:
            if found:
                skus = ", ".join(sorted({d.sku for d in found}))
                self.status.lan = "searching"
                self.status.lan_detail = f"No {self.config.sku} found (saw: {skus})"
            else:
                self.status.lan = "searching"
                self.status.lan_detail = f"No {self.config.sku} found on LAN"
            self._emit_status()

    async def _discover_cloud(self) -> None:
        if self._platform is None:
            return
        try:
            devices = await self._platform.get_devices()
        except PlatformError as err:
            self.status.cloud = "error"
            self.status.cloud_detail = str(err)
            self._err(f"Platform API discovery failed: {err}")
            self._emit_status()
            return

        match = next((d for d in devices if self._matches_target(d.sku, d.device)), None)
        if match is None:
            skus = ", ".join(sorted({d.sku for d in devices})) or "none"
            self.status.cloud = "error"
            self.status.cloud_detail = f"{self.config.sku} not in account (found: {skus})"
            self._emit(self.on_device_info, None)
            self._emit_status()
            return

        self.device_info = match
        self.status.cloud = "ok"
        self.status.cloud_detail = f"{match.name or match.sku} ({len(match.capabilities)} caps)"
        self._log(f"Platform API matched {match.sku} '{match.name}' ({len(match.capabilities)} capabilities)")
        self._emit(self.on_device_info, match)
        self._emit_status()

    async def refresh_scenes(self) -> None:
        by_key: dict[str, Scene] = {}

        if self.cloud_ready and self._platform and self.device_info:
            for s in scenes_from_capabilities(self.device_info.capabilities, "scene"):
                by_key[s.key] = s
            try:
                for s in await self._platform.get_scenes(self.device_info.sku, self.device_info.device):
                    by_key[s.key] = s
                for s in await self._platform.get_diy_scenes(self.device_info.sku, self.device_info.device):
                    by_key[s.key] = s
            except PlatformError as err:
                self._log(f"Scene fetch warning: {err}")

        if self.config.library_scenes:
            sku = (self.device_info.sku if self.device_info else None) or (
                self.lan_device.sku if self.lan_device else self.config.sku
            )
            try:
                lib = await self._library_fetcher(sku)
                # Merge library ptReal codes into matching Platform scenes, or add standalone
                plat_by_name = {s.name.lower(): s for s in by_key.values() if s.source == "scene"}
                for s in lib:
                    existing = plat_by_name.get(s.name.lower())
                    if existing:
                        existing.scene_code = s.scene_code
                        existing.scence_param = s.scence_param
                    else:
                        by_key[s.key] = s
            except Exception as err:
                log.debug("scene library fetch failed for %s: %s", sku, err)

        self.scenes = sorted(by_key.values(), key=lambda s: (s.source, s.name.lower()))
        self._emit(self.on_scenes, list(self.scenes))

    # ------------------------------------------------------------ polling

    async def refresh_state(self, *, force_cloud: bool = False, respect_breaker: bool = False) -> None:
        if self.lan_ready:
            try:
                st = await self._lan.query_status(self.target_ip, respect_breaker=respect_breaker)
                self.status.lan = "ok"
                self.status.lan_detail = f"{self.config.sku} @ {self.target_ip}"
                self._emit_status()
                self._merge_state(st.to_state())
            except (LanTimeout, OSError) as err:
                log.debug("LAN status poll failed: %s", err)

        now = time.monotonic()
        cloud_due = force_cloud or (now - self._last_cloud_poll >= max(30, self.config.cloud_poll_seconds))
        if self.cloud_ready and self._platform and self.device_info and cloud_due:
            self._last_cloud_poll = now
            try:
                st = await self._platform.get_state(self.device_info.sku, self.device_info.device)
                self.status.cloud = "ok"
                self._emit_status()
                self._merge_state(st)
            except PlatformError as err:
                log.debug("Cloud status poll failed: %s", err)

    def _schedule_lan_confirm(self) -> None:
        if not self.lan_ready:
            return
        if self._confirm_task and not self._confirm_task.done():
            self._confirm_task.cancel()

        async def _confirm() -> None:
            try:
                await asyncio.sleep(0.45)
                await self.refresh_state(force_cloud=False, respect_breaker=False)
            except asyncio.CancelledError:
                return

        self._confirm_task = asyncio.create_task(_confirm())

    async def _poll_loop(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(max(3, self.config.lan_poll_seconds))
                if not self._running:
                    break
                if self.config.lan_enabled and self._lan.started and not self.target_ip:
                    await self._discover_lan(timeout=1.5)
                await self.refresh_state(force_cloud=False, respect_breaker=True)
        except asyncio.CancelledError:
            return

    # ----------------------------------------------------------- commands

    async def _require_transport(self) -> None:
        if not self.lan_ready and not self.cloud_ready:
            raise RuntimeError("No active LAN or Platform API connection to the light bar")

    async def set_power(self, on: bool) -> None:
        await self._require_transport()
        self._merge_state(DeviceState(on=on, source="optimistic"))
        if self.lan_ready:
            self._lan.turn(self.target_ip, on)
            self._schedule_lan_confirm()
            return
        assert self._platform and self.device_info
        await self._platform.set_power(self.device_info, on)

    async def toggle_power(self) -> None:
        await self.set_power(not bool(self.state.on))

    async def set_brightness(self, percent: int) -> None:
        await self._require_transport()
        lo, hi = self.brightness_range()
        value = clamp(percent, lo, hi)
        self._merge_state(DeviceState(on=True, brightness=value, source="optimistic"))
        if self.lan_ready:
            self._lan.brightness(self.target_ip, value)
            self._schedule_lan_confirm()
            return
        assert self._platform and self.device_info
        await self._platform.set_brightness(self.device_info, value)

    def schedule_brightness(self, percent: int) -> None:
        lo, hi = self.brightness_range()
        value = clamp(percent, lo, hi)
        self._merge_state(DeviceState(on=True, brightness=value, source="optimistic"))
        self._coalescer.schedule("brightness", lambda: self._send_brightness(value))

    async def _send_brightness(self, value: int) -> None:
        try:
            await self.set_brightness(value)
        except Exception as err:
            self._err(f"Brightness failed: {err}")

    async def set_kelvin(self, kelvin: int) -> None:
        await self._require_transport()
        lo, hi = self.kelvin_range()
        value = clamp(kelvin, lo, hi)
        self._merge_state(DeviceState(on=True, kelvin=value, source="optimistic"))
        if self.lan_ready:
            self._lan.color_kelvin(self.target_ip, value)
            self._schedule_lan_confirm()
            return
        assert self._platform and self.device_info
        await self._platform.set_kelvin(self.device_info, value, (lo, hi))

    def schedule_kelvin(self, kelvin: int) -> None:
        lo, hi = self.kelvin_range()
        value = clamp(kelvin, lo, hi)
        self._merge_state(DeviceState(on=True, kelvin=value, source="optimistic"))
        self._coalescer.schedule("color", lambda: self._send_kelvin(value))

    async def _send_kelvin(self, value: int) -> None:
        try:
            await self.set_kelvin(value)
        except Exception as err:
            self._err(f"Color temp failed: {err}")

    async def set_rgb(self, rgb: tuple[int, int, int]) -> None:
        await self._require_transport()
        clean = (clamp(rgb[0], 0, 255), clamp(rgb[1], 0, 255), clamp(rgb[2], 0, 255))
        self._merge_state(DeviceState(on=True, rgb=clean, source="optimistic"))
        if self.lan_ready:
            self._lan.color_rgb(self.target_ip, clean)
            self._schedule_lan_confirm()
            return
        assert self._platform and self.device_info
        await self._platform.set_rgb(self.device_info, clean)

    def schedule_rgb(self, rgb: tuple[int, int, int]) -> None:
        clean = (clamp(rgb[0], 0, 255), clamp(rgb[1], 0, 255), clamp(rgb[2], 0, 255))
        self._merge_state(DeviceState(on=True, rgb=clean, source="optimistic"))
        self._coalescer.schedule("color", lambda: self._send_rgb(clean))

    async def _send_rgb(self, rgb: tuple[int, int, int]) -> None:
        try:
            await self.set_rgb(rgb)
        except Exception as err:
            self._err(f"RGB color failed: {err}")

    # -------------------------------------- capabilities, segments, scenes

    async def set_toggle(self, instance: str, on: bool) -> None:
        if self._is_h2800 and self.lan_ready:
            if instance in ble.H2800_ZONE_INDEX:
                frames = ble.to_base64_frames(ble.encode_h2800_zone_toggle(instance, on))
                self._lan.pt_real(self.target_ip, frames)
                self._merge_state(DeviceState(capabilities={instance: 1 if on else 0}, source="lan"))
                return
            if instance == "gradientToggle":
                frames = ble.to_base64_frames(ble.encode_h2800_gradient(on))
                self._lan.pt_real(self.target_ip, frames)
                self._merge_state(DeviceState(capabilities={"gradientToggle": 1 if on else 0}, source="lan"))
                return

        if not self.cloud_ready or not self._platform or not self.device_info:
            raise RuntimeError(f"Platform API is required to control '{instance}'")
        await self._platform.set_toggle(self.device_info, instance, on)
        self._merge_state(DeviceState(capabilities={instance: 1 if on else 0}, source="cloud"))

    async def set_capability(self, instance: str, value: Any) -> None:
        if not self.cloud_ready or not self._platform or not self.device_info:
            raise RuntimeError(f"Platform API is required to control '{instance}'")
        await self._platform.control_cap(self.device_info, instance, value)
        self._merge_state(DeviceState(capabilities={instance: value}, source="cloud"))

    async def set_segment_rgb(self, segments: list[int], rgb: tuple[int, int, int]) -> None:
        if not segments:
            return
        clean = (clamp(rgb[0], 0, 255), clamp(rgb[1], 0, 255), clamp(rgb[2], 0, 255))
        if self._is_h2800 and self.lan_ready and all(ble.segment_fits_local_bitmask(s) for s in segments):
            frames = ble.to_base64_frames(ble.encode_h2800_segment_rgb(segments, *clean))
            self._lan.pt_real(self.target_ip, frames)
            return
        if self.cloud_ready and self._platform and self.device_info and self.device_info.supports("segmentedColorRgb"):
            await self._platform.set_segment_rgb(self.device_info, segments, clean)
            return
        if self.lan_ready and all(ble.segment_fits_local_bitmask(s) for s in segments):
            frames = ble.to_base64_frames(ble.encode_hexa_segment_rgb(segments, *clean))
            self._lan.pt_real(self.target_ip, frames)
            return
        raise RuntimeError("Segment RGB requires LAN (segments 0..15) or Platform API")

    async def set_segment_brightness(self, segments: list[int], percent: int) -> None:
        if not segments:
            return
        pct = clamp(percent, 0, 100)
        if self._is_h2800 and self.lan_ready and all(0 <= s <= 16 for s in segments):
            frames = ble.to_base64_frames(ble.encode_h2800_segment_brightness(segments, pct))
            self._lan.pt_real(self.target_ip, frames)
            return
        if self.cloud_ready and self._platform and self.device_info and self.device_info.supports("segmentedBrightness"):
            await self._platform.set_segment_brightness(self.device_info, segments, pct)
            return
        if self.lan_ready and all(ble.segment_fits_local_bitmask(s) for s in segments):
            frames = ble.to_base64_frames(ble.encode_hexa_segment_brightness(segments, pct))
            self._lan.pt_real(self.target_ip, frames)
            return
        raise RuntimeError("Segment brightness requires LAN (segments 0..16) or Platform API")

    async def activate_scene(self, scene: Scene) -> None:
        sku = (self.device_info.sku if self.device_info else None) or self.config.sku
        can_lan = self.lan_ready and scene.scene_code > 0
        can_cloud = self.cloud_ready and self._platform is not None and self.device_info is not None and scene.value is not None

        if self.config.prefer_lan_scenes and can_lan:
            frames = ble.to_base64_frames(ble.encode_scene(scene.scene_code, scene.scence_param, sku))
            self._lan.pt_real(self.target_ip, frames)
            self._log(f"Activated scene '{scene.name}' over LAN ptReal (code={scene.scene_code})")
            return
        if can_cloud and self._platform and self.device_info:
            await self._platform.set_scene(self.device_info, scene)
            self._log(f"Activated scene '{scene.name}' via Platform API")
            return
        if can_lan:
            frames = ble.to_base64_frames(ble.encode_scene(scene.scene_code, scene.scence_param, sku))
            self._lan.pt_real(self.target_ip, frames)
            self._log(f"Activated scene '{scene.name}' over LAN ptReal (code={scene.scene_code})")
            return
        raise RuntimeError(f"Cannot activate scene '{scene.name}': no compatible transport connected")

    async def send_raw_pt_real_hex(self, hex_payloads: list[str]) -> list[str]:
        """Encode one or more raw hex payloads into 20-byte frames and send via LAN ptReal."""
        if not self.lan_ready:
            raise RuntimeError("LAN connection is required to send raw ptReal frames")
        frames: list[str] = []
        for line in hex_payloads:
            line = line.strip()
            if not line:
                continue
            raw = ble.parse_hex(line)
            finished = raw if len(raw) == ble.FRAME_LEN else ble.finish(raw)
            frames.extend(ble.to_base64_frames(finished))
        if not frames:
            raise ValueError("No hex bytes provided")
        self._lan.pt_real(self.target_ip, frames)
        self._log(f"Sent {len(frames)} ptReal frame(s) to {self.target_ip}")
        return frames

    async def apply_preset(self, preset: Preset) -> None:
        if not preset.on:
            await self.set_power(False)
            return
        await self.set_power(True)
        if preset.brightness is not None:
            await self.set_brightness(preset.brightness)
        if preset.scene:
            match = next((s for s in self.scenes if s.key == preset.scene or s.name == preset.scene), None)
            if match:
                await self.activate_scene(match)
                return
        if preset.kelvin is not None:
            await self.set_kelvin(preset.kelvin)
        elif preset.rgb and len(preset.rgb) == 3:
            await self.set_rgb((preset.rgb[0], preset.rgb[1], preset.rgb[2]))
