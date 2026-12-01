"""Byte-for-byte parity with the vectors in src/ble.rs."""

import pytest

from moncon.protocol import ble


def test_finish_pads_and_checksums():
    frame = ble.finish([0x33, 0x05, 0x01, 0x20])
    assert list(frame) == [0x33, 0x05, 0x01, 0x20] + [0] * 15 + [23]
    assert ble.frame_valid(frame)


def test_finish_rejects_long_payload():
    with pytest.raises(ValueError):
        ble.finish(bytes(20))


def test_h1270_element_toggle_matches_captured_app_packets():
    assert ble.to_base64_frames(ble.element_toggle_frame(0, True)) == ["MzAAAQAAAAAAAAAAAAAAAAAAAAI="]
    assert ble.to_base64_frames(ble.element_toggle_frame(1, True)) == ["MzABAQAAAAAAAAAAAAAAAAAAAAM="]


def test_video_mode_frame_matches_capture():
    frame = ble.finish([0x33, 0x05, 0x00, 0x00, 0x08, 0x32, 0x00, 0x02, 0x32])
    assert ble.to_base64_frames(frame) == ["MwUAAAgyAAIyAAAAAAAAAAAAADw="]


def test_power_frame():
    assert list(ble.power_frame(True)[:3]) == [0x33, 0x01, 0x01]
    assert ble.frame_valid(ble.power_frame(False))


def test_scene_command_generic():
    param = "AyYAAQAKAgH/GQG0CgoCyBQF//8AAP//////AP//lP8AFAGWAAAAACMAAg8FAgH/FAH7AAAB+goEBP8AtP8AR///4/8AAAAAAAAAABoAAAABAgH/BQHIFBQC7hQBAP8AAAAAAAAAAA=="
    expected = """\
a3 00 01 07 02 03 26 00 01 00 0a 02 01 ff 19 01 b4 0a 0a d9
a3 01 02 c8 14 05 ff ff 00 00 ff ff ff ff ff 00 ff ff 94 12
a3 02 ff 00 14 01 96 00 00 00 00 23 00 02 0f 05 02 01 ff 0a
a3 03 14 01 fb 00 00 01 fa 0a 04 04 ff 00 b4 ff 00 47 ff b3
a3 04 ff e3 ff 00 00 00 00 00 00 00 00 1a 00 00 00 01 02 5d
a3 05 01 ff 05 01 c8 14 14 02 ee 14 01 00 ff 00 00 00 00 92
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 04 d4 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 e6"""
    assert ble.hex_lines(ble.encode_scene(212, param, "H6199")) == expected


def test_scene_command_h6022_prefix_rules():
    param = "QQD/AGQAAi0AAx8AARoAAP8LFRYgISorLDQ1Nj4/QElKS1VdYGdocnN8fVFkBgAB//8AAAAAIgADFAABD4sA/xchIiwtNjc4Qmhpc3R+f1lkBgAB//8AAAAA"
    expected = """\
a3 00 01 06 58 5a 00 ff 00 64 00 02 2d 00 03 1f 00 01 1a 15
a3 01 00 00 ff 0b 15 16 20 21 2a 2b 2c 34 35 36 3e 3f 40 0f
a3 02 49 4a 4b 55 5d 60 67 68 72 73 7c 7d 51 64 06 00 01 bc
a3 03 ff ff 00 00 00 00 22 00 03 14 00 01 0f 8b 00 ff 17 f8
a3 04 21 22 2c 2d 36 37 38 42 68 69 73 74 7e 7f 59 64 06 e2
a3 ff 00 01 ff ff 00 00 00 00 00 00 00 00 00 00 00 00 00 5d
33 05 04 21 21 00 00 00 00 00 00 00 00 00 00 00 00 00 00 32"""
    assert ble.hex_lines(ble.encode_scene(8481, param, "H6022")) == expected


def test_scene_prefix_rules():
    assert ble.scene_rules_for_sku("H2800") is ble.GENERIC_SCENE_RULES
    assert ble.GENERIC_SCENE_RULES.apply(bytes([0x41, 0x99])) == bytes([0x02, 0x41, 0x99])
    h607c = ble.scene_rules_for_sku("H607C")
    assert h607c.apply(bytes([0x0A, 0x03, 0x2D, 0x00])) == bytes([0x0A, 0x03, 0x2D, 0x00])
    assert h607c.apply(b"") == b"\x02"
    h60b0 = ble.scene_rules_for_sku("H60B0")
    assert h60b0.apply(bytes([0x51, 0x00, 0x6D, 0x0A, 0x03, 0x25])) == bytes([0x0A, 0x03, 0x25])


@pytest.mark.parametrize(
    "segments,rgb,expected",
    [
        ([0], (255, 0, 0), "MwUVAf8AAAAAAQAAAAAAAAAAANw="),
        ([3], (255, 255, 0), "MwUVAf//AAAACAAAAAAAAAAAACo="),
        ([4], (0, 255, 255), "MwUVAQD//wAAEAAAAAAAAAAAADI="),
        ([5], (255, 0, 255), "MwUVAf8A/wAAIAAAAAAAAAAAAAI="),
        ([5], (0, 0, 0), "MwUVAQAAAAAAIAAAAAAAAAAAAAI="),
        ([8], (255, 0, 0), "MwUVAf8AAAAAAAEAAAAAAAAAANw="),
        ([9], (0, 0, 255), "MwUVAQAA/wAAAAIAAAAAAAAAAN8="),
    ],
)
def test_hexa_segment_rgb_vectors(segments, rgb, expected):
    assert ble.to_base64_frames(ble.encode_hexa_segment_rgb(segments, *rgb)) == [expected]


@pytest.mark.parametrize(
    "segments,pct,expected",
    [
        ([0], 100, "MwUVAmQBAAAAAAAAAAAAAAAAAEQ="),
        ([3, 4, 5], 100, "MwUVAmQ4AAAAAAAAAAAAAAAAAH0="),
        ([8, 9], 100, "MwUVAmQAAwAAAAAAAAAAAAAAAEY="),
        ([3], 10, "MwUVAgoIAAAAAAAAAAAAAAAAACM="),
        ([4], 0, "MwUVAgAQAAAAAAAAAAAAAAAAADE="),
        ([0], 250, "MwUVAmQBAAAAAAAAAAAAAAAAAEQ="),
    ],
)
def test_hexa_segment_brightness_vectors(segments, pct, expected):
    assert ble.to_base64_frames(ble.encode_hexa_segment_brightness(segments, pct)) == [expected]


def test_segment_validation():
    with pytest.raises(ValueError):
        ble.encode_hexa_segment_rgb([], 255, 0, 0)
    with pytest.raises(ValueError):
        ble.encode_hexa_segment_rgb([16], 255, 0, 0)


def test_parse_hex_and_round_trip():
    assert ble.parse_hex("33 01 01") == b"\x33\x01\x01"
    assert ble.parse_hex("0x33,0x01") == b"\x33\x01"
    frames = ble.to_base64_frames(ble.power_frame(True) + ble.power_frame(False))
    assert len(frames) == 2
    assert ble.from_base64_frames(frames)[1] == ble.power_frame(False)
