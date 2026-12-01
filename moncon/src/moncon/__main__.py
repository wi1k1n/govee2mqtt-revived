"""Entrypoint for ``moncon`` (GUI + ``moncon probe`` CLI)."""

from __future__ import annotations

import argparse
import logging
import sys

from . import DEFAULT_SKU, __version__


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="moncon", description="Govee H2800 Monitor Light Bar controller")
    parser.add_argument("--version", action="version", version=f"moncon {__version__}")
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging")
    parser.add_argument("--minimized", action="store_true", help="Start hidden in the system tray")

    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("probe", help="Inspect your H2800 over LAN, Platform API, and scene library")
    p.add_argument("--sku", default=DEFAULT_SKU, help=f"Target SKU (default: {DEFAULT_SKU})")
    p.add_argument("--ip", default="", help="Direct LAN IP address of the light bar")
    p.add_argument("--api-key", default="", help="Govee Platform API key (or set GOVEE_API_KEY)")
    p.add_argument("--timeout", type=float, default=4.0, help="LAN discovery timeout in seconds")
    p.add_argument("--broadcast-all", action="store_true", help="Broadcast scan to each local subnet")
    p.add_argument("--global-broadcast", action="store_true", help="Send scan to 255.255.255.255")
    p.add_argument("--no-library", action="store_true", help="Skip fetching Govee's scene library")
    p.add_argument("--save", default="", help="Write a redacted JSON report to this path")

    s = sub.add_parser("sniff-iot", help="Sniff live AWS IoT MQTT status and ptReal op.command frames")
    s.add_argument("--sku", default=DEFAULT_SKU, help=f"Filter by SKU (default: {DEFAULT_SKU})")
    s.add_argument("--all", dest="show_all", action="store_true", help="Show packets from all devices")
    s.add_argument("--email", default="", help="Govee account email (or GOVEE_EMAIL)")
    s.add_argument("--password", default="", help="Govee account password (or GOVEE_PASSWORD)")
    s.add_argument("--code", default="", help="Optional 2FA email code (or GOVEE_2FA_CODE)")
    s.add_argument("--fresh-login", action="store_true", help="Ignore cached session and sign in again")
    s.add_argument("--poll", type=int, default=0, help="Auto-send status query every N seconds (0 = manual)")
    s.add_argument("--save", default="", help="Append redacted capture JSONL to this path")

    t = sub.add_parser("dump-tap-to-run", help="Dump raw ptReal payloads from saved Govee Tap-to-Run shortcuts")
    t.add_argument("--sku", default=DEFAULT_SKU, help=f"Filter by SKU (default: {DEFAULT_SKU}; empty = all)")
    t.add_argument("--email", default="", help="Govee account email (or GOVEE_EMAIL)")
    t.add_argument("--password", default="", help="Govee account password (or GOVEE_PASSWORD)")
    t.add_argument("--code", default="", help="Optional 2FA email code (or GOVEE_2FA_CODE)")
    t.add_argument("--fresh-login", action="store_true", help="Ignore cached session and sign in again")
    t.add_argument("--save", default="", help="Write Tap-to-Run JSON dump to this path")

    h = sub.add_parser("probe-h2800", help="Automated H2800 LAN ptReal verifier and read-only 0xAA register scanner")
    h.add_argument(
        "--mode",
        choices=["test-lan", "scan-regs", "watch-sensors"],
        required=True,
        help="test-lan = verify LAN ptReal frames; scan-regs = read-only 0xAA sweep; watch-sensors = live-poll sensor registers over AWS IoT",
    )
    h.add_argument("--sku", default=DEFAULT_SKU, help=f"Target SKU (default: {DEFAULT_SKU})")
    h.add_argument("--ip", default="", help="Static LAN IP for test-lan mode")
    h.add_argument("--email", default="", help="Govee account email (or GOVEE_EMAIL)")
    h.add_argument("--password", default="", help="Govee account password (or GOVEE_PASSWORD)")
    h.add_argument("--code", default="", help="Optional 2FA email code (or GOVEE_2FA_CODE)")
    h.add_argument("--fresh-login", action="store_true", help="Ignore cached session and sign in again")
    h.add_argument("--diff", default="", help="(scan-regs) Compare against a previously saved register JSON")
    h.add_argument("--delay", type=float, default=1.5, help="(scan-regs) Seconds between batched read queries")
    h.add_argument("--batch-size", type=int, default=6, help="(scan-regs) Registers per ptReal batch")
    h.add_argument("--save", default="", help="Save redacted results to JSON")

    b = sub.add_parser("sniff-ble", help="Passively watch local BLE advertisements (and optionally GATT) for H2800")
    b.add_argument("--sku", default=DEFAULT_SKU, help=f"Target SKU (default: {DEFAULT_SKU})")
    b.add_argument("--all", dest="show_all", action="store_true", help="Show all nearby BLE devices")
    b.add_argument("--duration", type=float, default=20.0, help="Scan duration in seconds")
    b.add_argument("--connect", action="store_true", help="Connect to H2800 over BLE to list GATT services")
    b.add_argument(
        "--gatt-watch",
        action="store_true",
        help="Connect to H2800 over BLE GATT, sweep 0x40..0x6F, and live-watch sensor notifications/changes",
    )
    b.add_argument("--save", default="", help="Save redacted BLE log (.json or .jsonl for --gatt-watch)")
    return parser


