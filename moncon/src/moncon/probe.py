"""Hardware probe CLI (``moncon probe``).

Queries your Govee H2800 over LAN UDP, Platform API, and Govee's scene
library, prints a readable summary of everything the bar actually supports,
and can write a redacted JSON snapshot for debugging or unit tests.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import DEFAULT_SKU
from .config import Config
from .models import Capability, DeviceInfo, short_type
from .protocol.lan import LanBindError, LanClient, LanTimeout
from .protocol.platform_api import PlatformClient, PlatformError
from .protocol.scene_library import fetch_library


def redact_id(device_id: str) -> str:
    """Keep only the last 5 chars (two octets) of a MAC-like device ID."""
    if len(device_id) <= 5:
        return "XXXX"
    return "XX:XX:XX:XX:XX:XX:" + device_id[-5:]


def redact_probe_report(report: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the probe report with IPs and device IDs scrubbed."""
    out = json.loads(json.dumps(report))
    for dev in out.get("lan_devices", []):
        if "ip" in dev:
            dev["ip"] = "192.0.2.1"
        if "device" in dev:
            dev["device"] = redact_id(str(dev["device"]))
    for dev in out.get("platform_devices", []):
        if "device" in dev:
            dev["device"] = redact_id(str(dev["device"]))
    if isinstance(out.get("platform_state"), dict):
        payload = out["platform_state"].get("payload")
        if isinstance(payload, dict) and "device" in payload:
            payload["device"] = redact_id(str(payload["device"]))
    return out


def format_capability(cap: Capability) -> str:
    kind = short_type(cap.kind)
    detail = ""
    if cap.data_type == "INTEGER":
        rng = cap.int_range()
        unit = (cap.parameters or {}).get("unit", "")
        if rng:
            detail = f"int {rng[0]}..{rng[1]}" + (f" ({unit})" if unit else "")
    elif cap.data_type == "ENUM":
        opts = [f"{o.name}={o.value}" for o in cap.enum_options()]
        if len(opts) > 8:
            detail = f"enum ({len(opts)} options: {', '.join(opts[:6])}, ...)"
        else:
            detail = f"enum [{', '.join(opts)}]"
    elif cap.data_type == "STRUCT":
        fields = [f.get("fieldName", "?") for f in cap.struct_fields()]
        detail = f"struct({', '.join(fields)})"
    return f"  - {kind:<22} {cap.instance:<24} {detail}".rstrip()


