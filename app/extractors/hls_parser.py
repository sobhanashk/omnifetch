"""HLS (.m3u8) and DASH (.mpd) playlist parsers for stream quality discovery."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

from app.models import MediaFormat


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)')


def _parse_attr_list(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for key, val, quoted in _ATTR_RE.findall(raw):
        attrs[key] = quoted if quoted else val.strip()
    return attrs


def estimate_m3u8_duration(content: str) -> float | None:
    """Sum #EXTINF segment durations in a media playlist."""
    total = 0.0
    found = False
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            val = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                total += float(val)
                found = True
            except ValueError:
                pass
    return total if found and total > 0 else None


def parse_m3u8(
    playlist_url: str,
    content: str,
    headers: dict[str, str] | None = None,
    source_engine: str = "hls-parser",
) -> list[MediaFormat]:
    """Parse master or media M3U8 playlist into selectable MediaFormat items."""
    if "#EXTM3U" not in content:
        return []

    lines = [line.strip() for line in content.splitlines() if line.strip()]
    req_headers = dict(headers or {})
    formats: list[MediaFormat] = []

    if "#EXT-X-STREAM-INF" in content:
        pending_attrs: dict[str, str] | None = None
        idx = 0
        for line in lines:
            if line.startswith("#EXT-X-STREAM-INF:"):
                pending_attrs = _parse_attr_list(line.split(":", 1)[1])
            elif not line.startswith("#") and pending_attrs is not None:
                idx += 1
                stream_url = urljoin(playlist_url, line)
                width, height = None, None
                res = pending_attrs.get("RESOLUTION", "")
                if "x" in res.lower():
                    w_str, h_str = res.lower().split("x", 1)
                    if w_str.isdigit() and h_str.isdigit():
                        width, height = int(w_str), int(h_str)

                bw_str = pending_attrs.get("BANDWIDTH") or pending_attrs.get("AVERAGE-BANDWIDTH")
                tbr = round(int(bw_str) / 1000.0, 1) if bw_str and bw_str.isdigit() else None
                fps_str = pending_attrs.get("FRAME-RATE")
                try:
                    fps = float(fps_str) if fps_str else None
                except ValueError:
                    fps = None
                codecs = pending_attrs.get("CODECS")
                quality = f"{height}p" if height else (f"{int(tbr)}kbps" if tbr else f"HLS-{idx}")

                formats.append(
                    MediaFormat(
                        format_id=f"hls-{height or idx}-{idx}",
                        url=stream_url,
                        ext="mp4",
                        quality=quality,
                        width=width,
                        height=height,
                        fps=fps,
                        tbr=tbr,
                        vcodec=codecs,
                        protocol="hls",
                        has_audio=True,
                        source_engine=source_engine,
                        headers=req_headers,
                        note="HLS stream variant",
                    )
                )
                pending_attrs = None

        # Also inspect audio-only renditions if declared.
        for idx_a, line in enumerate(lines, start=1):
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line and "URI=" in line:
                attrs = _parse_attr_list(line.split(":", 1)[1])
                uri = attrs.get("URI")
                if uri:
                    formats.append(
                        MediaFormat(
                            format_id=f"hls-audio-{idx_a}",
                            url=urljoin(playlist_url, uri),
                            ext="m4a",
                            quality=attrs.get("NAME") or attrs.get("LANGUAGE") or "Audio",
                            protocol="hls",
                            is_audio_only=True,
                            has_audio=True,
                            source_engine=source_engine,
                            headers=req_headers,
                            note="HLS audio track",
                        )
                    )
        return formats

    # Media playlist directly (segments list).
    encrypted = "#EXT-X-KEY:" in content and "METHOD=NONE" not in content
    seg_count = sum(1 for line in lines if line.startswith("#EXTINF:"))
    formats.append(
        MediaFormat(
            format_id="hls-direct",
            url=playlist_url,
            ext="mp4",
            quality="HLS Stream",
            protocol="hls",
            has_audio=True,
            source_engine=source_engine,
            headers=req_headers,
            note=f"{seg_count} segments" + (" (AES encrypted)" if encrypted else ""),
        )
    )
    return formats


def parse_mpd(
    mpd_url: str,
    content: str,
    headers: dict[str, str] | None = None,
    source_engine: str = "dash-parser",
) -> list[MediaFormat]:
    """Extract basic video/audio representations from a DASH MPD manifest."""
    if "<MPD" not in content:
        return []
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []

    formats: list[MediaFormat] = []
    req_headers = dict(headers or {})
    idx = 0
    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1]
        if tag != "Representation":
            continue
        idx += 1
        w = elem.attrib.get("width")
        h = elem.attrib.get("height")
        bw = elem.attrib.get("bandwidth")
        mime = elem.attrib.get("mimeType", "")
        codecs = elem.attrib.get("codecs")
        is_audio = "audio" in mime.lower()

        width = int(w) if w and w.isdigit() else None
        height = int(h) if h and h.isdigit() else None
        tbr = round(int(bw) / 1000.0, 1) if bw and bw.isdigit() else None
        quality = f"{height}p" if height else ("Audio" if is_audio else f"DASH-{idx}")

        formats.append(
            MediaFormat(
                format_id=f"dash-{idx}",
                url=mpd_url,
                ext="m4a" if is_audio else "mp4",
                quality=quality,
                width=width,
                height=height,
                tbr=tbr,
                vcodec=None if is_audio else codecs,
                acodec=codecs if is_audio else None,
                protocol="dash",
                is_audio_only=is_audio,
                has_audio=is_audio,
                is_video_only=not is_audio,
                source_engine=source_engine,
                headers=req_headers,
                note="DASH manifest",
            )
        )
    return formats
