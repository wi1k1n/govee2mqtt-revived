"""Local Bluetooth Low Energy (BLE) advertisement & GATT inspector (``moncon sniff-ble``).

Uses ``bleak`` on Windows to:
1. Passively watch Govee H2800 BLE advertisements (``0x8843`` V3 broadcast)
   and highlight any byte change in real time.
2. Connect over GATT (``--connect`` or ``--gatt-watch``) to list services,
   subscribe to ``00010203-0405-0607-0809-0a0b0c0d2b10`` notifications, keep
   the BLE link alive, sweep candidate sensor registers (``0x40..0x6F``), and
   poll ``aa 41`` / ``aa 47 01`` / ``aa 48`` / ``aa 4b`` / ``aa 0e`` while
   logging every unsolicited notification or changed byte.
"""

from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import DEFAULT_SKU
from .probe import redact_id
from .protocol import ble
from .sniff_iot import annotate_frame

GOVEE_WRITE_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
GOVEE_NOTIFY_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

# Sensor/config registers to poll once per second during --gatt-watch
SENSOR_POLL_QUERIES: list[tuple[str, bytes]] = [
    ("0x0e", ble.finish([0xAA, 0x0E])),
    ("0x41", ble.finish([0xAA, 0x41])),
    ("0x47:01", ble.finish([0xAA, 0x47, 0x01])),
    ("0x48", ble.finish([0xAA, 0x48])),
    ("0x4b", ble.finish([0xAA, 0x4B])),
    ("0x4b:01", ble.finish([0xAA, 0x4B, 0x01])),
    ("0x5e", ble.finish([0xAA, 0x5E])),
    ("0x5e:01", ble.finish([0xAA, 0x5E, 0x01])),
]


def format_mfg_data(mfg: dict[int, bytes]) -> dict[str, str]:
    return {f"0x{cid:04x}": data.hex(" ") for cid, data in sorted(mfg.items())}


def matches_govee_name(name: str | None, sku: str) -> bool:
    if not name:
        return False
    up = name.upper()
    return sku.upper() in up or "GOVEE" in up or "IHOMENT" in up or up.startswith("GBK_") or up.startswith("GVH")


def _find_char_uuid(client, suffix: str) -> str | None:
    suffix = suffix.lower()
    for svc in client.services:
        for ch in svc.characteristics:
            if ch.uuid.lower().endswith(suffix):
                return ch.uuid
    return None


