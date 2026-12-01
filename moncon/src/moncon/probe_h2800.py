"""Automated H2800 reverse-engineering probes (``moncon probe-h2800``).

Two sub-modes:

1. ``test-lan``:
   Sends candidate LAN UDP ``ptReal`` frames for ``33 36`` (zones), ``33 a3``
   (gradient), ``33 05 15 01`` (segment RGB), and ``33 05 15 02`` (segment
   brightness), and automatically verifies each candidate by polling the bar's
   ``aa 36`` / ``aa 05 15`` / ``aa a5`` state over AWS IoT.

2. ``scan-regs``:
   Sends strictly read-only ``aa <op>`` query frames (``0x00..0x7F``,
   ``0xA0..0xAF``) over AWS IoT ``ptReal`` and records every register that
   responds. Supports ``--diff <baseline.json>`` to immediately spot which
   MCU register changes when you cover the light sensor, toggle Motion Mode,
   or step away from the mmWave radar.
"""

from __future__ import annotations

import asyncio
import base64
import json
import queue
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

from . import DEFAULT_SKU
from .config import Config
from .protocol import ble
from .protocol.lan import LanClient
from .protocol.undoc_api import AccountDevice, AccountSession, GoveeAccountClient, UndocApiError
from .sniff_iot import (
    _publish_pt_real,
    _publish_status_query,
    _write_iot_pem_files,
    annotate_frame,
    decode_op_frames,
    ensure_session,
    find_amazon_root_ca,
)


def parse_h2800_status_frames(op: dict[str, Any] | None) -> dict[str, Any]:
    """Extract decoded zones, gradient, and 17 segments from an IoT status ``op`` dict."""
    decoded = decode_op_frames(op)
    zones: ble.H2800ZonesState | None = None
    gradient: bool | None = None
    segments: dict[int, ble.H2800SegmentEntry] = {}

    for fr in decoded.get("command", []):
        if not fr.get("hex"):
            continue
        raw = base64.b64decode(fr["b64"])
        z = ble.decode_h2800_zones(raw)
        if z is not None:
            zones = z
        g = ble.decode_h2800_gradient(raw)
        if g is not None:
            gradient = g
        segs = ble.decode_h2800_segments_page(raw)
        if segs is not None:
            for s in segs:
                segments[s.index] = s

    return {"zones": zones, "gradient": gradient, "segments": segments}


def diff_registers(
    baseline: dict[str, list[str]],
    current: dict[str, list[str]],
) -> list[dict[str, Any]]:
    """Compare two register maps (``{"0x4b": ["aa 4b ..."]}``) and return differences."""
    all_keys = sorted(set(baseline) | set(current))
    diffs: list[dict[str, Any]] = []
    for k in all_keys:
        old = baseline.get(k, [])
        new = current.get(k, [])
        if old != new:
            diffs.append({"register": k, "before": old, "after": new})
    return diffs


def build_zone_candidates(current: ble.H2800ZonesState) -> list[tuple[str, bytes]]:
    """Candidate ``33 36`` payloads intended to flip ``wall_wash``."""
    target_ww = 0 if current.wall_wash else 1
    amb = 1 if current.ambient else 0
    desk = 1 if current.desk else 0
    return [
        ("33 36 <amb> <ww> <desk>", ble.finish([0x33, 0x36, amb, target_ww, desk])),
        ("33 36 <idx0=1(ww)> <val>", ble.finish([0x33, 0x36, 0x01, target_ww])),
        ("33 36 <idx1=2(ww)> <val>", ble.finish([0x33, 0x36, 0x02, target_ww])),
        ("33 36 01 <amb> <ww> <desk>", ble.finish([0x33, 0x36, 0x01, amb, target_ww, desk])),
        ("33 36 <mask=02> <ww>", ble.finish([0x33, 0x36, 0x02, 0x00, target_ww])),
    ]


