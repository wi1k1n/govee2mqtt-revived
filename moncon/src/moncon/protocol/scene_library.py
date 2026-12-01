"""Govee's scene ("light effect") library for a SKU.

Uses the app's unauthenticated ``app2.govee.com/appsku/v1/light-effect-libraries``
endpoint, as ``GoveeUndocumentedApi::get_scenes_for_device`` does in
``src/undoc_api.rs``. Each scene carries a ``sceneCode`` and a base64
``scenceParam`` that can be framed with :func:`moncon.protocol.ble.encode_scene`
and sent over the LAN as ``ptReal``, without the Platform API.

This is an undocumented API: Govee can change or drop it at any time.
"""

from __future__ import annotations

import logging

import httpx

from ..models import DYNAMIC_SCENE, Scene

log = logging.getLogger(__name__)

APP_VERSION = "7.4.10"
USER_AGENT = f"GoveeHome/{APP_VERSION} (com.ihoment.GoVeeSensor; build:8; iOS 26.5.0) Alamofire/5.11.0"
URL = "https://app2.govee.com/appsku/v1/light-effect-libraries"


def parse_library(body: dict) -> list[Scene]:
    out: list[Scene] = []
    for category in ((body.get("data") or {}).get("categories") or []):
        for scene in category.get("scenes", []) or []:
            name = str(scene.get("sceneName", "")).strip()
            effects = scene.get("lightEffects") or []
            # Mirrors lan_api.rs: the first effect with a non-zero code
            for effect in effects:
                code = int(effect.get("sceneCode") or 0)
                if name and code:
                    out.append(
                        Scene(
                            name=name,
                            source="library",
                            kind=DYNAMIC_SCENE,
                            instance="lightScene",
                            value={"paramId": effect.get("scenceParamId"), "id": scene.get("sceneId")},
                            scene_code=code,
                            scence_param=str(effect.get("scenceParam") or ""),
                        )
                    )
                    break
    return out


async def fetch_library(sku: str, timeout: float = 10.0, transport=None) -> list[Scene]:
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        resp = await client.get(URL, params={"sku": sku}, headers={"AppVersion": APP_VERSION, "User-Agent": USER_AGENT})
        resp.raise_for_status()
        return parse_library(resp.json())
