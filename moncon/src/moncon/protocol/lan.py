"""Govee LAN API client over UDP, ported from ``src/lan_api.rs``.

Protocol (https://app-h5.govee.com/user-manual/wlan-guide):

* scan requests go to UDP 4001, multicast ``239.255.255.250`` or unicast/broadcast
* devices answer to the sender's IP, always on UDP 4002
* control and status requests go to the device on UDP 4003

"LAN Control" has to be switched on for the device in the Govee Home app.
Only one program on a machine can own UDP 4002, so this fails cleanly when
Govee Desktop, govee2mqtt, Home Assistant's Govee LAN integration or
homebridge-govee is already running on the same PC.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..models import DeviceState

log = logging.getLogger(__name__)

SCAN_PORT = 4001
LISTEN_PORT = 4002
CMD_PORT = 4003
MULTICAST = "239.255.255.250"


class LanBindError(RuntimeError):
    pass


class LanTimeout(TimeoutError):
    pass


@dataclass
class LanDevice:
    ip: str
    device: str
    sku: str
    ble_version_hard: str = ""
    ble_version_soft: str = ""
    wifi_version_hard: str = ""
    wifi_version_soft: str = ""

    @staticmethod
    def from_scan(data: dict, sender_ip: str) -> "LanDevice":
        ip = str(data.get("ip") or "")
        # Some newer devices omit "ip" (wez/govee2mqtt#437); use the sender.
        if not ip or ip == "0.0.0.0":
            ip = sender_ip
        elif ip != sender_ip:
            log.warning("scan reply from %s claims ip %s", sender_ip, ip)
        return LanDevice(
            ip=ip,
            device=str(data.get("device", "")),
            sku=str(data.get("sku", "")),
            ble_version_hard=str(data.get("bleVersionHard", "")),
            ble_version_soft=str(data.get("bleVersionSoft", "")),
            wifi_version_hard=str(data.get("wifiVersionHard", "")),
            wifi_version_soft=str(data.get("wifiVersionSoft", "")),
        )


@dataclass
class LanStatus:
    on: bool
    brightness: int
    rgb: tuple[int, int, int]
    kelvin: int

    @staticmethod
    def parse(data: dict) -> "LanStatus":
        on_off = data.get("onOff", 0)
        on = bool(on_off) if not isinstance(on_off, bool) else on_off
        color = data.get("color") or {}
        return LanStatus(
            on=on,
            brightness=int(data.get("brightness", 0) or 0),
            rgb=(int(color.get("r", 0)), int(color.get("g", 0)), int(color.get("b", 0))),
            kelvin=int(data.get("colorTemInKelvin", 0) or 0),
        )

    def to_state(self) -> DeviceState:
        # A kelvin of 0 means the light is in RGB mode
        return DeviceState(
            on=self.on,
            brightness=self.brightness,
            rgb=self.rgb if self.kelvin == 0 else None,
            kelvin=self.kelvin or None,
            source="lan",
        )


def request(cmd: str, data: dict | None = None) -> bytes:
    return json.dumps({"msg": {"cmd": cmd, "data": data if data is not None else {}}}).encode()


def scan_request() -> bytes:
    return request("scan", {"account_topic": "reserve"})


def query_schedule(attempts: int, initial: float, cap: float = 3.0) -> list[float]:
    """Wait after each send: doubling, capped (LanQueryPolicy::schedule)."""
    attempts = max(1, min(100, attempts))
    wait = max(0.01, min(cap, initial))
    out = []
    for _ in range(attempts):
        out.append(wait)
        wait = min(cap, wait * 2)
    return out


@dataclass
class Breaker:
    """Suspends *periodic* polling of a device that keeps timing out.

    A simplified BreakerCore from lan_api.rs: commands and their confirmation
    polls are never blocked, and any packet from the device ends a cooldown.
    """

    threshold: int = 3
    base_cooldown: float = 60.0
    max_cooldown: float = 900.0
    failures: int = 0
    open_until: float = 0.0
    cooldown: float = 0.0

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return self.threshold == 0 or now >= self.open_until

    def success(self) -> None:
        self.failures = 0
        self.open_until = 0.0
        self.cooldown = 0.0

    def note_packet(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.open_until > now:
            self.open_until = now

    def failure(self, now: float | None = None) -> None:
        if self.threshold == 0:
            return
        now = time.monotonic() if now is None else now
        self.failures += 1
        if self.failures >= self.threshold:
            self.cooldown = min(self.max_cooldown, self.cooldown * 2 if self.cooldown else self.base_cooldown)
            self.open_until = now + self.cooldown


def local_broadcast_addresses() -> list[str]:
    """Best-effort per-interface broadcast addresses, assuming /24 networks.

    The standard library cannot read netmasks portably; a /24 guess covers
    almost every home network, and the global broadcast is the fallback.
    """
    out: set[str] = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    for info in infos:
        ip = info[4][0]
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        parts = ip.split(".")
        if len(parts) == 4:
            out.add(".".join(parts[:3] + ["255"]))
    return sorted(out)


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, client: "LanClient"):
        self.client = client

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        self.client._on_packet(data, addr)

    def error_received(self, exc: Exception) -> None:
        # On Windows an ICMP port-unreachable can surface here
        log.debug("LAN socket error: %s", exc)


@dataclass
class LanClient:
    listen_port: int = LISTEN_PORT
    cmd_port: int = CMD_PORT
    scan_port: int = SCAN_PORT
    bind_host: str = "0.0.0.0"
    query_attempts: int = 3
    query_backoff: float = 0.35

    devices: dict[str, LanDevice] = field(default_factory=dict)
    breakers: dict[str, Breaker] = field(default_factory=dict)
    on_device: list[Callable[[LanDevice], None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._transport: asyncio.DatagramTransport | None = None
        self._listeners: dict[str, list[asyncio.Queue]] = {}

    # ---------------------------------------------------------------- setup

    @property
    def started(self) -> bool:
        return self._transport is not None

    async def start(self) -> None:
        if self._transport is not None:
            return
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(self),
                local_addr=(self.bind_host, self.listen_port),
                family=socket.AF_INET,
                allow_broadcast=True,
            )
        except OSError as err:
            raise LanBindError(
                f"Cannot bind UDP port {self.listen_port}, which the Govee LAN API needs. "
                "Another program (Govee Desktop, govee2mqtt, a Home Assistant or homebridge "
                f"Govee integration) probably owns it. ({err})"
            ) from err
        self._transport = transport  # type: ignore[assignment]
        log.info("LAN listener bound to %s:%s", self.bind_host, self.listen_port)

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    # -------------------------------------------------------------- receive

    def _on_packet(self, data: bytes, addr: tuple[str, int]) -> None:
        ip = addr[0]
        try:
            msg = json.loads(data.decode("utf-8", "replace")).get("msg") or {}
            cmd = msg.get("cmd")
            payload = msg.get("data") or {}
        except (ValueError, AttributeError):
            log.debug("ignoring unparseable LAN packet from %s: %r", ip, data[:200])
            return
        log.debug("LAN <- %s %s %s", ip, cmd, payload)

        self.breaker(ip).note_packet()

        if cmd == "scan":
            dev = LanDevice.from_scan(payload, ip)
            self.devices[dev.device] = dev
            # Called for every reply, so repeated scans see known devices too
            for cb in list(self.on_device):
                try:
                    cb(dev)
                except Exception:  # a UI callback must not kill the listener
                    log.exception("on_device callback failed")

        for q in self._listeners.get(ip, []):
            q.put_nowait((cmd, payload))

    def _listen(self, ip: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._listeners.setdefault(ip, []).append(q)
        return q

    def _unlisten(self, ip: str, q: asyncio.Queue) -> None:
        lst = self._listeners.get(ip, [])
        if q in lst:
            lst.remove(q)
        if not lst:
            self._listeners.pop(ip, None)

    def breaker(self, ip: str) -> Breaker:
        return self.breakers.setdefault(ip, Breaker())

    # ----------------------------------------------------------------- send

    def _sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is None:
            raise RuntimeError("LAN client is not started")
        log.debug("LAN -> %s %s", addr, data)
        self._transport.sendto(data, addr)

    def send_scan(
        self,
        addresses: list[str] | None = None,
        multicast: bool = True,
        broadcast_all: bool = False,
        global_broadcast: bool = False,
    ) -> None:
        targets = list(addresses or [])
        if multicast:
            targets.append(MULTICAST)
        if global_broadcast:
            targets.append("255.255.255.255")
        if broadcast_all:
            targets.extend(local_broadcast_addresses())
        data = scan_request()
        for target in dict.fromkeys(targets):
            try:
                self._sendto(data, (target, self.scan_port))
            except OSError as err:
                log.warning("scan to %s failed: %s", target, err)

    async def discover(
        self,
        timeout: float = 3.0,
        addresses: list[str] | None = None,
        multicast: bool = True,
        broadcast_all: bool = False,
        global_broadcast: bool = False,
        stop_when: Callable[[LanDevice], bool] | None = None,
    ) -> list[LanDevice]:
        """Scan repeatedly for ``timeout`` seconds; returns devices seen."""
        seen: dict[str, LanDevice] = {}
        found = asyncio.Event()

        def collect(dev: LanDevice) -> None:
            seen[dev.device] = dev
            if stop_when and stop_when(dev):
                found.set()

        self.on_device.append(collect)
        try:
            deadline = time.monotonic() + timeout
            interval = 0.5
            while True:
                self.send_scan(addresses, multicast, broadcast_all, global_broadcast)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(found.wait(), min(interval, remaining))
                    break
                except asyncio.TimeoutError:
                    pass
                interval = min(2.0, interval * 2)
        finally:
            self.on_device.remove(collect)
        return list(seen.values())

    async def scan_ip(self, ip: str, timeout: float = 3.0) -> LanDevice | None:
        q = self._listen(ip)
        try:
            deadline = time.monotonic() + timeout
            wait = 0.5
            while time.monotonic() < deadline:
                self._sendto(scan_request(), (ip, self.scan_port))
                end = min(deadline, time.monotonic() + wait)
                while (remaining := end - time.monotonic()) > 0:
                    try:
                        cmd, payload = await asyncio.wait_for(q.get(), remaining)
                    except asyncio.TimeoutError:
                        break
                    if cmd == "scan":
                        return LanDevice.from_scan(payload, ip)
                wait = min(2.0, wait * 2)
            return None
        finally:
            self._unlisten(ip, q)

    async def query_status(self, ip: str, respect_breaker: bool = False) -> LanStatus:
        breaker = self.breaker(ip)
        if respect_breaker and not breaker.allow():
            raise LanTimeout(f"circuit breaker open for {ip}: skipping LAN status query")
        q = self._listen(ip)
        try:
            for wait in query_schedule(self.query_attempts, self.query_backoff):
                try:
                    self._sendto(request("devStatus"), (ip, self.cmd_port))
                except OSError:
                    breaker.failure()
                    raise
                end = time.monotonic() + wait
                while (remaining := end - time.monotonic()) > 0:
                    try:
                        cmd, payload = await asyncio.wait_for(q.get(), remaining)
                    except asyncio.TimeoutError:
                        break
                    if cmd == "devStatus":
                        breaker.success()
                        return LanStatus.parse(payload)
            breaker.failure()
            raise LanTimeout(f"timed out waiting for status from {ip}")
        finally:
            self._unlisten(ip, q)

    # ------------------------------------------------------------- commands

    def send_command(self, ip: str, cmd: str, data: dict[str, Any]) -> None:
        self._sendto(request(cmd, data), (ip, self.cmd_port))

    def turn(self, ip: str, on: bool) -> None:
        self.send_command(ip, "turn", {"value": 1 if on else 0})

    def brightness(self, ip: str, percent: int) -> None:
        self.send_command(ip, "brightness", {"value": max(0, min(100, int(percent)))})

    def color_rgb(self, ip: str, rgb: tuple[int, int, int]) -> None:
        r, g, b = rgb
        self.send_command(ip, "colorwc", {"color": {"r": r, "g": g, "b": b}, "colorTemInKelvin": 0})

    def color_kelvin(self, ip: str, kelvin: int) -> None:
        self.send_command(ip, "colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": int(kelvin)})

    def pt_real(self, ip: str, frames: list[str]) -> None:
        self.send_command(ip, "ptReal", {"command": frames})
