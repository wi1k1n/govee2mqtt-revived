"""BLE-format frame codec, carried over the LAN or IoT as ``ptReal`` commands.

Ported from ``src/ble.rs`` in govee2mqtt-revived. Every frame is 20 bytes:
up to 19 payload bytes, zero padded, followed by an XOR checksum of the
payload. ``ptReal`` carries one base64 string per 20-byte frame.

None of this is specific to the H2800, and nothing here is H2800-verified
unless it says so: use ``moncon probe`` and the raw frame tools to confirm a
frame on hardware before relying on it.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

FRAME_LEN = 20
PAYLOAD_LEN = FRAME_LEN - 1


def checksum(data: bytes | bytearray | list[int]) -> int:
    value = 0
    for b in data:
        value ^= b
    return value


def finish(data: bytes | bytearray | list[int]) -> bytes:
    """Pad to 19 bytes and append the XOR checksum (``finish()`` in ble.rs).

    Like the Rust version, the checksum is computed over the unpadded bytes;
    zero padding does not change an XOR anyway.
    """
    data = bytes(data)
    if len(data) > PAYLOAD_LEN:
        raise ValueError(f"frame payload is {len(data)} bytes, max {PAYLOAD_LEN}")
    return data.ljust(PAYLOAD_LEN, b"\x00") + bytes([checksum(data)])


def to_base64_frames(data: bytes) -> list[str]:
    """Split already-finished frames into the base64 list ``ptReal`` wants."""
    return [base64.b64encode(data[i : i + FRAME_LEN]).decode("ascii") for i in range(0, len(data), FRAME_LEN)]


def from_base64_frames(frames: list[str]) -> list[bytes]:
    return [base64.b64decode(f) for f in frames]


def hex_lines(data: bytes) -> str:
    """Format bytes as one line of hex per 20-byte frame (matches the Rust snapshots)."""
    return "\n".join(" ".join(f"{b:02x}" for b in data[i : i + FRAME_LEN]) for i in range(0, len(data), FRAME_LEN))


def parse_hex(text: str) -> bytes:
    """Parse user-entered hex such as ``33 01 01`` or ``330101``."""
    cleaned = text.replace(",", " ").replace("0x", " ").split()
    joined = "".join(cleaned)
    if len(joined) % 2:
        raise ValueError("hex string has an odd number of digits")
    return bytes.fromhex(joined)


def frame_valid(frame: bytes) -> bool:
    return len(frame) == FRAME_LEN and checksum(frame[:PAYLOAD_LEN]) == frame[PAYLOAD_LEN]


# --------------------------------------------------------------------------
# Simple frames
# --------------------------------------------------------------------------


def power_frame(on: bool) -> bytes:
    """``33 01 <on>``: registered for every light in ble.rs (``SetDevicePower``)."""
    return finish([0x33, 0x01, 1 if on else 0])


def element_toggle_frame(element: int, on: bool) -> bytes:
    """``33 30 <element> <on>``: H1270 main/halo toggle in ble.rs.

    Listed as a lead for the H2800's separate light elements, NOT verified on
    it. The H1270 reports its element state as ``aa 30 <main> <background>``.
    """
    return finish([0x33, 0x30, element & 0xFF, 1 if on else 0])


# --------------------------------------------------------------------------
# H2800 decoded status frames (confirmed from live AWS IoT capture)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class H2800ZonesState:
    """Decoded ``aa 36 <ambient> <wall_wash> <desk>`` status frame."""

    ambient: bool
    wall_wash: bool
    desk: bool


@dataclass(frozen=True)
class H2800SegmentEntry:
    """One 4-byte segment record inside ``aa a5 <page 1..5>``."""

    index: int
    brightness: int
    rgb: tuple[int, int, int]


def decode_h2800_zones(frame: bytes) -> H2800ZonesState | None:
    """Decode H2800 ``aa 36 <ambient> <wall_wash> <desk>`` status frame."""
    if len(frame) != FRAME_LEN or frame[0] != 0xAA or frame[1] != 0x36:
        return None
    return H2800ZonesState(
        ambient=bool(frame[2]),
        wall_wash=bool(frame[3]),
        desk=bool(frame[4]),
    )


def decode_h2800_gradient(frame: bytes) -> bool | None:
    """Decode H2800 ``aa 05 15 <gradient>`` status frame."""
    if len(frame) != FRAME_LEN or frame[0] != 0xAA or frame[1] != 0x05 or frame[2] != 0x15:
        return None
    return bool(frame[3])


def decode_h2800_segments_page(frame: bytes) -> list[H2800SegmentEntry] | None:
    """Decode one ``aa a5 <page 1..5>`` frame (4 segments x [bri, R, G, B]).

    Pages 1..4 carry segments 0..15 (RGBIC); page 5 carries segment 16 (desk).
    """
    if len(frame) != FRAME_LEN or frame[0] != 0xAA or frame[1] != 0xA5:
        return None
    page = frame[2]
    if not (1 <= page <= 5):
        return None
    base_idx = (page - 1) * 4
    count = 1 if page == 5 else 4
    out: list[H2800SegmentEntry] = []
    for slot in range(count):
        off = 3 + slot * 4
        out.append(
            H2800SegmentEntry(
                index=base_idx + slot,
                brightness=frame[off],
                rgb=(frame[off + 1], frame[off + 2], frame[off + 3]),
            )
        )
    return out


def encode_segment_rgb_at_offset(
    segments: list[int],
    r: int,
    g: int,
    b: int,
    *,
    mask_offset: int = 9,
    mask_bytes: int = 2,
    big_endian: bool = False,
) -> bytes:
    """Flexible ``33 05 15 01`` segment RGB encoder for probing SKU bitmask offsets."""
    if not segments:
        raise ValueError("at least one segment index is required")
    max_bits = mask_bytes * 8
    mask = 0
    for seg in segments:
        if not (0 <= seg < max_bits):
            raise ValueError(f"segment {seg} out of range 0..{max_bits}")
        mask |= 1 << seg
    mask_raw = mask.to_bytes(mask_bytes, "big" if big_endian else "little")
    buf = bytearray(PAYLOAD_LEN)
    buf[0:7] = bytes([0x33, 0x05, 0x15, 0x01, r & 0xFF, g & 0xFF, b & 0xFF])
    buf[mask_offset : mask_offset + mask_bytes] = mask_raw
    return finish(buf)


def encode_segment_brightness_at_offset(
    segments: list[int],
    brightness: int,
    *,
    mask_offset: int = 5,
    mask_bytes: int = 2,
    big_endian: bool = False,
) -> bytes:
    """Flexible ``33 05 15 02`` segment brightness encoder for probing SKU bitmask offsets."""
    if not segments:
        raise ValueError("at least one segment index is required")
    max_bits = mask_bytes * 8
    mask = 0
    for seg in segments:
        if not (0 <= seg < max_bits):
            raise ValueError(f"segment {seg} out of range 0..{max_bits}")
        mask |= 1 << seg
    mask_raw = mask.to_bytes(mask_bytes, "big" if big_endian else "little")
    buf = bytearray(PAYLOAD_LEN)
    buf[0:5] = bytes([0x33, 0x05, 0x15, 0x02, max(0, min(100, brightness))])
    buf[mask_offset : mask_offset + mask_bytes] = mask_raw
    return finish(buf)


# --------------------------------------------------------------------------
# H2800 verified LAN ptReal command encoders (hardware-verified 2026-12-01)
# --------------------------------------------------------------------------

H2800_ZONE_INDEX: dict[str, int] = {
    "ambientLightToggle": 0,
    "wallWashingLightToggle": 1,
    "deskLightToggle": 2,
}


def encode_h2800_zone_toggle(zone: int | str, on: bool) -> bytes:
    """``33 36 <zone_index> <0|1>`` (0=ambient, 1=wall_wash, 2=desk).

    Mirrors H1270's ``33 30 <element> <on>`` / ``aa 30 <main> <bg>`` split:
    the ``aa 36`` status frame reports all 3 zone booleans in bytes 2..4,
    while the ``33 36`` write command targets one zone by index in byte 2
    and its on/off state in byte 3.
    """
    idx = H2800_ZONE_INDEX[zone] if isinstance(zone, str) else int(zone)
    if not (0 <= idx <= 2):
        raise ValueError(f"H2800 zone index must be 0..2, got {idx}")
    return finish([0x33, 0x36, idx, 1 if on else 0])


def encode_h2800_gradient(on: bool) -> bytes:
    """``33 a3 <0|1>`` (hardware-verified on H2800)."""
    return finish([0x33, 0xA3, 1 if on else 0])


def encode_h2800_segment_rgb(segments: list[int], r: int, g: int, b: int) -> bytes:
    """``33 05 15 01 <R> <G> <B> 00 00 00 00 00 <mask_lo> <mask_hi>`` (H2800 segs 0..15)."""
    return encode_segment_rgb_at_offset(segments, r, g, b, mask_offset=12, mask_bytes=2, big_endian=False)


def encode_h2800_segment_brightness(segments: list[int], brightness: int) -> bytes:
    """``33 05 15 02 <bri> <mask: 3B LE>`` (H2800 segs 0..16; byte 7 is 0x00 for 0..15)."""
    return encode_segment_brightness_at_offset(segments, brightness, mask_offset=5, mask_bytes=3, big_endian=False)


# --------------------------------------------------------------------------
# Segments (Glide Hexa layout in ble.rs; unverified on the H2800)
# --------------------------------------------------------------------------


def segment_fits_local_bitmask(segment: int) -> bool:
    return 0 <= segment < 16


def build_segment_bitmask(segments: list[int]) -> bytes:
    if not segments:
        raise ValueError("at least one segment index is required")
    mask = 0
    for seg in segments:
        if not segment_fits_local_bitmask(seg):
            raise ValueError(f"segment index {seg} out of range 0..16 for 2-byte bitmask")
        mask |= 1 << seg
    return mask.to_bytes(2, "little")


def encode_hexa_segment_rgb(segments: list[int], r: int, g: int, b: int) -> bytes:
    lo, hi = build_segment_bitmask(segments)
    return finish([0x33, 0x05, 0x15, 0x01, r, g, b, 0x00, 0x00, lo, hi])


def encode_hexa_segment_brightness(segments: list[int], brightness: int) -> bytes:
    lo, hi = build_segment_bitmask(segments)
    return finish([0x33, 0x05, 0x15, 0x02, max(0, min(100, brightness)), lo, hi])


# --------------------------------------------------------------------------
# Scenes (SetSceneCode in ble.rs)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenePrefixRules:
    skus: tuple[str, ...]
    line_prefix: int = 0xA3
    header: tuple[int, int] | None = None
    prefixes: tuple[tuple[bytes, bytes], ...] = field(default_factory=tuple)

    def apply(self, params: bytes) -> bytes:
        if self.header is not None:
            marker, length = self.header
            if params[:1] == bytes([marker]) and len(params) > length:
                params = params[length:]
        for remove, add in self.prefixes:
            if params.startswith(remove):
                return add + params[len(remove) :]
        return params


GENERIC_SCENE_RULES = ScenePrefixRules(skus=(), prefixes=((b"", b"\x02"),))

SCENE_PREFIX_RULES: tuple[ScenePrefixRules, ...] = (
    ScenePrefixRules(skus=("H607C",), prefixes=((b"\x0a", b"\x0a"), (b"", b"\x02"))),
    ScenePrefixRules(skus=("H60B0",), header=(0x51, 3), prefixes=((b"\x0a", b"\x0a"), (b"", b"\x02"))),
    ScenePrefixRules(skus=("H6022",), prefixes=((b"\x41", b"\x58\x5a"), (b"\x00", b"\x04"))),
    ScenePrefixRules(skus=("H6066",), prefixes=((b"\x12\x00\x00\x00\x00", b"\x04"), (b"\x1d", b""))),
    ScenePrefixRules(
        skus=("H6065",),
        prefixes=((b"\x12\x00\x0c\x00\x0f", b"\x04"), (b"\x12\x00\x00\x00\x00", b"\x04")),
    ),
    ScenePrefixRules(skus=("H6092",), prefixes=((b"\x21", b"\x56\x0b"),)),
    ScenePrefixRules(skus=("H6052",), prefixes=((b"\x01\x11", b"\x07"),)),
    ScenePrefixRules(skus=("H610A", "H6079")),
    ScenePrefixRules(skus=("H70C4",), line_prefix=0xA4),
)


def scene_rules_for_sku(sku: str) -> ScenePrefixRules:
    for rules in SCENE_PREFIX_RULES:
        if sku in rules.skus:
            return rules
    return GENERIC_SCENE_RULES


def encode_scene(code: int, scence_param: str, sku: str) -> bytes:
    """Encode a light-effect-library scene into finished ptReal frames.

    ``scence_param`` is the base64 ``scenceParam`` from Govee's scene library
    (Govee's spelling). The H2800 has no prefix rule yet, so it gets the
    generic encoding; whether that plays correctly must be checked by eye.
    """
    raw = base64.b64decode(scence_param) if scence_param else b""
    rules = scene_rules_for_sku(sku)
    params = rules.apply(raw)

    data = bytearray([rules.line_prefix, 0x00, 0x01, 0x00])
    num_lines = 0
    last_line_marker = 1
    for b in params:
        if len(data) % PAYLOAD_LEN == 0:
            num_lines += 1
            data.append(rules.line_prefix)
            last_line_marker = len(data)
            data.append(num_lines & 0xFF)
        data.append(b)
    data[last_line_marker] = 0xFF
    data[3] = (num_lines + 1) & 0xFF

    out = bytearray()
    for i in range(0, len(data), PAYLOAD_LEN):
        out += finish(data[i : i + PAYLOAD_LEN])
    out += finish([0x33, 0x05, 0x04, code & 0xFF, (code >> 8) & 0xFF])
    return bytes(out)
