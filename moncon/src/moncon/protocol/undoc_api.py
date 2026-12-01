"""Govee Account ("undocumented") API client, ported from ``src/undoc_api.rs``.

Provides:
* Account sign-in (with interactive 2FA email code support for status 454/455)
* Cached session token in ``%APPDATA%\\moncon\\iot_session.json`` (no password stored)
* AWS IoT PKCS#12 certificate retrieval & PEM extraction
* Account device list (yielding each device's AWS IoT command topic)
* Saved Tap-to-Run ("One-Click") shortcuts dump (raw ``ptReal`` payloads)

Never log passwords, tokens, 2FA codes, IoT private keys, or device topics.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12

from ..config import config_dir
from .scene_library import APP_VERSION, USER_AGENT

log = logging.getLogger(__name__)

LOGIN_URL = "https://app2.govee.com/account/rest/account/v2/login"
VERIFY_URL = "https://app2.govee.com/account/rest/account/v1/verification"
IOT_KEY_URL = "https://app2.govee.com/app/v1/account/iot/key"
DEVICES_URL = "https://app2.govee.com/device/rest/devices/v1/list"
ONE_CLICK_URL = "https://app2.govee.com/bff-app/v1/exec-plat/home"


class UndocApiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TwoFactorRequired(UndocApiError):
    """Govee returned status 454 (2FA required) or 455 (invalid/expired code)."""

    def __init__(self, message: str, status: int, email_requested: bool = False):
        super().__init__(message, status)
        self.email_requested = email_requested


def ms_timestamp() -> str:
    return str(int(time.time() * 1000))


def make_client_id(email: str) -> str:
    """Deterministic client ID matching ``Uuid::new_v5(&NAMESPACE_DNS, email)`` in undoc_api.rs."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, email).hex


@dataclass
class AccountSession:
    email_hash: str
    client_id: str
    account_id: int
    token: str
    topic: str
    expires_at: float

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at - 60

    @staticmethod
    def path() -> Path:
        return config_dir() / "iot_session.json"

    def save(self, path: Path | None = None) -> None:
        path = path or self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path | None = None) -> "AccountSession | None":
        path = path or cls.path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                email_hash=str(raw["email_hash"]),
                client_id=str(raw["client_id"]),
                account_id=int(raw["account_id"]),
                token=str(raw["token"]),
                topic=str(raw["topic"]),
                expires_at=float(raw["expires_at"]),
            )
        except (FileNotFoundError, KeyError, ValueError, OSError):
            return None

    @classmethod
    def clear(cls, path: Path | None = None) -> None:
        path = path or cls.path()
        try:
            path.unlink()
        except FileNotFoundError:
            pass


@dataclass
class IotCredentials:
    endpoint: str
    cert_pem: bytes
    key_pem: bytes


@dataclass
class AccountDevice:
    sku: str
    device: str
    name: str
    topic: str | None = None
    settings: dict[str, Any] = field(default_factory=dict)
    last_data: dict[str, Any] = field(default_factory=dict)


def _parse_embedded_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def extract_p12_pem(p12_b64: str, password: str) -> tuple[bytes, bytes]:
    """Decode base64 PKCS#12 container into ``(cert_pem, key_pem)`` bytes."""
    raw = base64.b64decode(p12_b64)
    pwd = password.encode("utf-8") if password else None
    private_key, cert, _extras = pkcs12.load_key_and_certificates(raw, pwd)
    if private_key is None or cert is None:
        raise UndocApiError("PKCS#12 container did not contain both a certificate and private key")
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def parse_account_devices(body: dict[str, Any]) -> list[AccountDevice]:
    out: list[AccountDevice] = []
    for entry in body.get("devices", []) or []:
        if not isinstance(entry, dict):
            continue
        ext = entry.get("deviceExt") or {}
        settings = _parse_embedded_json(ext.get("deviceSettings"))
        last_data = _parse_embedded_json(ext.get("lastDeviceData"))
        topic = settings.get("topic")
        out.append(
            AccountDevice(
                sku=str(entry.get("sku", "")),
                device=str(entry.get("device", "")),
                name=str(entry.get("deviceName", "")),
                topic=str(topic) if topic else None,
                settings=settings,
                last_data=last_data,
            )
        )
    return out


