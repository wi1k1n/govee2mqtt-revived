"""Unit tests verified against real captured H2800 frames from sniff-h2800.jsonl."""

from moncon.probe_h2800 import (
    build_gradient_candidates,
    build_segment_bri_candidates,
    build_segment_rgb_candidates,
    build_zone_candidates,
    diff_registers,
    parse_h2800_status_frames,
)
from moncon.protocol import ble
from moncon.sniff_ble import format_mfg_data, matches_govee_name
from moncon.sniff_iot import annotate_frame


def test_decode_captured_h2800_zones_frames():
    # Ambient=1, WallWash=0, Desk=1
    z1 = ble.decode_h2800_zones(ble.parse_hex("aa 36 01 00 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 9c"))
    assert z1 == ble.H2800ZonesState(ambient=True, wall_wash=False, desk=True)

    # Desk OFF
    z2 = ble.decode_h2800_zones(ble.parse_hex("aa 36 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 9d"))
    assert z2 == ble.H2800ZonesState(ambient=True, wall_wash=False, desk=False)

    # Wall wash ON
    z3 = ble.decode_h2800_zones(ble.parse_hex("aa 36 01 01 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 9d"))
    assert z3 == ble.H2800ZonesState(ambient=True, wall_wash=True, desk=True)

    assert "ambient=ON wall_wash=OFF desk=ON" in annotate_frame(
        ble.parse_hex("aa 36 01 00 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 9c")
    )


def test_decode_captured_h2800_gradient_frames():
    assert ble.decode_h2800_gradient(ble.parse_hex("aa 05 15 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 bb")) is True
    assert ble.decode_h2800_gradient(ble.parse_hex("aa 05 15 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 ba")) is False


def test_decode_captured_h2800_17_segments():
    # Captured line 42 after seg 0 red bri 25, seg 1 green, seg 8 blue
    p1 = ble.decode_h2800_segments_page(ble.parse_hex("aa a5 01 19 ff 00 00 64 00 ff 00 1e ff ae 54 1e ff ae 54 73"))
    p3 = ble.decode_h2800_segments_page(ble.parse_hex("aa a5 03 1e 00 00 ff 1e ff ae 54 1e ff ae 54 1e ff ae 54 f6"))
    p5 = ble.decode_h2800_segments_page(ble.parse_hex("aa a5 05 64 ff ae 54 00 00 00 00 00 00 00 00 00 00 00 00 6b"))

    assert p1 is not None and len(p1) == 4
    assert p1[0] == ble.H2800SegmentEntry(index=0, brightness=25, rgb=(255, 0, 0))
    assert p1[1] == ble.H2800SegmentEntry(index=1, brightness=100, rgb=(0, 255, 0))
    assert p3 is not None and p3[0] == ble.H2800SegmentEntry(index=8, brightness=30, rgb=(0, 0, 255))
    assert p5 is not None and len(p5) == 1
    assert p5[0] == ble.H2800SegmentEntry(index=16, brightness=100, rgb=(0xFF, 0xAE, 0x54))


def test_parse_h2800_status_frames_combined():
    op = {
        "command": [
            "qgUVAQAAAAAAAAAAAAAAAAAAALs=",  # aa 05 15 01 ...
            "qqUBGf8AAGQA/wAe/65UHv+uVHM=",  # aa a5 01 (seg0=25% red, seg1=100% green)
            "qjYBAAEAAAAAAAAAAAAAAAAAAJw=",  # aa 36 01 00 01 ...
        ]
    }
    parsed = parse_h2800_status_frames(op)
    assert parsed["gradient"] is True
    assert parsed["zones"] == ble.H2800ZonesState(ambient=True, wall_wash=False, desk=True)
    assert parsed["segments"][0].rgb == (255, 0, 0)
    assert parsed["segments"][0].brightness == 25


def test_candidate_builders_emit_valid_20_byte_frames():
    z = ble.H2800ZonesState(ambient=True, wall_wash=False, desk=True)
    for _, frame in (
        build_zone_candidates(z)
        + build_gradient_candidates(True)
        + build_segment_rgb_candidates(0, (1, 2, 3))
        + build_segment_bri_candidates(0, 42)
    ):
        assert len(frame) == 20
        assert ble.frame_valid(frame)


def test_diff_registers():
    base = {"0x36": ["aa 36 01 00 01"], "0x4b": ["aa 4b 01 01 02 33"]}
    curr = {"0x36": ["aa 36 01 00 01"], "0x4b": ["aa 4b 01 00 02 33"], "0x52": ["aa 52 00 7f"]}
    diffs = diff_registers(base, curr)
    assert [d["register"] for d in diffs] == ["0x4b", "0x52"]


def test_ble_helpers():
    assert matches_govee_name("Govee_H2800_1433", "H2800")
    assert matches_govee_name("GVH60A12177", "H2800")
    assert matches_govee_name("ihoment_H2800", "H2800")
    assert not matches_govee_name("Logitech MX", "H2800")
    assert format_mfg_data({0x8843: b"\xec\x00\x01\x01\x01"}) == {"0x8843": "ec 00 01 01 01"}
    assert "radar_cfg" in annotate_frame(
        ble.parse_hex("aa 47 01 00 00 00 00 00 01 00 00 17 3b ff 00 02 3c 00 00 00")
    )
    assert "auto_bri" in annotate_frame(
        ble.parse_hex("aa 4b 01 01 02 33 00 00 00 00 00 00 00 00 00 00 00 00 00 d0")
    )


def test_verified_h2800_lan_encoders_match_hardware_probe():
    # Per-zone toggle: 33 36 <zone_index: 0=ambient, 1=wall_wash, 2=desk> <0|1>
    assert ble.hex_lines(ble.encode_h2800_zone_toggle("ambientLightToggle", False)) == (
        "33 36 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 05"
    )
    assert ble.hex_lines(ble.encode_h2800_zone_toggle("ambientLightToggle", True)) == (
        "33 36 00 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 04"
    )
    assert ble.hex_lines(ble.encode_h2800_zone_toggle("wallWashingLightToggle", True)) == (
        "33 36 01 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 05"
    )
    assert ble.hex_lines(ble.encode_h2800_zone_toggle("deskLightToggle", False)) == (
        "33 36 02 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 07"
    )
    assert ble.hex_lines(ble.encode_h2800_zone_toggle("deskLightToggle", True)) == (
        "33 36 02 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 06"
    )
    # Exact hex vectors verified in probe-lan-results.json
    assert ble.hex_lines(ble.encode_h2800_gradient(True)) == (
        "33 a3 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 91"
    )
    assert ble.hex_lines(ble.encode_h2800_segment_rgb([0], 0x12, 0x34, 0x56)) == (
        "33 05 15 01 12 34 56 00 00 00 00 00 01 00 00 00 00 00 00 53"
    )
    assert ble.hex_lines(ble.encode_h2800_segment_brightness([0], 42)) == (
        "33 05 15 02 2a 01 00 00 00 00 00 00 00 00 00 00 00 00 00 0a"
    )
    # Segment 16 (desk light brightness) sets bit 16 in byte 7
    seg16 = ble.encode_h2800_segment_brightness([16], 50)
    assert seg16[4:8] == bytes([50, 0x00, 0x00, 0x01])
    assert ble.frame_valid(seg16)