async def _run_gatt_watch(
    addr: str,
    name: str,
    records: list[dict[str, Any]],
    save_path: str,
) -> None:
    from bleak import BleakClient

    print(f"\nConnecting to {name} ({redact_id(addr)}) over BLE GATT...")
    async with BleakClient(addr, timeout=15.0) as client:
        gatt_dump = []
        for svc in client.services:
            chars = [{"uuid": ch.uuid, "props": list(ch.properties)} for ch in svc.characteristics]
            gatt_dump.append({"service": svc.uuid, "characteristics": chars})
            print(f"  Service {svc.uuid}:")
            for c in chars:
                print(f"    - {c['uuid']} ({', '.join(c['props'])})")
        records.append({"event": "gatt_services", "name": name, "services": gatt_dump})

        write_uuid = _find_char_uuid(client, "2b11")
        notify_uuid = _find_char_uuid(client, "2b10")
        if not write_uuid or not notify_uuid:
            print("! Standard Govee GATT characteristics (2b10/2b11) not found.")
            return

        seen_by_key: dict[str, str] = {}
        log_file = open(save_path, "a", encoding="utf-8") if save_path and save_path.endswith(".jsonl") else None

        def record(obj: dict[str, Any]) -> None:
            records.append(obj)
            if log_file:
                log_file.write(json.dumps(obj) + "\n")
                log_file.flush()

        def on_notify(_sender, data: bytearray) -> None:
            raw = bytes(data)
            hx = " ".join(f"{b:02x}" for b in raw)
            key = (
                f"{raw[0]:02x}:{raw[1]:02x}:{raw[2]:02x}"
                if len(raw) >= 3 and raw[1] in (0xA5, 0x47, 0x05)
                else (f"{raw[0]:02x}:{raw[1]:02x}" if len(raw) >= 2 else "short")
            )
            prev = seen_by_key.get(key)
            if prev == hx:
                return
            seen_by_key[key] = hx
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            tag = "CHANGE" if prev is not None else "NOTIFY"
            note = annotate_frame(raw)
            print(f"[{ts[11:23]}] {tag} {hx}   {note}", flush=True)
            record({"ts": ts, "event": "gatt_notify", "tag": tag, "hex": hx, "note": note})

        await client.start_notify(notify_uuid, on_notify)
        print(
            "\nSubscribed to BLE GATT notifications!\n"
            "Running initial 0x40..0x6F read-only register sweep over BLE (fast, local)..."
        )

        # Initial fast local sweep over BLE (0x40..0x6F covers radar/ambient/sensor range)
        for op in range(0x40, 0x70):
            await client.write_gatt_char(write_uuid, ble.finish([0xAA, op]), response=False)
            await asyncio.sleep(0.06)
        await asyncio.sleep(0.5)

        print(
            "\nLive BLE GATT watch active (polling sensor registers every 1.5s + listening for pushes).\n"
            "Controls (type + Enter):\n"
            "  note <text>   Insert timestamped marker (e.g. 'note flashlight ON' or 'note radar away')\n"
            "  tx <hex>      Write raw 20-byte frame over BLE (e.g. 'tx aa 4b 01')\n"
            "  q             Quit\n"
        )

        cmd_queue: queue.Queue[str | None] = queue.Queue()

        def _stdin_reader() -> None:
            try:
                for line in sys.stdin:
                    cmd_queue.put(line.strip())
            except Exception:
                pass
            cmd_queue.put(None)

        threading.Thread(target=_stdin_reader, daemon=True).start()

        try:
            while True:
                if not client.is_connected:
                    print(
                        "\n! H2800 closed the BLE GATT connection (devices with supportEnc=true "
                        "drop unauthenticated plaintext BLE writes after ~10s)."
                    )
                    return
                # Keepalive + poll sensor registers
                await client.write_gatt_char(write_uuid, ble.finish([0xAA, 0x01]), response=False)
                for _label, qframe in SENSOR_POLL_QUERIES:
                    await client.write_gatt_char(write_uuid, qframe, response=False)
                    await asyncio.sleep(0.05)

                # Drain stdin for ~1.1s between polls
                for _ in range(11):
                    try:
                        line = cmd_queue.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.1)
                        continue
                    if line is None or line.lower() in ("q", "quit", "exit"):
                        return
                    if line.lower().startswith("note "):
                        note_text = line[5:].strip()
                        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                        print(f"\n=== MARKER: {note_text} ===", flush=True)
                        record({"ts": ts, "event": "marker", "note": note_text})
                    elif line.lower().startswith("tx "):
                        try:
                            raw = ble.parse_hex(line[3:].strip())
                            frame = raw if len(raw) == ble.FRAME_LEN else ble.finish(raw)
                            await client.write_gatt_char(write_uuid, frame, response=False)
                            print(f"-> BLE tx: {ble.hex_lines(frame)}", flush=True)
                        except Exception as err:
                            print(f"! Invalid hex: {err}")
        except KeyboardInterrupt:
            print("\nStopping BLE GATT watch...")
        except Exception as err:
            print(
                f"\n! BLE GATT disconnected ({err}). H2800 reports supportEnc=true, so plaintext "
                "BLE GATT writes require Govee's encrypted e7 handshake; use "
                "`moncon probe-h2800 --mode watch-sensors` over AWS IoT instead."
            )
        finally:
            try:
                if client.is_connected:
                    await client.stop_notify(notify_uuid)
            except Exception:
                pass
            if log_file:
                log_file.close()