def parse_one_clicks(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract Tap-to-Run groups & raw IoT messages (without leaking topics)."""
    results: list[dict[str, Any]] = []
    components = ((body.get("data") or {}).get("components")) or []
    for group in components:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name", ""))
        for oc in group.get("oneClicks", []) or []:
            if not isinstance(oc, dict):
                continue
            oc_name = str(oc.get("name", ""))
            rules_out = []
            for rule_item in oc.get("iotRules", []) or []:
                if not isinstance(rule_item, dict):
                    continue
                dev_obj = rule_item.get("deviceObj") or {}
                msgs = []
                for r in rule_item.get("rule", []) or []:
                    if not isinstance(r, dict):
                        continue
                    iot_msg = r.get("iotMsg")
                    if isinstance(iot_msg, str):
                        try:
                            iot_msg = json.loads(iot_msg)
                        except ValueError:
                            pass
                    if iot_msg:
                        msgs.append(iot_msg)
                rules_out.append(
                    {
                        "sku": dev_obj.get("sku", ""),
                        "name": dev_obj.get("name", ""),
                        "msgs": msgs,
                    }
                )
            if rules_out:
                results.append({"group": group_name, "name": oc_name, "rules": rules_out})
    return results


class GoveeAccountClient:
    def __init__(self, *, timeout: float = 30.0, transport: Any = None):
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _headers(client_id: str, token: str | None = None) -> dict[str, str]:
        headers = {
            "appVersion": APP_VERSION,
            "clientId": client_id,
            "clientType": "1",
            "iotVersion": "0",
            "timestamp": ms_timestamp(),
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def request_2fa_code(self, email: str, client_id: str) -> None:
        resp = await self._client.post(
            VERIFY_URL,
            headers=self._headers(client_id),
            json={"type": 8, "email": email},
        )
        if resp.status_code >= 400:
            raise UndocApiError(f"2FA email request failed: HTTP {resp.status_code}", resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            return
        status = body.get("status")
        if isinstance(status, int) and status not in (200, 0):
            raise UndocApiError(f"2FA email request rejected: status={status} {body.get('message', '')}", status)

    async def login(self, email: str, password: str, *, code: str | None = None) -> AccountSession:
        client_id = make_client_id(email)
        email_hash = uuid.uuid5(uuid.NAMESPACE_DNS, email.lower()).hex
        payload: dict[str, Any] = {
            "email": email,
            "password": password,
            "client": client_id,
        }
        clean_code = (code or "").strip()
        if clean_code:
            payload["code"] = clean_code

        resp = await self._client.post(LOGIN_URL, headers=self._headers(client_id), json=payload)
        try:
            body = resp.json()
        except ValueError as err:
            raise UndocApiError(f"Login returned non-JSON (HTTP {resp.status_code})", resp.status_code) from err

        api_status = body.get("status")
        if api_status == 454:
            if not clean_code:
                await self.request_2fa_code(email, client_id)
                raise TwoFactorRequired(
                    "Govee requires 2FA verification; a code has been emailed to your account address.",
                    454,
                    email_requested=True,
                )
            raise TwoFactorRequired("Govee still requires a valid 2FA verification code (status 454).", 454)
        if api_status == 455:
            raise TwoFactorRequired("Govee rejected the 2FA code as invalid or expired (status 455).", 455)

        if resp.status_code >= 400 or (isinstance(api_status, int) and api_status != 200):
            msg = body.get("message") or resp.reason_phrase
            raise UndocApiError(f"Govee login failed (HTTP {resp.status_code}, status={api_status}): {msg}", api_status)

        client_obj = body.get("client") or {}
        try:
            token = str(client_obj["token"])
            topic = str(client_obj["topic"])
            account_id = int(client_obj["accountId"])
            expire_cycle = max(60, int(client_obj.get("tokenExpireCycle") or 43200))
        except (KeyError, TypeError, ValueError) as err:
            raise UndocApiError(f"Unexpected Govee login payload shape: {err}") from err

        return AccountSession(
            email_hash=email_hash,
            client_id=client_id,
            account_id=account_id,
            token=token,
            topic=topic,
            expires_at=time.time() + expire_cycle,
        )

    async def get_iot_credentials(self, session: AccountSession) -> IotCredentials:
        resp = await self._client.get(IOT_KEY_URL, headers=self._headers(session.client_id, session.token))
        if resp.status_code == 401:
            raise UndocApiError("Saved session expired (HTTP 401)", 401)
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") == 401:
            raise UndocApiError("Saved session rejected by Govee (status 401)", 401)
        data = body.get("data") or {}
        endpoint = str(data["endpoint"])
        cert_pem, key_pem = extract_p12_pem(str(data["p12"]), str(data["p12Pass"]))
        return IotCredentials(endpoint=endpoint, cert_pem=cert_pem, key_pem=key_pem)

    async def get_devices(self, session: AccountSession) -> list[AccountDevice]:
        resp = await self._client.post(DEVICES_URL, headers=self._headers(session.client_id, session.token))
        if resp.status_code == 401:
            raise UndocApiError("Saved session expired (HTTP 401)", 401)
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") == 401:
            raise UndocApiError("Saved session rejected by Govee (status 401)", 401)
        return parse_account_devices(body)

    async def get_tap_to_run(self, session: AccountSession) -> list[dict[str, Any]]:
        resp = await self._client.get(ONE_CLICK_URL, headers=self._headers(session.client_id, session.token))
        if resp.status_code == 401:
            raise UndocApiError("Saved session expired (HTTP 401)", 401)
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") == 401:
            raise UndocApiError("Saved session rejected by Govee (status 401)", 401)
        return parse_one_clicks(body)