def main_gui(minimized: bool = False) -> int:
    from PyQt6.QtWidgets import QApplication

    from .config import Config
    from .ui.main_window import MainWindow
    from .ui.theme import DARK_QSS

    app = QApplication(sys.argv)
    app.setApplicationName("moncon")
    app.setOrganizationName("moncon")
    app.setStyleSheet(DARK_QSS)

    cfg = Config.load()
    app.setQuitOnLastWindowClosed(not cfg.close_to_tray)

    win = MainWindow(cfg)
    if not (minimized or cfg.start_minimized):
        win.show()
    return app.exec()


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if args.command == "probe":
        from .probe import run_probe_sync

        return run_probe_sync(
            sku=args.sku,
            ip=args.ip,
            api_key=args.api_key,
            timeout=args.timeout,
            broadcast_all=args.broadcast_all,
            global_broadcast=args.global_broadcast,
            check_library=not args.no_library,
            save_path=args.save,
        )

    if args.command == "sniff-iot":
        from .sniff_iot import run_sniff_iot_sync

        return run_sniff_iot_sync(
            sku=args.sku,
            show_all=args.show_all,
            email=args.email,
            password=args.password,
            code=args.code,
            fresh_login=args.fresh_login,
            save_path=args.save,
            poll_seconds=args.poll,
        )

    if args.command == "dump-tap-to-run":
        from .sniff_iot import run_dump_tap_to_run_sync

        return run_dump_tap_to_run_sync(
            sku=args.sku,
            email=args.email,
            password=args.password,
            code=args.code,
            fresh_login=args.fresh_login,
            save_path=args.save,
        )

    if args.command == "probe-h2800":
        from .probe_h2800 import run_scan_regs_sync, run_test_lan_sync, run_watch_sensors_sync

        if args.mode == "test-lan":
            return run_test_lan_sync(
                sku=args.sku,
                ip=args.ip,
                email=args.email,
                password=args.password,
                code=args.code,
                fresh_login=args.fresh_login,
                save_path=args.save,
            )
        if args.mode == "watch-sensors":
            return run_watch_sensors_sync(
                sku=args.sku,
                email=args.email,
                password=args.password,
                code=args.code,
                fresh_login=args.fresh_login,
                save_path=args.save,
                interval=max(1.5, args.delay),
            )
        return run_scan_regs_sync(
            sku=args.sku,
            email=args.email,
            password=args.password,
            code=args.code,
            fresh_login=args.fresh_login,
            save_path=args.save,
            diff_path=args.diff,
            delay=args.delay,
            batch_size=args.batch_size,
        )

    if args.command == "sniff-ble":
        from .sniff_ble import run_sniff_ble_sync

        return run_sniff_ble_sync(
            sku=args.sku,
            show_all=args.show_all,
            duration=args.duration,
            connect=args.connect,
            gatt_watch=args.gatt_watch,
            save_path=args.save,
        )

    return main_gui(minimized=args.minimized)


if __name__ == "__main__":
    raise SystemExit(main())