def build_gradient_candidates(current: bool) -> list[tuple[str, bytes]]:
    """Candidate ``33 a3`` / ``33 05 15`` payloads intended to flip gradient."""
    target = 0 if current else 1
    return [
        ("33 a3 <val>", ble.finish([0x33, 0xA3, target])),
        ("33 a3 01 <val>", ble.finish([0x33, 0xA3, 0x01, target])),
        ("33 a3 00 <val>", ble.finish([0x33, 0xA3, 0x00, target])),
        ("33 05 15 <val>", ble.finish([0x33, 0x05, 0x15, target])),
        ("33 05 15 03 <val>", ble.finish([0x33, 0x05, 0x15, 0x03, target])),
    ]


def build_segment_rgb_candidates(seg: int, rgb: tuple[int, int, int]) -> list[tuple[str, bytes]]:
    """Candidate ``33 05 15 01`` (and ``33 05 0b``) layouts for painting one segment."""
    r, g, b = rgb
    cands: list[tuple[str, bytes]] = [
        ("33 05 15 01 mask@9 (2B LE, Hexa)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=9, mask_bytes=2)),
        ("33 05 15 01 mask@9 (2B BE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=9, mask_bytes=2, big_endian=True)),
        ("33 05 15 01 mask@9 (3B LE, 17-seg)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=9, mask_bytes=3)),
        ("33 05 15 01 mask@10 (2B LE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=10, mask_bytes=2)),
        ("33 05 15 01 mask@11 (2B LE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=11, mask_bytes=2)),
        ("33 05 15 01 mask@12 (2B LE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=12, mask_bytes=2)),
        ("33 05 15 01 mask@12 (3B LE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=12, mask_bytes=3)),
        ("33 05 15 01 mask@7 (2B LE)", ble.encode_segment_rgb_at_offset([seg], r, g, b, mask_offset=7, mask_bytes=2)),
        ("33 05 15 01 00 r g b 00 00 mask@10", ble.finish([0x33, 0x05, 0x15, 0x01, 0x00, r, g, b, 0x00, 0x00, *((1 << seg).to_bytes(2, "little"))])),
        ("33 05 0b <seg> r g b", ble.finish([0x33, 0x05, 0x0B, seg & 0xFF, r, g, b])),
    ]
    return cands


def build_segment_bri_candidates(seg: int, bri: int) -> list[tuple[str, bytes]]:
    """Candidate ``33 05 15 02`` layouts for setting one segment's brightness."""
    return [
        ("33 05 15 02 mask@5 (2B LE, Hexa)", ble.encode_segment_brightness_at_offset([seg], bri, mask_offset=5, mask_bytes=2)),
        ("33 05 15 02 mask@5 (2B BE)", ble.encode_segment_brightness_at_offset([seg], bri, mask_offset=5, mask_bytes=2, big_endian=True)),
        ("33 05 15 02 mask@5 (3B LE, 17-seg)", ble.encode_segment_brightness_at_offset([seg], bri, mask_offset=5, mask_bytes=3)),
        ("33 05 15 02 mask@6 (2B LE)", ble.encode_segment_brightness_at_offset([seg], bri, mask_offset=6, mask_bytes=2)),
        ("33 05 15 02 mask@7 (2B LE)", ble.encode_segment_brightness_at_offset([seg], bri, mask_offset=7, mask_bytes=2)),
    ]


class _IotHelper:
    """Thin synchronous-callback AWS IoT helper for automated probe sequences."""

    def __init__(self, endpoint: str, cert_path: Path, key_path: Path, ca_path: Path, session: AccountSession, sku: str):
        self._sku = sku.upper()
        self._session = session
        self._connected = threading.Event()
        self._status_evt = threading.Event()
        self._latest_status: dict[str, Any] = {}
        self._rx_frames: list[tuple[int, str, str]] = []  # (op_byte, hex, note)
        self._lock = threading.Lock()

        cid = f"AP/{session.account_id}/{uuid.uuid4().hex}"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, clean_session=True)
        self.client.tls_set(
            ca_certs=str(ca_path),
            certfile=str(cert_path),
            keyfile=str(key_path),
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect(endpoint, 8883, keepalive=90)
        self.client.loop_start()

    def _on_connect(self, client, _ud, _flags, rc, _props):
        if rc == 0:
            client.subscribe(self._session.topic, qos=0)
            self._connected.set()

    def _on_message(self, _client, _ud, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        sku = str(payload.get("sku") or (payload.get("state") or {}).get("sku") or "").upper()
        if sku and sku != self._sku:
            return
        op = payload.get("op")
        cmd = payload.get("cmd")
        if cmd == "status":
            parsed = parse_h2800_status_frames(op)
            with self._lock:
                self._latest_status = parsed
            self._status_evt.set()
        decoded = decode_op_frames(op)
        with self._lock:
            for entries in decoded.values():
                for fr in entries:
                    if fr.get("hex"):
                        raw = base64.b64decode(fr["b64"])
                        if len(raw) >= 2 and raw[0] == 0xAA:
                            self._rx_frames.append((raw[1], fr["hex"], fr["note"]))

    def wait_connected(self, timeout: float = 15.0) -> bool:
        return self._connected.wait(timeout=timeout)

    def poll_status(self, device_topic: str, timeout: float = 4.0) -> dict[str, Any] | None:
        self._status_evt.clear()
        _publish_status_query(self.client, device_topic)
        if not self._status_evt.wait(timeout=timeout):
            return None
        with self._lock:
            return dict(self._latest_status)

    def drain_aa_frames(self) -> list[tuple[int, str, str]]:
        with self._lock:
            items = list(self._rx_frames)
            self._rx_frames.clear()
            return items

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()


async def _connect_iot_target(
    sku: str,
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
) -> tuple[_IotHelper, AccountDevice]:
    api = GoveeAccountClient()
    try:
        session = await ensure_session(api, email=email, password=password, code=code, fresh_login=fresh_login)
        try:
            creds = await api.get_iot_credentials(session)
            devices = await api.get_devices(session)
        except UndocApiError as err:
            if err.status == 401 and not fresh_login:
                AccountSession.clear()
                session = await ensure_session(api, email=email, password=password, code=code, fresh_login=True)
                creds = await api.get_iot_credentials(session)
                devices = await api.get_devices(session)
            else:
                raise
    finally:
        await api.aclose()

    target = next((d for d in devices if d.sku.upper() == sku.upper()), None)
    if not target or not target.topic:
        raise RuntimeError(f"No {sku} with an AWS IoT topic found on your Govee account.")

    cert_path, key_path = _write_iot_pem_files(creds.cert_pem, creds.key_pem)
    helper = _IotHelper(creds.endpoint, cert_path, key_path, find_amazon_root_ca(), session, sku)
    if not helper.wait_connected(timeout=15.0):
        helper.close()
        raise RuntimeError("Timed out connecting to AWS IoT.")
    return helper, target


async def run_test_lan(
    *,
    sku: str = DEFAULT_SKU,
    ip: str = "",
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
    save_path: str = "",
) -> int:
    cfg = Config.load()
    target_ip = ip.strip() or cfg.device_ip.strip()

    lan = LanClient()
    await lan.start()
    try:
        if not target_ip:
            print(f"Discovering {sku} on LAN...")
            found = await lan.discover(timeout=3.5, stop_when=lambda d: d.sku.upper() == sku.upper())
            match = next((d for d in found if d.sku.upper() == sku.upper()), None)
            if not match:
                print(f"! Could not find {sku} on LAN. Pass --ip <addr>.")
                return 1
            target_ip = match.ip
        print(f"Target LAN IP: {target_ip}")

        helper, dev = await _connect_iot_target(sku, email, password, code, fresh_login)
        assert dev.topic is not None
        try:
            init = helper.poll_status(dev.topic)
            if not init or not init.get("zones"):
                print("! Could not read initial H2800 status over AWS IoT.")
                return 1

            results: dict[str, Any] = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "sku": sku,
                "zones_winner": None,
                "gradient_winner": None,
                "segment_rgb_winner": None,
                "segment_rgb_seg8_verified": False,
                "segment_bri_winner": None,
                "attempts": [],
            }

            # ---- 1. Test 33 36 zone toggles ----
            z0: ble.H2800ZonesState = init["zones"]
            print(f"\n[1/4] Testing 33 36 zone toggle (initial: {z0})...")
            for label, frame in build_zone_candidates(z0):
                lan.pt_real(target_ip, ble.to_base64_frames(frame))
                await asyncio.sleep(0.7)
                st = helper.poll_status(dev.topic)
                z1 = st.get("zones") if st else None
                changed = z1 is not None and z1 != z0
                hx = ble.hex_lines(frame)
                print(f"  {'PASS' if changed else 'no-op':<5} {label:<30} | {hx} -> {z1}")
                results["attempts"].append({"group": "zones", "label": label, "hex": hx, "changed": changed, "after": str(z1)})
                if changed:
                    results["zones_winner"] = {"label": label, "hex": hx, "before": str(z0), "after": str(z1)}
                    z0 = z1
                    break

            # ---- 2. Test 33 a3 gradient toggle ----
            g0: bool = bool(init.get("gradient"))
            print(f"\n[2/4] Testing gradient toggle (initial: {g0})...")
            for label, frame in build_gradient_candidates(g0):
                lan.pt_real(target_ip, ble.to_base64_frames(frame))
                await asyncio.sleep(0.7)
                st = helper.poll_status(dev.topic)
                g1 = st.get("gradient") if st else None
                changed = g1 is not None and g1 != g0
                hx = ble.hex_lines(frame)
                print(f"  {'PASS' if changed else 'no-op':<5} {label:<30} | {hx} -> {g1}")
                results["attempts"].append({"group": "gradient", "label": label, "hex": hx, "changed": changed, "after": g1})
                if changed:
                    results["gradient_winner"] = {"label": label, "hex": hx, "before": g0, "after": g1}
                    break

            # ---- 3. Test RGBIC segment RGB (seg 0 -> #123456) ----
            sentinel_rgb = (0x12, 0x34, 0x56)
            print(f"\n[3/4] Testing RGBIC segment 0 RGB -> #{sentinel_rgb[0]:02x}{sentinel_rgb[1]:02x}{sentinel_rgb[2]:02x}...")
            rgb_win_idx: int | None = None
            cands = build_segment_rgb_candidates(0, sentinel_rgb)
            for idx, (label, frame) in enumerate(cands):
                lan.pt_real(target_ip, ble.to_base64_frames(frame))
                await asyncio.sleep(0.7)
                st = helper.poll_status(dev.topic)
                seg0 = (st.get("segments") or {}).get(0) if st else None
                hit = seg0 is not None and seg0.rgb == sentinel_rgb
                hx = ble.hex_lines(frame)
                print(f"  {'PASS' if hit else 'no-op':<5} {label:<34} | {hx} -> {seg0}")
                results["attempts"].append({"group": "seg_rgb", "label": label, "hex": hx, "hit": hit, "seg0": str(seg0)})
                if hit:
                    rgb_win_idx = idx
                    results["segment_rgb_winner"] = {"label": label, "hex": hx}
                    break

            if rgb_win_idx is not None:
                # Verify segment 8 (high byte of bitmask!) using the winning encoder
                s8_rgb = (0x65, 0x43, 0x21)
                s8_label, s8_frame = build_segment_rgb_candidates(8, s8_rgb)[rgb_win_idx]
                lan.pt_real(target_ip, ble.to_base64_frames(s8_frame))
                await asyncio.sleep(0.7)
                st = helper.poll_status(dev.topic)
                seg8 = (st.get("segments") or {}).get(8) if st else None
                ok8 = seg8 is not None and seg8.rgb == s8_rgb
                results["segment_rgb_seg8_verified"] = ok8
                print(f"  Seg 8 check ({s8_label}): {'PASS' if ok8 else 'FAIL'} -> {seg8}")

            # ---- 4. Test RGBIC segment brightness (seg 0 -> 42%) ----
            sentinel_bri = 42
            print(f"\n[4/4] Testing RGBIC segment 0 brightness -> {sentinel_bri}%...")
            for label, frame in build_segment_bri_candidates(0, sentinel_bri):
                lan.pt_real(target_ip, ble.to_base64_frames(frame))
                await asyncio.sleep(0.7)
                st = helper.poll_status(dev.topic)
                seg0 = (st.get("segments") or {}).get(0) if st else None
                hit = seg0 is not None and seg0.brightness == sentinel_bri
                hx = ble.hex_lines(frame)
                print(f"  {'PASS' if hit else 'no-op':<5} {label:<34} | {hx} -> {seg0}")
                results["attempts"].append({"group": "seg_bri", "label": label, "hex": hx, "hit": hit, "seg0": str(seg0)})
                if hit:
                    results["segment_bri_winner"] = {"label": label, "hex": hx}
                    break

            print("\n=== Summary ===")
            print(f"  Zones winner:      {results['zones_winner']}")
            print(f"  Gradient winner:   {results['gradient_winner']}")
            print(f"  Segment RGB:       {results['segment_rgb_winner']} (seg8 ok={results['segment_rgb_seg8_verified']})")
            print(f"  Segment Bri:       {results['segment_bri_winner']}")

            if save_path:
                Path(save_path).write_text(json.dumps(results, indent=2), encoding="utf-8")
                print(f"\nSaved LAN probe results to {save_path}")
        finally:
            helper.close()
    finally:
        lan.close()
    return 0


async def run_scan_regs(
    *,
    sku: str = DEFAULT_SKU,
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
    save_path: str = "",
    diff_path: str = "",
    delay: float = 1.5,
    batch_size: int = 6,
) -> int:
    helper, dev = await _connect_iot_target(sku, email, password, code, fresh_login)
    assert dev.topic is not None
    try:
        helper.drain_aa_frames()
        # First grab default cmd:"status" registers so baseline always includes them
        helper.poll_status(dev.topic, timeout=4.0)
        registers: dict[str, list[str]] = {}
        for rx_op, hx, note in helper.drain_aa_frames():
            key = f"0x{rx_op:02x}"
            if hx not in registers.setdefault(key, []):
                registers[key].append(hx)
                print(f"  [{key}] {hx}   {note} (status)", flush=True)

        opcodes = list(range(0x00, 0x80)) + list(range(0xA0, 0xB0))
        batches = [opcodes[i : i + max(1, batch_size)] for i in range(0, len(opcodes), max(1, batch_size))]
        print(
            f"\nScanning {len(opcodes)} read-only 0xAA registers in {len(batches)} batches "
            f"(batch={batch_size}, delay={delay:.1f}s, ~{len(batches) * delay:.0f}s)..."
        )

        for idx, batch in enumerate(batches):
            _publish_pt_real(helper.client, dev.topic, [f"aa {op:02x}" for op in batch])
            await asyncio.sleep(delay)
            for rx_op, hx, note in helper.drain_aa_frames():
                key = f"0x{rx_op:02x}"
                if hx not in registers.setdefault(key, []):
                    registers[key].append(hx)
                    print(f"  [{key}] {hx}   {note}", flush=True)
            if (idx + 1) % 6 == 0 or idx + 1 == len(batches):
                print(f"  ... batch {idx + 1}/{len(batches)} done ({len(registers)} registers so far)", flush=True)

        await asyncio.sleep(1.5)
        for rx_op, hx, note in helper.drain_aa_frames():
            key = f"0x{rx_op:02x}"
            if hx not in registers.setdefault(key, []):
                registers[key].append(hx)
                print(f"  [{key}] {hx}   {note}", flush=True)

        print(f"\nFound {len(registers)} responding 0xAA register(s).")

        if diff_path:
            base = json.loads(Path(diff_path).read_text(encoding="utf-8"))
            base_regs = base.get("registers", base)
            diffs = diff_registers(base_regs, registers)
            print(f"\n=== Diff vs {diff_path} ({len(diffs)} changed register(s)) ===")
            for d in diffs:
                print(f"  {d['register']}:")
                print(f"    BEFORE: {d['before']}")
                print(f"    AFTER:  {d['after']}")

        if save_path:
            doc = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "sku": sku,
                "registers": dict(sorted(registers.items())),
            }
            Path(save_path).write_text(json.dumps(doc, indent=2), encoding="utf-8")
            print(f"\nSaved register snapshot to {save_path}")
    finally:
        helper.close()
    return 0


def run_test_lan_sync(**kwargs: Any) -> int:
    return asyncio.run(run_test_lan(**kwargs))


def run_scan_regs_sync(**kwargs: Any) -> int:
    return asyncio.run(run_scan_regs(**kwargs))


WATCH_SENSOR_QUERIES: list[str] = [
    "aa 04",
    "aa 0e",
    "aa 41",
    "aa 47 01",
    "aa 48",
    "aa 4b",
]


async def run_watch_sensors(
    *,
    sku: str = DEFAULT_SKU,
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
    save_path: str = "",
    interval: float = 3.0,
) -> int:
    """Poll H2800's sensor/radar/auto-brightness registers over AWS IoT and print only changes."""
    helper, dev = await _connect_iot_target(sku, email, password, code, fresh_login)
    assert dev.topic is not None

    log_file = open(save_path, "a", encoding="utf-8") if save_path else None

    def write_jsonl(obj: dict[str, Any]) -> None:
        if log_file:
            log_file.write(json.dumps(obj) + "\n")
            log_file.flush()

    seen: dict[str, str] = {}
    cmd_queue: queue.Queue[str | None] = queue.Queue()

    def _stdin_reader() -> None:
        try:
            for line in sys.stdin:
                cmd_queue.put(line.strip())
        except Exception:
            pass
        cmd_queue.put(None)

    threading.Thread(target=_stdin_reader, daemon=True).start()

    print(
        f"\nWatching H2800 sensor registers over AWS IoT every {interval:.1f}s "
        f"({', '.join(WATCH_SENSOR_QUERIES)})...\n"
        "Only initial values (SEEN) and byte changes (CHANGE) will print.\n"
        "Controls (type + Enter):  note <text>  |  pt <hex>  |  q\n"
    )

    try:
        last_poll = 0.0
        while True:
            now = time.monotonic()
            if now - last_poll >= max(1.5, interval):
                last_poll = now
                _publish_pt_real(helper.client, dev.topic, WATCH_SENSOR_QUERIES)

            for rx_op, hx, note in helper.drain_aa_frames():
                key = f"0x{rx_op:02x}"
                prev = seen.get(key)
                if prev == hx:
                    continue
                seen[key] = hx
                ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                tag = "CHANGE" if prev is not None else "SEEN  "
                print(f"[{ts[11:23]}] {tag} [{key}] {hx}   {note}", flush=True)
                if prev is not None:
                    print(f"                  (was: {prev})", flush=True)
                write_jsonl(
                    {
                        "ts": ts,
                        "event": "reg",
                        "tag": tag.strip(),
                        "register": key,
                        "hex": hx,
                        "prev": prev,
                        "note": note,
                    }
                )

            try:
                line = cmd_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None or line.lower() in ("q", "quit", "exit"):
                break
            if line.lower().startswith("note "):
                note_text = line[5:].strip()
                ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                print(f"\n=== MARKER: {note_text} ===", flush=True)
                write_jsonl({"ts": ts, "event": "marker", "note": note_text})
            elif line.lower().startswith("pt "):
                try:
                    parts = [p.strip() for p in line[3:].split(";") if p.strip()]
                    _publish_pt_real(helper.client, dev.topic, parts)
                    print(f"-> Sent IoT ptReal: {parts}", flush=True)
                except Exception as err:
                    print(f"! Invalid hex: {err}")
    except KeyboardInterrupt:
        print("\nStopping sensor watch...")
    finally:
        helper.close()
        if log_file:
            log_file.close()
            print(f"Saved sensor watch log to {save_path}")
    return 0


def run_watch_sensors_sync(**kwargs: Any) -> int:
    return asyncio.run(run_watch_sensors(**kwargs))