async def run_sniff_ble(
    *,
    sku: str = DEFAULT_SKU,
    show_all: bool = False,
    duration: float = 20.0,
    connect: bool = False,
    gatt_watch: bool = False,
    save_path: str = "",
) -> int:
    from bleak import BleakClient, BleakScanner

    scan_secs = min(duration, 8.0) if gatt_watch else duration
    print(f"Scanning BLE advertisements for {scan_secs:.0f}s (target: {sku}{', showing all' if show_all else ''})...")
    if not gatt_watch:
        print("Tip: Turn phone Bluetooth OFF so the H2800 advertises freely.\n")

    last_mfg: dict[str, dict[str, str]] = {}
    matched_addr: str | None = None
    matched_name: str = ""
    records: list[dict[str, Any]] = []
    found_evt = asyncio.Event()

    def on_detect(device, adv) -> None:
        nonlocal matched_addr, matched_name
        name = adv.local_name or device.name or ""
        is_target = sku.upper() in name.upper()
        if not show_all and not matches_govee_name(name, sku):
            return

        mfg = format_mfg_data(adv.manufacturer_data or {})
        svc = {str(u): data.hex(" ") for u, data in (adv.service_data or {}).items()}
        addr = str(device.address)
        if is_target and matched_addr is None:
            matched_addr = addr
            matched_name = name
            if gatt_watch:
                found_evt.set()

        prev = last_mfg.get(addr)
        if prev != mfg:
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            tag = "CHANGE" if prev is not None else "SEEN  "
            print(f"[{ts[11:23]}] {tag} {name or '<unnamed>'} ({redact_id(addr)}) rssi={adv.rssi}")
            if mfg:
                print(f"  mfg: {json.dumps(mfg)}")
            if svc:
                print(f"  svc: {json.dumps(svc)}")
            last_mfg[addr] = mfg
            records.append(
                {
                    "ts": ts,
                    "event": "ble_adv",
                    "name": name,
                    "address": redact_id(addr),
                    "rssi": adv.rssi,
                    "mfg": mfg,
                    "service_data": svc,
                    "service_uuids": list(adv.service_uuids or []),
                }
            )

    scanner = BleakScanner(detection_callback=on_detect)
    await scanner.start()
    try:
        if gatt_watch:
            try:
                await asyncio.wait_for(found_evt.wait(), timeout=scan_secs)
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(scan_secs)
    finally:
        await scanner.stop()

    print(f"\nBLE scan finished. Observed {len(last_mfg)} matching device(s), {len(records)} advertisement change(s).")

    if gatt_watch:
        if not matched_addr:
            print(f"! Could not find '{sku}' over BLE. Make sure phone Bluetooth is OFF so the H2800 advertises.")
            return 1
        await _run_gatt_watch(matched_addr, matched_name, records, save_path)
    elif connect:
        if not matched_addr:
            print(f"! No device with '{sku}' in its BLE name was seen; cannot inspect GATT.")
        else:
            print(f"\nConnecting to {matched_name} ({redact_id(matched_addr)}) to inspect GATT services...")
            try:
                async with BleakClient(matched_addr, timeout=15.0) as client:
                    gatt_dump = []
                    for svc in client.services:
                        chars = [{"uuid": ch.uuid, "props": list(ch.properties)} for ch in svc.characteristics]
                        gatt_dump.append({"service": svc.uuid, "characteristics": chars})
                        print(f"  Service {svc.uuid}:")
                        for c in chars:
                            print(f"    - {c['uuid']} ({', '.join(c['props'])})")
                    records.append({"event": "gatt_services", "name": matched_name, "services": gatt_dump})
            except Exception as err:
                print(f"! GATT connect failed: {err}")

    if save_path and not (gatt_watch and save_path.endswith(".jsonl")):
        Path(save_path).write_text(json.dumps(records, indent=2), encoding="utf-8")
        print(f"\nSaved redacted BLE capture to {save_path}")

    return 0


def run_sniff_ble_sync(**kwargs: Any) -> int:
    return asyncio.run(run_sniff_ble(**kwargs))