async def run_probe(
    *,
    sku: str = DEFAULT_SKU,
    ip: str = "",
    api_key: str = "",
    timeout: float = 4.0,
    broadcast_all: bool = False,
    global_broadcast: bool = False,
    check_library: bool = True,
    save_path: str = "",
) -> int:
    cfg = Config.load()
    resolved_key = api_key.strip() or cfg.api_key()
    target_ip = ip.strip() or cfg.device_ip.strip()

    report: dict[str, Any] = {
        "sku_filter": sku,
        "lan_devices": [],
        "platform_devices": [],
        "platform_state": None,
        "platform_scenes": [],
        "platform_diy_scenes": [],
        "library_scenes_count": 0,
        "library_scenes_sample": [],
    }

    print(f"=== moncon hardware probe (target SKU: {sku}) ===\n")

    # ------------------------------------------------------------------ LAN
    print("[1/3] LAN UDP discovery (ports 4001/4002/4003)...")
    lan = LanClient()
    try:
        await lan.start()
    except LanBindError as err:
        print(f"  ! {err}")
    else:
        try:
            found = []
            if target_ip:
                print(f"  Scanning direct IP {target_ip}...")
                dev = await lan.scan_ip(target_ip, timeout=timeout)
                if dev:
                    found.append(dev)
            if not found:
                addrs = [target_ip] if target_ip else []
                found = await lan.discover(
                    timeout=timeout,
                    addresses=addrs,
                    multicast=True,
                    broadcast_all=broadcast_all,
                    global_broadcast=global_broadcast,
                )

            if not found:
                print("  No Govee LAN devices replied.")
                print("  Tip: Enable 'LAN Control' in the Govee Home app, or retry with --broadcast-all / --ip <addr>.")
            else:
                for dev in found:
                    mark = " <-- MATCH" if dev.sku.upper() == sku.upper() else ""
                    entry: dict[str, Any] = asdict(dev)
                    try:
                        status = await lan.query_status(dev.ip)
                        entry["status"] = asdict(status)
                        st_str = (
                            f"on={status.on} bri={status.brightness}% "
                            f"rgb={status.rgb} kelvin={status.kelvin}K"
                        )
                    except (LanTimeout, OSError) as err:
                        entry["status_error"] = str(err)
                        st_str = f"status error: {err}"
                    report["lan_devices"].append(entry)
                    print(f"  * {dev.sku} @ {dev.ip} ({dev.device}){mark}")
                    print(f"    fw: wifi={dev.wifi_version_soft} ble={dev.ble_version_soft} | {st_str}")
        finally:
            lan.close()

    # ------------------------------------------------------------- Platform
    print("\n[2/3] Govee Platform API (openapi.api.govee.com)...")
    if not resolved_key:
        print("  Skipped (no API key). Pass --api-key <key> or set GOVEE_API_KEY to inspect capabilities.")
    else:
        client = PlatformClient(resolved_key)
        try:
            raw_devices = await client.get_devices_raw()
            devices = [DeviceInfo.parse(d) for d in raw_devices.get("data", []) or []]
            matches = [d for d in devices if d.sku.upper() == sku.upper()]
            shown = matches or devices
            if not matches and devices:
                print(f"  No exact {sku} match; listing all {len(devices)} account devices:")
            elif not devices:
                print("  Account returned 0 devices.")

            for raw_item in raw_devices.get("data", []) or []:
                if not matches or str(raw_item.get("sku", "")).upper() == sku.upper():
                    report["platform_devices"].append(raw_item)

            for dev in shown:
                print(f"  * {dev.sku} \"{dev.name}\" ({dev.device}) type={dev.device_type}")
                print(f"    kelvin={dev.kelvin_range()} brightness={dev.brightness_range()} segments={dev.segments()}")
                for cap in dev.capabilities:
                    print(format_capability(cap))

            target = matches[0] if matches else (devices[0] if len(devices) == 1 else None)
            if target:
                try:
                    raw_state = await client.get_state_raw(target.sku, target.device)
                    report["platform_state"] = raw_state
                    print("\n  Current Platform state:")
                    for c in (raw_state.get("payload") or {}).get("capabilities", []) or []:
                        print(f"    {c.get('instance')}: {(c.get('state') or {}).get('value')!r}")
                except PlatformError as err:
                    print(f"  ! get_state failed: {err}")

                try:
                    scenes = await client.get_scenes(target.sku, target.device)
                    diy = await client.get_diy_scenes(target.sku, target.device)
                    report["platform_scenes"] = [s.name for s in scenes]
                    report["platform_diy_scenes"] = [s.name for s in diy]
                    print(f"  Platform scenes: {len(scenes)} dynamic, {len(diy)} DIY")
                    if scenes:
                        print(f"    sample: {', '.join(s.name for s in scenes[:10])}")
                except PlatformError as err:
                    print(f"  ! scene query failed: {err}")
        except PlatformError as err:
            print(f"  ! Platform API error: {err}")
        finally:
            await client.aclose()

    # -------------------------------------------------------- Scene library
    print(f"\n[3/3] Govee scene library (app2.govee.com, sku={sku})...")
    if not check_library:
        print("  Skipped (--no-library).")
    else:
        try:
            lib_scenes = await fetch_library(sku)
            report["library_scenes_count"] = len(lib_scenes)
            report["library_scenes_sample"] = [
                {"name": s.name, "scene_code": s.scene_code, "has_param": bool(s.scence_param)}
                for s in lib_scenes[:15]
            ]
            print(f"  Found {len(lib_scenes)} library scenes for {sku}.")
            if lib_scenes:
                print(f"    sample: {', '.join(s.name for s in lib_scenes[:10])}")
        except Exception as err:
            print(f"  ! Library fetch failed: {err}")

    if save_path:
        path = Path(save_path)
        redacted = redact_probe_report(report)
        path.write_text(json.dumps(redacted, indent=2), encoding="utf-8")
        print(f"\nSaved redacted probe report to {path}")

    return 0


def run_probe_sync(**kwargs: Any) -> int:
    return asyncio.run(run_probe(**kwargs))
