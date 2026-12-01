"""Interactive AWS IoT MQTT packet sniffer (``moncon sniff-iot``) & Tap-to-Run dumper.

Subscribes to your Govee account's AWS IoT MQTT topic (mTLS port 8883) and
decodes every incoming status/command message—including raw base64 BLE frames
inside ``op.command`` / ``op.modeValue`` / etc.—into readable hex lines.

Use this while toggling Desk / Ambient / Wall-Washing / Gradient, painting
RGBIC segments, waving in front of the mmWave radar, or covering the ambient
light sensor in the Govee Home app to capture the exact H2800 wire frames.
"""

from __future__ import annotations

import asyncio
import base64
import getpass
import json
import os
import queue
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import certifi
import paho.mqtt.client as mqtt

from . import DEFAULT_SKU
from .config import config_dir
from .probe import redact_id
from .protocol import ble
from .protocol.undoc_api import (
    AccountDevice,
    AccountSession,
    GoveeAccountClient,
    TwoFactorRequired,
    UndocApiError,
    ms_timestamp,
)


def find_amazon_root_ca() -> Path:
    """Locate ``AmazonRootCA1.pem`` in the parent repo, falling back to certifi."""
    candidates = [
        Path(__file__).resolve().parents[3] / "AmazonRootCA1.pem",
        Path.cwd() / "AmazonRootCA1.pem",
        Path.cwd().parent / "AmazonRootCA1.pem",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return Path(certifi.where())


def annotate_frame(raw: bytes) -> str:
    """Short human hint for a decoded 20-byte Govee frame."""
    if not raw:
        return "empty"
    if len(raw) == ble.FRAME_LEN:
        csum = "OK" if ble.frame_valid(raw) else "BAD_CSUM"
    else:
        csum = f"len={len(raw)}"

    b0 = raw[0]
    b1 = raw[1] if len(raw) > 1 else -1
    b2 = raw[2] if len(raw) > 2 else -1

    hint = ""
    if b0 == 0x33:
        if b1 == 0x01:
            hint = f"CMD power={b2}"
        elif b1 == 0x04:
            hint = f"CMD brightness={b2}"
        elif b1 == 0x05:
            hint = f"CMD color/mode sub=0x{b2:02x}"
        elif b1 == 0x30:
            hint = f"CMD element_toggle elem={b2}"
        else:
            hint = f"CMD op=0x{b1:02x}"
    elif b0 == 0xAA:
        zones = ble.decode_h2800_zones(raw)
        grad = ble.decode_h2800_gradient(raw)
        segs = ble.decode_h2800_segments_page(raw)
        if zones is not None:
            hint = (
                f"H2800 zones: ambient={'ON' if zones.ambient else 'OFF'} "
                f"wall_wash={'ON' if zones.wall_wash else 'OFF'} "
                f"desk={'ON' if zones.desk else 'OFF'}"
            )
        elif grad is not None:
            hint = f"H2800 gradient={'ON' if grad else 'OFF'}"
        elif segs is not None:
            desc = " ".join(
                f"s{s.index}:{s.brightness}%#{s.rgb[0]:02x}{s.rgb[1]:02x}{s.rgb[2]:02x}" for s in segs
            )
            hint = f"H2800 segments [{desc}]"
        elif b1 == 0x41:
            hint = f"H2800 cal/mode=0x{b2:02x}"
        elif b1 == 0x47:
            sh, sm = (raw[9], raw[10]) if len(raw) > 10 else (0, 0)
            eh, em = (raw[11], raw[12]) if len(raw) > 12 else (0, 0)
            lvl = raw[15] if len(raw) > 15 else 0
            delay_val = raw[16] if len(raw) > 16 else 0
            hint = f"H2800 radar_cfg sub={b2} en={raw[8]} {sh:02d}:{sm:02d}-{eh:02d}:{em:02d} lvl={lvl} delay={delay_val}"
        elif b1 == 0x48:
            hint = f"H2800 reg_48 val=0x{b2:02x}"
        elif b1 == 0x4B:
            hint = f"H2800 auto_bri b2={b2} b3={raw[3]} b4={raw[4]} b5={raw[5]}"
        elif b1 == 0x01:
            hint = f"STATUS power={b2}"
        elif b1 == 0x04:
            hint = f"STATUS brightness={b2}"
        elif b1 == 0x05:
            hint = f"STATUS color/mode sub=0x{b2:02x}"
        elif b1 == 0x30:
            hint = "STATUS element_state"
        else:
            hint = f"STATUS/NOTIFY op=0x{b1:02x}"
    elif b0 in (0xA3, 0xA4, 0xA5):
        hint = f"MULTI 0x{b0:02x} seq=0x{b1:02x}"

    return f"[{csum}] {hint}".strip()


def decode_op_frames(op: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    """Decode every base64 frame list inside an IoT packet's ``op`` object."""
    decoded: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(op, dict):
        return decoded
    for field_name, entries in op.items():
        if not isinstance(entries, list):
            continue
        out_list = []
        for entry in entries:
            if not isinstance(entry, str):
                continue
            try:
                raw = base64.b64decode(entry, validate=True)
                hex_str = " ".join(f"{b:02x}" for b in raw)
                out_list.append(
                    {
                        "b64": entry,
                        "hex": hex_str,
                        "len": len(raw),
                        "checksum_ok": ble.frame_valid(raw),
                        "note": annotate_frame(raw),
                    }
                )
            except Exception:
                out_list.append({"b64": entry, "hex": None, "note": "non-base64"})
        if out_list:
            decoded[field_name] = out_list
    return decoded


def redact_iot_record(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a redacted, decoded summary of one AWS IoT packet safe to save."""
    state = payload.get("state") if isinstance(payload.get("state"), dict) else {}
    sku = payload.get("sku") or state.get("sku") or ""
    dev = payload.get("device") or state.get("device") or ""
    clean_state = {k: v for k, v in state.items() if k not in ("device", "topic")}
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "sku": str(sku),
        "device": redact_id(str(dev)) if dev else "",
        "cmd": payload.get("cmd"),
        "type": payload.get("type"),
        "pactType": payload.get("pactType"),
        "pactCode": payload.get("pactCode"),
        "state": clean_state,
        "op": decode_op_frames(payload.get("op")),
    }


def redact_device_settings(dev: AccountDevice) -> dict[str, Any]:
    """Show non-secret metadata from ``deviceSettings`` (strips topic, wifi, mac, secretCode)."""
    hidden = {"topic", "wifiName", "wifiMac", "address", "secretCode", "bleName", "device"}
    return {k: v for k, v in dev.settings.items() if k not in hidden}


async def ensure_session(
    client: GoveeAccountClient,
    *,
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
) -> AccountSession:
    if not fresh_login:
        cached = AccountSession.load()
        if cached and not cached.is_expired:
            print("Using cached Govee account session (pass --fresh-login to re-authenticate).")
            return cached

    resolved_email = email.strip() or os.environ.get("GOVEE_EMAIL", "").strip()
    if not resolved_email:
        resolved_email = input("Govee account email: ").strip()
    resolved_pass = password or os.environ.get("GOVEE_PASSWORD", "")
    if not resolved_pass:
        resolved_pass = getpass.getpass("Govee account password: ")
    resolved_code = code.strip() or os.environ.get("GOVEE_2FA_CODE", "").strip()

    try:
        session = await client.login(resolved_email, resolved_pass, code=resolved_code or None)
    except TwoFactorRequired as err:
        print(f"\n! {err}")
        prompt_code = input("Enter the 2FA verification code from your email: ").strip()
        if not prompt_code:
            raise UndocApiError("2FA code is required to complete sign-in") from err
        session = await client.login(resolved_email, resolved_pass, code=prompt_code)

    session.save()
    print(f"Signed in and cached session at {AccountSession.path()}")
    return session


def _write_iot_pem_files(cert_pem: bytes, key_pem: bytes) -> tuple[Path, Path]:
    iot_dir = config_dir() / "iot"
    iot_dir.mkdir(parents=True, exist_ok=True)
    cert_path = iot_dir / "client.crt.pem"
    key_path = iot_dir / "client.key.pem"
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    return cert_path, key_path


def _publish_status_query(mqtt_client: mqtt.Client, device_topic: str) -> None:
    msg = {
        "msg": {
            "cmd": "status",
            "cmdVersion": 2,
            "transaction": f"v_{ms_timestamp()}000",
            "type": 0,
        }
    }
    mqtt_client.publish(device_topic, json.dumps(msg), qos=0)


def _publish_pt_real(mqtt_client: mqtt.Client, device_topic: str, hex_lines: list[str]) -> list[str]:
    frames: list[str] = []
    for line in hex_lines:
        raw = ble.parse_hex(line)
        finished = raw if len(raw) == ble.FRAME_LEN else ble.finish(raw)
        frames.extend(ble.to_base64_frames(finished))
    msg = {
        "msg": {
            "cmd": "ptReal",
            "data": {"command": frames},
            "cmdVersion": 0,
            "transaction": f"v_{ms_timestamp()}000",
            "type": 1,
        }
    }
    mqtt_client.publish(device_topic, json.dumps(msg), qos=0)
    return frames


def _format_record_for_console(rec: dict[str, Any]) -> str:
    lines = [
        f"[{rec['ts'][11:23]}] {rec['sku']} ({rec['device']}) cmd={rec['cmd']} type={rec['type']}"
    ]
    if rec["state"]:
        lines.append(f"  state: {json.dumps(rec['state'], separators=(',', ':'))}")
    for field_name, frames in rec["op"].items():
        for idx, fr in enumerate(frames):
            lines.append(f"  op.{field_name}[{idx}]: {fr['hex']}   {fr['note']}")
    return "\n".join(lines)


async def run_sniff_iot(
    *,
    sku: str = DEFAULT_SKU,
    show_all: bool = False,
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
    save_path: str = "",
    poll_seconds: int = 0,
) -> int:
    api = GoveeAccountClient()
    try:
        session = await ensure_session(api, email=email, password=password, code=code, fresh_login=fresh_login)
        try:
            creds = await api.get_iot_credentials(session)
            devices = await api.get_devices(session)
        except UndocApiError as err:
            if err.status == 401 and not fresh_login:
                print("Cached session was rejected; signing in again...")
                AccountSession.clear()
                session = await ensure_session(api, email=email, password=password, code=code, fresh_login=True)
                creds = await api.get_iot_credentials(session)
                devices = await api.get_devices(session)
            else:
                raise
    finally:
        await api.aclose()

    target: AccountDevice | None = next((d for d in devices if d.sku.upper() == sku.upper()), None)
    if target:
        print(f"\nFound {target.sku} \"{target.name}\" ({redact_id(target.device)})")
        print(f"  has AWS IoT command topic: {bool(target.topic)}")
        non_secret_settings = redact_device_settings(target)
        if non_secret_settings:
            print(f"  deviceSettings (redacted): {json.dumps(non_secret_settings, separators=(',', ':'))}")
        if target.last_data:
            print(f"  lastDeviceData:            {json.dumps(target.last_data, separators=(',', ':'))}")
    else:
        skus = ", ".join(sorted({d.sku for d in devices})) or "none"
        print(f"\n! No device matching SKU {sku} found in account (saw: {skus}).")

    ca_path = find_amazon_root_ca()
    cert_path, key_path = _write_iot_pem_files(creds.cert_pem, creds.key_pem)
    print(f"\nConnecting to AWS IoT {creds.endpoint}:8883 (CA: {ca_path.name})...")

    log_file = open(save_path, "a", encoding="utf-8") if save_path else None

    def write_jsonl(obj: dict[str, Any]) -> None:
        if log_file:
            log_file.write(json.dumps(obj) + "\n")
            log_file.flush()

    if target and log_file:
        write_jsonl(
            {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "event": "session_start",
                "sku": target.sku,
                "device": redact_id(target.device),
                "deviceSettings": redact_device_settings(target),
                "lastDeviceData": target.last_data,
            }
        )

    connected_evt = threading.Event()
    client_id = f"AP/{session.account_id}/{uuid.uuid4().hex}"
    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
    mqtt_client.tls_set(
        ca_certs=str(ca_path),
        certfile=str(cert_path),
        keyfile=str(key_path),
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )

    def on_connect(client, _userdata, _flags, reason_code, _properties):
        if reason_code == 0:
            client.subscribe(session.topic, qos=0)
            connected_evt.set()
            print("Connected to AWS IoT and subscribed to your account topic!")
            if target and target.topic:
                _publish_status_query(client, target.topic)
                print("Sent initial status query to H2800.")
        else:
            print(f"! AWS IoT connect failed: {reason_code}")

    def on_disconnect(_client, _userdata, _flags, reason_code, _properties):
        print(f"! AWS IoT disconnected: {reason_code}")

    def on_message(_client, _userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", "replace"))
        except ValueError:
            print(f"[raw non-JSON] {msg.payload[:200]!r}")
            return
        if not isinstance(payload, dict):
            return
        rec = redact_iot_record(payload)
        if not show_all and rec["sku"] and rec["sku"].upper() != sku.upper():
            return
        print("\n" + _format_record_for_console(rec), flush=True)
        write_jsonl(rec)

    mqtt_client.on_connect = on_connect
    mqtt_client.on_disconnect = on_disconnect
    mqtt_client.on_message = on_message
    mqtt_client.connect(creds.endpoint, 8883, keepalive=90)
    mqtt_client.loop_start()

    print(
        "\nSniffer controls (type + Enter):\n"
        "  s                Send active status query to H2800\n"
        "  note <text>      Insert a timestamped marker (e.g. 'note desk toggle OFF')\n"
        "  pt <hex>         Send raw ptReal frame over IoT (e.g. 'pt aa 30' or 'pt 33 01 01')\n"
        "  q                Quit (or Ctrl+C)\n"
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

    last_poll = time.monotonic()
    try:
        while True:
            try:
                line = cmd_queue.get(timeout=0.5)
            except queue.Empty:
                if poll_seconds > 0 and target and target.topic and connected_evt.is_set():
                    if time.monotonic() - last_poll >= poll_seconds:
                        last_poll = time.monotonic()
                        _publish_status_query(mqtt_client, target.topic)
                continue

            if line is None or line.lower() in ("q", "quit", "exit"):
                break
            if not line:
                continue
            if line.lower() == "s":
                if target and target.topic:
                    _publish_status_query(mqtt_client, target.topic)
                    print("-> Sent status query.")
                else:
                    print("! No target device topic available.")
            elif line.lower().startswith("note "):
                note_text = line[5:].strip()
                marker = {
                    "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "event": "marker",
                    "note": note_text,
                }
                print(f"\n=== MARKER: {note_text} ===", flush=True)
                write_jsonl(marker)
            elif line.lower().startswith("pt "):
                if not (target and target.topic):
                    print("! No target device topic available.")
                    continue
                hex_part = line[3:].strip()
                try:
                    parts = [p.strip() for p in hex_part.split(";") if p.strip()]
                    sent = _publish_pt_real(mqtt_client, target.topic, parts)
                    decoded_sent = [
                        " ".join(f"{b:02x}" for b in base64.b64decode(f)) for f in sent
                    ]
                    print(f"-> Sent IoT ptReal: {decoded_sent}")
                    write_jsonl(
                        {
                            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                            "event": "tx_pt_real",
                            "frames_hex": decoded_sent,
                            "frames_b64": sent,
                        }
                    )
                except Exception as err:
                    print(f"! Invalid hex: {err}")
            else:
                print("Unknown command. Use: s | note <text> | pt <hex> | q")
    except KeyboardInterrupt:
        print("\nStopping sniffer...")
    finally:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
        if log_file:
            log_file.close()
            print(f"Saved redacted IoT capture to {save_path}")

    return 0


async def run_dump_tap_to_run(
    *,
    sku: str = "",
    email: str = "",
    password: str = "",
    code: str = "",
    fresh_login: bool = False,
    save_path: str = "",
) -> int:
    api = GoveeAccountClient()
    try:
        session = await ensure_session(api, email=email, password=password, code=code, fresh_login=fresh_login)
        try:
            items = await api.get_tap_to_run(session)
        except UndocApiError as err:
            if err.status == 401 and not fresh_login:
                AccountSession.clear()
                session = await ensure_session(api, email=email, password=password, code=code, fresh_login=True)
                items = await api.get_tap_to_run(session)
            else:
                raise
    finally:
        await api.aclose()

    out = []
    for item in items:
        matched_rules = []
        for rule in item["rules"]:
            if sku and str(rule.get("sku", "")).upper() != sku.upper():
                continue
            decoded_msgs = []
            for m in rule["msgs"]:
                entry: dict[str, Any] = {"raw": m}
                data = (m.get("msg") or {}).get("data") if isinstance(m, dict) else None
                if isinstance(data, dict) and isinstance(data.get("command"), list):
                    entry["decoded_frames"] = decode_op_frames({"command": data["command"]}).get("command", [])
                decoded_msgs.append(entry)
            matched_rules.append({"sku": rule["sku"], "name": rule["name"], "msgs": decoded_msgs})
        if matched_rules:
            out.append({"group": item["group"], "name": item["name"], "rules": matched_rules})

    if not out:
        print("No matching Tap-to-Run shortcuts found.")
    else:
        for item in out:
            print(f"\n=== Tap-to-Run: {item['group']} / {item['name']} ===")
            for r in item["rules"]:
                print(f"  Device: {r['sku']} ({r['name']})")
                for m in r["msgs"]:
                    if "decoded_frames" in m:
                        for fr in m["decoded_frames"]:
                            print(f"    ptReal: {fr['hex']}   {fr['note']}")
                    else:
                        print(f"    msg: {json.dumps(m['raw'], separators=(',', ':'))}")

    if save_path:
        Path(save_path).write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"\nSaved Tap-to-Run dump to {save_path}")
    return 0


def run_sniff_iot_sync(**kwargs: Any) -> int:
    return asyncio.run(run_sniff_iot(**kwargs))


def run_dump_tap_to_run_sync(**kwargs: Any) -> int:
    return asyncio.run(run_dump_tap_to_run(**kwargs))
