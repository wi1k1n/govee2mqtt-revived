"""LAN protocol tests against a fake device on loopback, using spare ports."""

import asyncio
import json
import socket

import pytest

from moncon.protocol.lan import Breaker, LanBindError, LanClient, LanStatus, query_schedule, request


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeDevice(asyncio.DatagramProtocol):
    """Answers scans on one port and commands on another, like a Govee light."""

    def __init__(self, reply_port: int, include_ip: bool = True, drop_status: int = 0):
        self.reply_port = reply_port
        self.include_ip = include_ip
        self.drop_status = drop_status
        self.received: list[dict] = []
        self.transport = None
        self.state = {"onOff": 1, "brightness": 40, "color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 4000}

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        msg = json.loads(data)["msg"]
        self.received.append(msg)
        cmd = msg["cmd"]
        if cmd == "scan":
            payload = {"device": "AA:BB:CC:DD:EE:FF:00:11", "sku": "H2800", "bleVersionHard": "1",
                       "bleVersionSoft": "2", "wifiVersionHard": "3", "wifiVersionSoft": "4"}
            if self.include_ip:
                payload["ip"] = "127.0.0.1"
            self.reply({"cmd": "scan", "data": payload}, addr)
        elif cmd == "devStatus":
            if self.drop_status > 0:
                self.drop_status -= 1
                return
            self.reply({"cmd": "devStatus", "data": self.state}, addr)
        elif cmd == "turn":
            self.state["onOff"] = msg["data"]["value"]

    def reply(self, msg, addr):
        self.transport.sendto(json.dumps({"msg": msg}).encode(), (addr[0], self.reply_port))


@pytest.fixture
async def rig():
    listen, dev_port = free_port(), free_port()
    client = LanClient(listen_port=listen, cmd_port=dev_port, scan_port=dev_port,
                       bind_host="127.0.0.1", query_backoff=0.05)
    await client.start()
    loop = asyncio.get_running_loop()
    transport, device = await loop.create_datagram_endpoint(lambda: FakeDevice(listen), local_addr=("127.0.0.1", dev_port))
    yield client, device
    transport.close()
    client.close()


def test_request_shapes():
    assert json.loads(request("turn", {"value": 1})) == {"msg": {"cmd": "turn", "data": {"value": 1}}}
    assert json.loads(request("devStatus")) == {"msg": {"cmd": "devStatus", "data": {}}}


def test_query_schedule_doubles_and_caps():
    assert query_schedule(5, 0.35) == [0.35, 0.7, 1.4, 2.8, 3.0]
    assert query_schedule(0, 0.0) == [0.01]


def test_status_parse_and_state():
    status = LanStatus.parse({"onOff": 1, "brightness": 50, "color": {"r": 1, "g": 2, "b": 3}, "colorTemInKelvin": 0})
    state = status.to_state()
    assert state.on and state.rgb == (1, 2, 3) and state.kelvin is None
    status = LanStatus.parse({"onOff": 0, "brightness": 50, "color": {}, "colorTemInKelvin": 3000})
    assert status.to_state().kelvin == 3000 and status.to_state().rgb is None


def test_breaker_opens_and_recovers():
    b = Breaker(threshold=2, base_cooldown=60)
    b.failure(now=0)
    assert b.allow(now=1)
    b.failure(now=1)
    assert not b.allow(now=2)
    b.note_packet(now=3)
    assert b.allow(now=3)
    b.success()
    assert b.failures == 0


async def test_scan_ip_and_status(rig):
    client, device = rig
    dev = await client.scan_ip("127.0.0.1", timeout=2)
    assert dev is not None and dev.sku == "H2800" and dev.ip == "127.0.0.1"
    status = await client.query_status("127.0.0.1")
    assert status.brightness == 40 and status.kelvin == 4000


async def test_scan_without_ip_field_uses_sender(rig):
    client, device = rig
    device.include_ip = False
    dev = await client.scan_ip("127.0.0.1", timeout=2)
    assert dev is not None and dev.ip == "127.0.0.1"


async def test_discover_with_unicast_target(rig):
    client, _ = rig
    found = await client.discover(timeout=1.5, addresses=["127.0.0.1"], multicast=False,
                                  stop_when=lambda d: d.sku == "H2800")
    assert [d.sku for d in found] == ["H2800"]


async def test_status_retries_after_a_drop(rig):
    client, device = rig
    device.drop_status = 1
    status = await client.query_status("127.0.0.1")
    assert status.on
    assert sum(1 for m in device.received if m["cmd"] == "devStatus") == 2


async def test_commands_reach_device(rig):
    client, device = rig
    client.turn("127.0.0.1", False)
    client.brightness("127.0.0.1", 150)
    client.color_kelvin("127.0.0.1", 3000)
    client.color_rgb("127.0.0.1", (1, 2, 3))
    client.pt_real("127.0.0.1", ["MwEBAAAAAAAAAAAAAAAAAAAAADM="])
    await asyncio.sleep(0.2)
    cmds = [(m["cmd"], m["data"]) for m in device.received]
    assert ("turn", {"value": 0}) in cmds
    assert ("brightness", {"value": 100}) in cmds
    assert ("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 3000}) in cmds
    assert ("colorwc", {"color": {"r": 1, "g": 2, "b": 3}, "colorTemInKelvin": 0}) in cmds
    assert ("ptReal", {"command": ["MwEBAAAAAAAAAAAAAAAAAAAAADM="]}) in cmds


async def test_port_conflict_raises_bind_error():
    port = free_port()
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind(("127.0.0.1", port))
    try:
        with pytest.raises(LanBindError):
            await LanClient(listen_port=port, bind_host="127.0.0.1").start()
    finally:
        holder.close()
