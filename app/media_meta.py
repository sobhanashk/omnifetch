"""Pure-Python MP4/MOV metadata reader (width, height, duration, rotation) for Telegram sendVideo."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path

from app.config import settings


def _iter_boxes(fh, start: int, end: int):  # type: ignore[no-untyped-def]
    """Yield (box_type, payload_start, box_end) for ISO BMFF boxes within [start, end)."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            break
        yield box_type, pos + header_size, pos + size
        pos += size


def _parse_mvhd(fh, start: int, end: int) -> int | None:  # type: ignore[no-untyped-def]
    fh.seek(start)
    ver_flags = fh.read(4)
    if len(ver_flags) < 4:
        return None
    version = ver_flags[0]
    if version == 1:
        raw = fh.read(28)
        if len(raw) < 28:
            return None
        _, _, timescale, duration = struct.unpack(">QQIQ", raw)
    else:
        raw = fh.read(16)
        if len(raw) < 16:
            return None
        _, _, timescale, duration = struct.unpack(">IIII", raw)
    if timescale > 0 and duration > 0:
        return max(1, int(round(duration / timescale)))
    return None


def _parse_tkhd(fh, start: int, end: int) -> tuple[int, int] | None:  # type: ignore[no-untyped-def]
    fh.seek(start)
    ver_flags = fh.read(4)
    if len(ver_flags) < 4:
        return None
    version = ver_flags[0]
    # Offset to 36-byte transformation matrix + 8-byte width/height after version+flags:
    # v0: 4(ct)+4(mt)+4(tid)+4(res)+4(dur)+8(res)+2(layer)+2(alt)+2(vol)+2(res) = 36 bytes
    # v1: 8(ct)+8(mt)+4(tid)+4(res)+8(dur)+8(res)+2(layer)+2(alt)+2(vol)+2(res) = 48 bytes
    matrix_offset = 48 if version == 1 else 36
    if start + 4 + matrix_offset + 44 > end:
        return None
    fh.seek(start + 4 + matrix_offset)
    mat_and_dims = fh.read(44)
    if len(mat_and_dims) < 44:
        return None

    # 3x3 matrix as 9 big-endian signed 32-bit ints (a, b, u, c, d, v, x, y, w)
    a, b, _, c, d, _, _, _, _ = struct.unpack(">9i", mat_and_dims[:36])
    w_fixed, h_fixed = struct.unpack(">II", mat_and_dims[36:44])
    width = w_fixed >> 16
    height = h_fixed >> 16
    if width <= 0 or height <= 0:
        return None

    # Detect 90° or 270° rotation matrix (a==0, d==0, b!=0, c!=0) -> swap display width/height.
    if a == 0 and d == 0 and b != 0 and c != 0:
        width, height = height, width
    return width, height


def _probe_with_ffprobe(file_path: Path) -> tuple[int | None, int | None, int | None]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe and settings.ffmpeg_path:
        cand = Path(settings.ffmpeg_path).with_name("ffprobe")
        if cand.is_file():
            ffprobe = str(cand)
    if not ffprobe:
        return None, None, None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
                "-of",
                "json",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            return None, None, None
        info = json.loads(proc.stdout)
        stream = (info.get("streams") or [{}])[0]
        width = stream.get("width")
        height = stream.get("height")
        rot = 0
        tags = stream.get("tags") or {}
        if str(tags.get("rotate", "")).lstrip("-").isdigit():
            rot = abs(int(tags["rotate"])) % 360
        for sd in stream.get("side_data_list") or []:
            if "rotation" in sd:
                rot = abs(int(sd["rotation"])) % 360
        if width and height and rot in {90, 270}:
            width, height = height, width
        dur_raw = (info.get("format") or {}).get("duration")
        duration = max(1, int(round(float(dur_raw)))) if dur_raw else None
        return (int(width) if width else None), (int(height) if height else None), duration
    except Exception:
        return None, None, None


def read_video_metadata(file_path: Path) -> tuple[int | None, int | None, int | None]:
    """Return (width, height, duration_sec) for MP4/MOV files without needing ffmpeg."""
    width: int | None = None
    height: int | None = None
    duration: int | None = None

    try:
        file_size = file_path.stat().st_size
        with open(file_path, "rb") as fh:
            for btype, bstart, bend in _iter_boxes(fh, 0, file_size):
                if btype != b"moov":
                    continue
                for ctype, cstart, cend in _iter_boxes(fh, bstart, bend):
                    if ctype == b"mvhd" and duration is None:
                        duration = _parse_mvhd(fh, cstart, cend)
                    elif ctype == b"trak":
                        for ttype, tstart, tend in _iter_boxes(fh, cstart, cend):
                            if ttype == b"tkhd":
                                dims = _parse_tkhd(fh, tstart, tend)
                                if dims:
                                    w, h = dims
                                    # Prefer largest video track dimensions (audio tracks have 0x0).
                                    if width is None or (w * h) > (width * (height or 0)):
                                        width, height = w, h
                break
    except Exception:
        pass

    if not width or not height:
        pw, ph, pd = _probe_with_ffprobe(file_path)
        width = width or pw
        height = height or ph
        duration = duration or pd

    return width, height, duration
