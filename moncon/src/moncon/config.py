"""Persistent settings in ``%APPDATA%\\moncon\\config.json``.

The Govee API key is a secret: it goes to the OS credential store (Windows
Credential Manager) through ``keyring`` when available, and only falls back
to the user-only config file outside the repository if it is not. The
``GOVEE_API_KEY`` environment variable overrides both.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import DEFAULT_SKU

log = logging.getLogger(__name__)

KEYRING_SERVICE = "moncon"
KEYRING_USER = "govee-api-key"


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "moncon"


@dataclass
class Preset:
    name: str
    on: bool = True
    brightness: int | None = None
    kelvin: int | None = None
    rgb: list[int] | None = None
    scene: str | None = None  # Scene.key

    @staticmethod
    def from_dict(raw: dict) -> "Preset":
        return Preset(
            name=str(raw.get("name", "Preset")),
            on=bool(raw.get("on", True)),
            brightness=raw.get("brightness"),
            kelvin=raw.get("kelvin"),
            rgb=list(raw["rgb"]) if raw.get("rgb") else None,
            scene=raw.get("scene"),
        )


DEFAULT_PRESETS = [
    Preset("Focus", brightness=80, kelvin=5000),
    Preset("Warm", brightness=60, kelvin=3000),
    Preset("Dim", brightness=15, kelvin=2700),
    Preset("Off", on=False),
]


@dataclass
class Config:
    sku: str = DEFAULT_SKU
    device_id: str = ""  # Govee device id (MAC-like); empty = first matching sku
    device_ip: str = ""  # static IP for LAN; empty = discover
    lan_enabled: bool = True
    lan_multicast: bool = True
    lan_broadcast_all: bool = False
    lan_global_broadcast: bool = False
    cloud_enabled: bool = True
    library_scenes: bool = True  # fetch Govee's scene library for LAN scenes
    prefer_lan_scenes: bool = False  # experimental: play library scenes over LAN
    lan_poll_seconds: int = 10
    cloud_poll_seconds: int = 120
    close_to_tray: bool = True
    start_minimized: bool = False
    kelvin_min: int = 0  # 0 = use the device's declared range
    kelvin_max: int = 0
    presets: list[Preset] = field(default_factory=lambda: [Preset(**asdict(p)) for p in DEFAULT_PRESETS])
    favorite_scenes: list[str] = field(default_factory=list)
    window_geometry: str = ""
    # Only used when keyring is unavailable
    api_key_fallback: str = ""

    # ------------------------------------------------------------------ io

    @staticmethod
    def path() -> Path:
        return config_dir() / "config.json"

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or cls.path()
        cfg = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cfg
        except (OSError, ValueError) as err:
            log.error("cannot read %s, using defaults: %s", path, err)
            return cfg
        for key, value in raw.items():
            if key == "presets" and isinstance(value, list):
                cfg.presets = [Preset.from_dict(p) for p in value if isinstance(p, dict)]
            elif hasattr(cfg, key):
                setattr(cfg, key, value)
        return cfg

    def save(self, path: Path | None = None) -> None:
        path = path or self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)

    # -------------------------------------------------------------- secrets

    def api_key(self) -> str:
        env = os.environ.get("GOVEE_API_KEY", "").strip()
        if env:
            return env
        try:
            import keyring

            value = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
            if value:
                return value
        except Exception as err:  # no backend, locked store, ...
            log.debug("keyring unavailable: %s", err)
        return self.api_key_fallback

    def set_api_key(self, key: str) -> str:
        """Store the key; returns where it went ("keyring" or "config")."""
        key = key.strip()
        try:
            import keyring

            if key:
                keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
            else:
                try:
                    keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
                except Exception:
                    pass
            self.api_key_fallback = ""
            return "keyring"
        except Exception as err:
            log.warning("keyring unavailable, storing API key in config file: %s", err)
            self.api_key_fallback = key
            return "config"

    def kelvin_override(self) -> tuple[int, int] | None:
        if self.kelvin_min and self.kelvin_max and self.kelvin_min < self.kelvin_max:
            return int(self.kelvin_min), int(self.kelvin_max)
        return None

    def to_public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("api_key_fallback", None)
        return data
