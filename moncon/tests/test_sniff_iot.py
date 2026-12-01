"""Unit tests for Govee Account API, PKCS#12 extraction, and AWS IoT sniffer decoding."""

import base64
import datetime
import json
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from moncon.protocol import ble
from moncon.protocol.undoc_api import (
    GoveeAccountClient,
    TwoFactorRequired,
    extract_p12_pem,
    make_client_id,
    parse_account_devices,
    parse_one_clicks,
)
from moncon.sniff_iot import (
    annotate_frame,
    decode_op_frames,
    find_amazon_root_ca,
    redact_iot_record,
)

TEST_DATA = Path(__file__).resolve().parents[2] / "test-data"


def test_make_client_id_is_stable_32_hex():
    cid = make_client_id("user@example.com")
    assert len(cid) == 32
    assert cid == make_client_id("user@example.com")


def test_extract_p12_pem_roundtrip():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "moncon-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    p12_bytes = pkcs12.serialize_key_and_certificates(
        b"test", key, cert, None, serialization.BestAvailableEncryption(b"s3cr3t")
    )
    cert_pem, key_pem = extract_p12_pem(base64.b64encode(p12_bytes).decode(), "s3cr3t")
    assert b"BEGIN CERTIFICATE" in cert_pem
    assert b"BEGIN PRIVATE KEY" in key_pem


async def test_login_2fa_454_triggers_verification_and_succeeds_with_code():
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path.endswith("/v2/login"):
            if "code" not in body:
                return httpx.Response(200, json={"status": 454, "message": "2FA required"})
            if body["code"] != "1234":
                return httpx.Response(200, json={"status": 455, "message": "invalid code"})
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "message": "success",
                    "client": {
                        "accountId": 4242,
                        "token": "tok_abc",
                        "topic": "GA/acct_topic",
                        "tokenExpireCycle": 3600,
                    },
                },
            )
        if request.url.path.endswith("/v1/verification"):
            return httpx.Response(200, json={"status": 200, "message": "sent"})
        return httpx.Response(404)

    client = GoveeAccountClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TwoFactorRequired) as exc:
            await client.login("test@example.com", "pw")
        assert exc.value.status == 454
        assert exc.value.email_requested is True
        assert any(p.endswith("/v1/verification") for p, _ in calls)

        with pytest.raises(TwoFactorRequired) as exc2:
            await client.login("test@example.com", "pw", code="9999")
        assert exc2.value.status == 455

        session = await client.login("test@example.com", "pw", code="1234")
        assert session.account_id == 4242
        assert session.token == "tok_abc"
        assert session.topic == "GA/acct_topic"
    finally:
        await client.aclose()


def test_parse_repo_undoc_fixtures():
    devices = parse_account_devices(json.loads((TEST_DATA / "undoc-device-list.json").read_text(encoding="utf-8")))
    assert devices
    assert any(d.topic for d in devices)

    one_clicks = parse_one_clicks(json.loads((TEST_DATA / "undoc-one-click.json").read_text(encoding="utf-8")))
    assert one_clicks


def test_decode_op_frames_and_redaction():
    frame_b64 = ble.to_base64_frames(ble.element_toggle_frame(1, True))[0]
    raw_iot = {
        "sku": "H2800",
        "device": "AA:BB:CC:DD:EE:FF:14:33",
        "cmd": "status",
        "type": 0,
        "state": {"onOff": 1, "brightness": 40, "device": "AA:BB:CC:DD:EE:FF:14:33"},
        "op": {"command": [frame_b64, "not_base64!"]},
    }
    rec = redact_iot_record(raw_iot)
    assert "AA:BB:CC:DD" not in json.dumps(rec)
    assert rec["device"].endswith("14:33")
    assert "device" not in rec["state"]
    assert rec["op"]["command"][0]["checksum_ok"] is True
    assert rec["op"]["command"][0]["hex"].startswith("33 30 01 01")
    assert "element_toggle" in rec["op"]["command"][0]["note"]
    assert rec["op"]["command"][1]["hex"] is None


def test_annotate_and_ca_lookup():
    assert "CMD power=1" in annotate_frame(ble.power_frame(True))
    ca = find_amazon_root_ca()
    assert ca.is_file()
    assert ca.name == "AmazonRootCA1.pem"
