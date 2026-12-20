"""Tests for pure-Python MP4 metadata (width, height, duration, 90-degree rotation)."""

import struct

from app.media_meta import read_video_metadata


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _make_fake_mp4(width: int, height: int, duration_sec: int = 12, rotated_90: bool = False) -> bytes:
    # mvhd v0: version/flags(4) + ct(4) + mt(4) + timescale(4) + duration(4)
    mvhd = _box(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, 1000, duration_sec * 1000))

    # tkhd v0: version/flags(4) + 36 bytes header + 36 bytes matrix + 8 bytes width/height (16.16 fixed)
    if rotated_90:
        matrix = struct.pack(">9i", 0, 1 << 16, 0, -(1 << 16), 0, 0, 0, 0, 1 << 30)
    else:
        matrix = struct.pack(">9i", 1 << 16, 0, 0, 0, 1 << 16, 0, 0, 0, 1 << 30)
    dims = struct.pack(">II", width << 16, height << 16)
    tkhd = _box(b"tkhd", b"\x00\x00\x00\x03" + (b"\x00" * 36) + matrix + dims)
    trak = _box(b"trak", tkhd)
    moov = _box(b"moov", mvhd + trak)
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    return ftyp + moov


def test_read_portrait_mp4_dimensions(tmp_path):
    p = tmp_path / "portrait.mp4"
    p.write_bytes(_make_fake_mp4(720, 1280, duration_sec=42))
    assert read_video_metadata(p) == (720, 1280, 42)


def test_read_rotated_90_mp4_swaps_to_portrait(tmp_path):
    p = tmp_path / "rotated.mp4"
    p.write_bytes(_make_fake_mp4(1920, 1080, duration_sec=15, rotated_90=True))
    assert read_video_metadata(p) == (1080, 1920, 15)
