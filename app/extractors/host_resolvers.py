"""Resolvers for common third-party video hosting and embed providers."""

from __future__ import annotations

import base64
import json
import random
import re
import string
import time
from urllib.parse import urljoin, urlparse

from app.extractors.http_client import SmartHttpClient
from app.extractors.js_unpacker import expand_script_variants
from app.models import MediaFormat


_DIRECT_MEDIA_PATTERNS = [
    re.compile(r"""(?:file|src|source|hls|hlsUrl|videoUrl|streamUrl|mp4|url)\s*[:=]\s*(['"])(https?://[^'"\s<>]+?\.(?:m3u8|mpd|mp4|webm|mkv|mov)(?:\?[^'"\s<>]*)?)\1""", re.IGNORECASE),
    re.compile(r"""['"](https?://[^'"\s<>]+?\.(?:m3u8|mpd|mp4|webm|mkv|mov)(?:\?[^'"\s<>]*)?)['"]""", re.IGNORECASE),
]


def _rand_token(length: int = 10) -> str:
    return "".join(random.choice(string.ascii_letters + string.digits) for _ in range(length))


def _resolve_dood(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Resolve DoodStream / dood.* / ds2play / d000d / do7go embed pages."""
    match = re.search(r"""['"](/pass_md5/[^'"]+)['"]""", html_text)
    if not match:
        return []
    pass_path = match.group(1)
    token_match = re.search(r"""token=([A-Za-z0-9]+)""", html_text)
    token = token_match.group(1) if token_match else pass_path.rstrip("/").rsplit("/", 1)[-1]
    pass_url = urljoin(url, pass_path)

    resp = client.get(pass_url, referer=url)
    prefix = resp.text.strip()
    if not prefix.startswith("http"):
        return []

    final_url = f"{prefix}{_rand_token(10)}?token={token}&expiry={int(time.time() * 1000)}"
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}/"
    return [
        MediaFormat(
            format_id="dood-mp4",
            url=final_url,
            ext="mp4",
            quality="Original",
            protocol="http",
            has_audio=True,
            source_engine="host-dood",
            headers={"Referer": origin},
            note="DoodStream direct MP4",
        )
    ]


def _resolve_streamtape(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Resolve Streamtape / shavetape obfuscated robotlink expression."""
    # Pattern: document.getElementById('robotlink').innerHTML = 'part1'+ ('xcd...').substring(N)...
    matches = re.findall(
        r"""getElementById\s*\(\s*['"](?:robotlink|norobotlink|ideoolink)['"]\s*\)\s*\.innerHTML\s*=\s*([^;\n]+)""",
        html_text,
    )
    for expr in matches:
        # Evaluate safe string literal + .substring(a, b?) concatenations.
        parts = re.findall(r"""\(?(['"])([^'"]+)\1\)?(?:\s*\.substring\(\s*(\d+)(?:\s*,\s*(\d+))?\s*\))?""", expr)
        if not parts:
            continue
        built = ""
        for _, text_part, start_s, end_s in parts:
            if start_s:
                start = int(start_s)
                end = int(end_s) if end_s else None
                built += text_part[start:end]
            else:
                built += text_part
        if "get_video" in built:
            if built.startswith("//"):
                built = "https:" + built
            elif not built.startswith("http"):
                built = "https://" + built.lstrip("/")
            if "&stream=1" not in built:
                built += "&stream=1"
            return [
                MediaFormat(
                    format_id="streamtape-mp4",
                    url=built,
                    ext="mp4",
                    quality="Original",
                    protocol="http",
                    has_audio=True,
                    source_engine="host-streamtape",
                    headers={"Referer": url},
                    note="Streamtape direct stream",
                )
            ]
    return []


def _resolve_mixdrop(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Resolve Mixdrop unpacked MDCore.wurl."""
    for variant in expand_script_variants(html_text):
        m = re.search(r"""MDCore\.wurl\s*=\s*(['"])([^'"]+)\1""", variant)
        if m:
            media_url = m.group(2)
            if media_url.startswith("//"):
                media_url = "https:" + media_url
            elif media_url.startswith("/"):
                media_url = urljoin(url, media_url)
            return [
                MediaFormat(
                    format_id="mixdrop-mp4",
                    url=media_url,
                    ext="mp4",
                    quality="Original",
                    protocol="http",
                    has_audio=True,
                    source_engine="host-mixdrop",
                    headers={"Referer": url},
                    note="Mixdrop direct MP4",
                )
            ]
    return []


def _resolve_voe(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Resolve VOE embeds (handles JS redirect and base64/ROT13/JSON sources)."""
    redirect_m = re.search(r"""window\.location\.href\s*=\s*['"](https?://[^'"]+)['"]""", html_text)
    if redirect_m and redirect_m.group(1) != url:
        resp = client.get(redirect_m.group(1), referer=url)
        html_text = resp.text
        url = resp.url

    formats: list[MediaFormat] = []
    for variant in expand_script_variants(html_text):
        for key, proto, ext in [("hls", "hls", "mp4"), ("mp4", "http", "mp4")]:
            m = re.search(rf"""['"]?{key}['"]?\s*:\s*['"]([^'"]+)['"]""", variant)
            if not m:
                continue
            val = m.group(1)
            if not val.startswith("http"):
                try:
                    decoded = base64.b64decode(val).decode("utf-8", errors="ignore")
                    if decoded.startswith("http"):
                        val = decoded
                except Exception:
                    pass
            if val.startswith("http"):
                formats.append(
                    MediaFormat(
                        format_id=f"voe-{key}",
                        url=val,
                        ext=ext,
                        quality="Original",
                        protocol=proto,
                        has_audio=True,
                        source_engine="host-voe",
                        headers={"Referer": url},
                        note=f"VOE {key.upper()}",
                    )
                )
    return formats


def _resolve_ok_vk(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Resolve OK.ru / Mail.ru data-options embedded JSON."""
    formats: list[MediaFormat] = []
    m = re.search(r"""data-options="([^"]+)" """, html_text) or re.search(r"""data-options=['"]([^'"]+)['"]""", html_text)
    if not m:
        return []
    try:
        raw_opts = m.group(1).replace("&quot;", '"').replace("&amp;", "&")
        opts = json.loads(raw_opts)
        meta_raw = opts.get("flashvars", {}).get("metadata")
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
        if not isinstance(meta, dict):
            return []
        hls_url = meta.get("hlsManifestUrl") or meta.get("hlsMasterPlaylistUrl")
        if isinstance(hls_url, str) and hls_url.startswith("http"):
            formats.append(
                MediaFormat(
                    format_id="ok-hls",
                    url=hls_url,
                    ext="mp4",
                    quality="HLS",
                    protocol="hls",
                    has_audio=True,
                    source_engine="host-okru",
                    headers={"Referer": url},
                    note="OK.ru HLS",
                )
            )
        for idx, vid in enumerate(meta.get("videos") or [], start=1):
            vurl = vid.get("url")
            name = str(vid.get("name", f"v{idx}"))
            if isinstance(vurl, str) and vurl.startswith("http"):
                height_map = {
                    "mobile": 144,
                    "lowest": 240,
                    "low": 360,
                    "sd": 480,
                    "hd": 720,
                    "full": 1080,
                    "quad": 1440,
                    "ultra": 2160,
                }
                h = height_map.get(name.lower())
                formats.append(
                    MediaFormat(
                        format_id=f"ok-{name}",
                        url=vurl,
                        ext="mp4",
                        quality=f"{h}p" if h else name,
                        height=h,
                        protocol="http",
                        has_audio=True,
                        source_engine="host-okru",
                        headers={"Referer": url},
                        note="OK.ru MP4",
                    )
                )
    except Exception:
        return []
    return formats


def _resolve_packed_sources(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Generic resolver for Filemoon, StreamWish, Vidhide, LuluStream, Vidoza, Mp4Upload."""
    formats: list[MediaFormat] = []
    seen: set[str] = set()
    for variant in expand_script_variants(html_text):
        # JWPlayer / Filemoon / StreamWish hls2/hls3/hls4/sources objects
        for pat in _DIRECT_MEDIA_PATTERNS:
            for match in pat.finditer(variant):
                media_url = match.group(match.lastindex or 1).strip()
                if media_url in seen or any(skip in media_url.lower() for skip in [".jpg", ".png", ".webp", ".vtt", ".srt", "thumb"]):
                    continue
                seen.add(media_url)
                lower = media_url.lower()
                proto = "hls" if ".m3u8" in lower else ("dash" if ".mpd" in lower else "http")
                ext = "mp4"
                for cand_ext in ("webm", "mkv", "mov", "flv", "mp4"):
                    if f".{cand_ext}" in lower:
                        ext = cand_ext
                        break
                formats.append(
                    MediaFormat(
                        format_id=f"embed-{len(formats) + 1}",
                        url=media_url,
                        ext=ext,
                        quality="HLS" if proto == "hls" else ("DASH" if proto == "dash" else "Direct"),
                        protocol=proto,
                        has_audio=True,
                        source_engine="host-packed",
                        headers={"Referer": url},
                        note="Extracted from embed script",
                    )
                )
    return formats


def _deobfuscate_kvs_url(raw_url: str, license_code: str) -> str:
    """Decode KVS kt_player function/0/... obfuscated video URLs using license_code."""
    if not raw_url.startswith("function/0/"):
        return raw_url
    clean_url = raw_url[len("function/0/"):]
    digits = "".join(ch for ch in license_code if ch.isdigit())
    if not digits:
        return clean_url
    # Standard KVS hash deobfuscation
    parts = clean_url.split("/")
    if len(parts) < 6:
        return clean_url
    vid_hash = parts[5] if len(parts[5]) >= 32 else ""
    if not vid_hash:
        return clean_url
    seed = "".join(str(int(digits[i]) + int(digits[i + 1]) if i + 1 < len(digits) else int(digits[i])) for i in range(0, len(digits), 2))
    # Fallback: yt-dlp KVS algorithm uses 16-char license code sum mod
    hash_prefix = list(vid_hash[:32])
    code_digits = [int(c) for c in digits]
    if code_digits:
        n = len(hash_prefix)
        for i in range(n - 1, -1, -1):
            offset = sum(code_digits[i:]) % n
            hash_prefix[i], hash_prefix[offset] = hash_prefix[offset], hash_prefix[i]
        parts[5] = "".join(hash_prefix) + vid_hash[32:]
    return "/".join(parts)


def _resolve_kvs_player(url: str, html_text: str) -> list[MediaFormat]:
    """Resolve KVS (kt_player) flashvars video_url / video_alt_url* streams."""
    if "kt_player" not in html_text and "license_code" not in html_text:
        return []
    lic_m = re.search(r"""license_code\s*:\s*['"]([^'"]+)['"]""", html_text)
    license_code = lic_m.group(1) if lic_m else ""

    formats: list[MediaFormat] = []
    seen: set[str] = set()
    for key in ("video_url", "video_alt_url", "video_alt_url2", "video_alt_url3", "video_alt_url4"):
        m = re.search(rf"""\b{key}\s*:\s*['"]([^'"]+)['"]""", html_text)
        if not m:
            continue
        raw_val = m.group(1).strip()
        if not raw_val or raw_val in seen:
            continue
        decoded = _deobfuscate_kvs_url(raw_val, license_code)
        if not decoded.startswith("http"):
            continue
        low = decoded.lower()
        if not any(ext in low for ext in (".mp4", ".m3u8", ".mpd", ".webm", "/get_file/")):
            continue
        seen.add(decoded)

        label_m = re.search(rf"""\b{key}_text\s*:\s*['"]([^'"]+)['"]""", html_text)
        quality = label_m.group(1).strip() if label_m else ("HD" if "alt" in key else "Standard")
        h_m = re.search(r"(\d{3,4})p", quality)
        height = int(h_m.group(1)) if h_m else None
        proto = "hls" if ".m3u8" in decoded.lower() else "http"

        formats.append(
            MediaFormat(
                format_id=f"kvs-{key}",
                url=decoded,
                ext="mp4",
                quality=quality,
                height=height,
                protocol=proto,
                has_audio=True,
                source_engine="host-kvs",
                headers={"Referer": url},
                note=f"KVS kt_player ({quality})",
            )
        )
    return formats


def resolve_third_party_host(url: str, html_text: str, client: SmartHttpClient) -> list[MediaFormat]:
    """Run specialized host resolvers matched by domain or page signatures."""
    host = (urlparse(url).hostname or "").lower()
    formats: list[MediaFormat] = []

    if "kt_player" in html_text or ("license_code" in html_text and "video_url" in html_text):
        formats.extend(_resolve_kvs_player(url, html_text))

    if any(k in host for k in ("dood", "d000d", "ds2play", "do7go", "dooood")) or "/pass_md5/" in html_text:
        formats.extend(_resolve_dood(url, html_text, client))

    if any(k in host for k in ("streamtape", "shavetape", "advertape")) or "robotlink" in html_text:
        formats.extend(_resolve_streamtape(url, html_text, client))

    if "mixdrop" in host or "MDCore.wurl" in html_text:
        formats.extend(_resolve_mixdrop(url, html_text, client))

    if "voe." in host or "voe-network" in html_text:
        formats.extend(_resolve_voe(url, html_text, client))

    if "ok.ru" in host or "odnoklassniki" in host or ("data-options" in html_text and "hlsManifestUrl" in html_text):
        formats.extend(_resolve_ok_vk(url, html_text, client))

    if not formats:
        formats.extend(_resolve_packed_sources(url, html_text, client))

    return formats
