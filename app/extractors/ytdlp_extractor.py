"""yt-dlp extractor with X.com (FxTwitter) and Reddit JSON fallbacks."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import yt_dlp

from app.extractors.http_client import DEFAULT_USER_AGENT, SmartHttpClient
from app.models import ExtractResult, MediaFormat


_X_STATUS_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^/]+)/status/(\d+)", re.IGNORECASE)


def _classify_platform(url: str, extractor_key: str = "") -> str:
    host = (urlparse(url).hostname or "").lower()
    if any(k in host for k in ("x.com", "twitter.com")):
        return "x"
    if any(k in host for k in ("reddit.com", "redd.it")):
        return "reddit"
    if any(k in host for k in ("youtube.com", "youtu.be")):
        return "youtube"
    if "tiktok.com" in host:
        return "tiktok"
    if "instagram.com" in host:
        return "instagram"
    if extractor_key:
        return extractor_key.lower()
    return host or "web"


def _parse_ytdlp_formats(info: dict[str, Any]) -> list[MediaFormat]:
    formats: list[MediaFormat] = []
    raw_formats = info.get("formats") or []
    has_video_only = False
    has_audio_only = False

    for f in raw_formats:
        url = f.get("url")
        if not url or not str(url).startswith(("http://", "https://")):
            continue

        ext = str(f.get("ext") or "mp4").lower()
        if ext in {"mhtml", "jpg", "jpeg", "png", "webp", "vtt", "srt"}:
            continue

        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        is_audio = (vcodec == "none") and (acodec not in {None, "none"})
        is_video_only = (vcodec not in {None, "none"}) and (acodec == "none")
        has_audio = acodec not in {None, "none"}
        if is_video_only:
            has_video_only = True
        if is_audio:
            has_audio_only = True

        proto_raw = str(f.get("protocol") or "https").lower()
        if "m3u8" in proto_raw:
            proto = "hls"
        elif "dash" in proto_raw or "mpd" in proto_raw:
            proto = "dash"
        else:
            proto = "http"

        height = f.get("height")
        width = f.get("width")
        tbr = f.get("tbr")
        fps = f.get("fps")
        filesize = f.get("filesize") or f.get("filesize_approx")
        quality = f.get("format_note") or (f"{height}p" if height else ("Audio" if is_audio else "Stream"))

        req_headers = {str(k): str(v) for k, v in (f.get("http_headers") or {}).items()}
        formats.append(
            MediaFormat(
                format_id=str(f.get("format_id") or f"yt-{len(formats) + 1}"),
                url=str(url),
                ext="m4a" if is_audio and ext == "mp4" else ext,
                quality=str(quality),
                width=int(width) if width else None,
                height=int(height) if height else None,
                fps=float(fps) if fps else None,
                tbr=float(tbr) if tbr else None,
                filesize=int(filesize) if filesize else None,
                vcodec=str(vcodec) if vcodec and vcodec != "none" else None,
                acodec=str(acodec) if acodec and acodec != "none" else None,
                protocol=proto,
                is_audio_only=is_audio,
                is_video_only=is_video_only,
                has_audio=has_audio,
                source_engine=f"ytdlp:{info.get('extractor_key', 'generic')}",
                headers=req_headers,
                note=str(f.get("format") or ""),
            )
        )

    # Single-file extractors sometimes put URL at top-level without a formats array.
    if not formats and info.get("url"):
        formats.append(
            MediaFormat(
                format_id=str(info.get("format_id") or "yt-direct"),
                url=str(info["url"]),
                ext=str(info.get("ext") or "mp4"),
                quality="Best",
                width=info.get("width"),
                height=info.get("height"),
                protocol="hls" if ".m3u8" in str(info["url"]).lower() else "http",
                has_audio=True,
                source_engine=f"ytdlp:{info.get('extractor_key', 'generic')}",
                headers={str(k): str(v) for k, v in (info.get("http_headers") or {}).items()},
            )
        )

    # Add synthetic auto-merged best entry when DASH video+audio are split (e.g., Reddit / YouTube).
    if has_video_only and has_audio_only:
        best_direct = max((x for x in formats if not x.is_audio_only), key=lambda x: x.height or 0, default=None)
        if best_direct:
            formats.insert(
                0,
                MediaFormat(
                    format_id="ytdlp-best-merged",
                    url=str(info.get("webpage_url") or best_direct.url),
                    ext="mp4",
                    quality=f"Best Merged ({best_direct.height}p)" if best_direct.height else "Best Merged",
                    width=best_direct.width,
                    height=best_direct.height,
                    protocol="ytdlp",
                    has_audio=True,
                    is_video_only=False,
                    source_engine=f"ytdlp:{info.get('extractor_key', 'generic')}",
                    note="Auto-merges best video + audio via yt-dlp/ffmpeg",
                ),
            )
    return formats


def _fallback_fxtwitter(url: str, timeout: int, proxy_url: str | None) -> ExtractResult | None:
    """Fallback for X.com / Twitter via public FxTwitter API when yt-dlp fails."""
    m = _X_STATUS_RE.match(url.strip())
    if not m:
        return None
    user, status_id = m.groups()
    api_url = f"https://api.fxtwitter.com/{user}/status/{status_id}"
    client = SmartHttpClient(timeout=timeout, proxy_url=proxy_url)
    try:
        resp = client.get(api_url)
        if resp.status_code != 200:
            return None
        import json

        data = json.loads(resp.text)
        tweet = data.get("tweet") or {}
        media = tweet.get("media") or {}
        videos = media.get("videos") or []
        if not videos:
            return None
        formats: list[MediaFormat] = []
        seen_urls: set[str] = set()
        thumb = None
        duration = None
        for idx, vid in enumerate(videos, start=1):
            thumb = thumb or vid.get("thumbnail_url")
            duration = duration or vid.get("duration")
            for v_idx, variant in enumerate(vid.get("variants") or [], start=1):
                vurl = str(variant.get("url") or "").strip()
                if not vurl or vurl in seen_urls:
                    continue
                seen_urls.add(vurl)
                ctype = str(variant.get("content_type", "")).lower()
                proto = "hls" if "mpegurl" in ctype or ".m3u8" in vurl.lower() else "http"
                bitrate = variant.get("bitrate")
                tbr = round(bitrate / 1000.0, 1) if isinstance(bitrate, (int, float)) else None
                dim_m = re.search(r"/(\d{3,4})x(\d{3,4})/", vurl)
                w = int(dim_m.group(1)) if dim_m else None
                h = int(dim_m.group(2)) if dim_m else None
                # Keep actual pixel width/height (crucial for portrait videos); use min(w, h) only for label.
                q_label_h = min(w, h) if (w and h) else h
                quality = f"{q_label_h}p" if q_label_h else (f"{int(tbr)}kbps" if tbr else ("HLS" if proto == "hls" else "MP4"))
                formats.append(
                    MediaFormat(
                        format_id=f"fxtwitter-{idx}-v{v_idx}",
                        url=vurl,
                        ext="mp4",
                        quality=quality,
                        width=w,
                        height=h,
                        tbr=tbr,
                        protocol=proto,
                        has_audio=True,
                        source_engine="fxtwitter-fallback",
                    )
                )
            main_url = str(vid.get("url") or "").strip()
            if main_url and main_url not in seen_urls:
                seen_urls.add(main_url)
                w = vid.get("width")
                h = vid.get("height")
                q_label_h = min(int(w), int(h)) if (w and h) else (int(h) if h else None)
                formats.append(
                    MediaFormat(
                        format_id=f"fxtwitter-{idx}",
                        url=main_url,
                        ext="mp4",
                        quality=f"{q_label_h}p" if q_label_h else "Original",
                        width=int(w) if w else None,
                        height=int(h) if h else None,
                        protocol="http",
                        has_audio=True,
                        source_engine="fxtwitter-fallback",
                        note="X.com video via FxTwitter",
                    )
                )
        if not formats:
            return None
        author = (tweet.get("author") or {}).get("screen_name") or user
        title = (tweet.get("text") or f"X post by @{author}")[:120]
        return ExtractResult(
            source_url=url,
            title=title,
            platform="x",
            extractor="fxtwitter-fallback",
            thumbnail=thumb,
            duration=float(duration) if duration else None,
            uploader=f"@{author}",
            formats=sorted(formats, key=lambda f: f.score(), reverse=True),
            engines_tried=["fxtwitter-fallback"],
        )
    except Exception:
        return None
    finally:
        client.close()


def _fallback_vxtwitter(url: str, timeout: int, proxy_url: str | None) -> ExtractResult | None:
    """Secondary fallback for X.com / Twitter via public VxTwitter API."""
    m = _X_STATUS_RE.match(url.strip())
    if not m:
        return None
    user, status_id = m.groups()
    api_url = f"https://api.vxtwitter.com/{user}/status/{status_id}"
    client = SmartHttpClient(timeout=timeout, proxy_url=proxy_url)
    try:
        resp = client.get(api_url)
        if resp.status_code != 200:
            return None
        import json

        data = json.loads(resp.text)
        media_items = data.get("media_extended") or []
        formats: list[MediaFormat] = []
        thumb = None
        duration = None
        for idx, item in enumerate(media_items, start=1):
            if str(item.get("type", "")).lower() not in {"video", "gif"}:
                continue
            vurl = str(item.get("url") or "").strip()
            if not vurl:
                continue
            thumb = thumb or item.get("thumbnail_url")
            dur_ms = item.get("duration_millis")
            if dur_ms and not duration:
                duration = float(dur_ms) / 1000.0
            size_obj = item.get("size") or {}
            w = size_obj.get("width")
            h = size_obj.get("height")
            q_label_h = min(int(w), int(h)) if (w and h) else (int(h) if h else None)
            formats.append(
                MediaFormat(
                    format_id=f"vxtwitter-{idx}",
                    url=vurl,
                    ext="mp4",
                    quality=f"{q_label_h}p" if q_label_h else "Original",
                    width=int(w) if w else None,
                    height=int(h) if h else None,
                    protocol="hls" if ".m3u8" in vurl.lower() else "http",
                    has_audio=True,
                    source_engine="vxtwitter-fallback",
                    note="X.com video via VxTwitter",
                )
            )
        if not formats:
            return None
        author = data.get("user_screen_name") or user
        title = (data.get("text") or f"X post by @{author}")[:120]
        return ExtractResult(
            source_url=url,
            title=title,
            platform="x",
            extractor="vxtwitter-fallback",
            thumbnail=thumb,
            duration=duration,
            uploader=f"@{author}",
            formats=formats,
            engines_tried=["vxtwitter-fallback"],
        )
    except Exception:
        return None
    finally:
        client.close()


def _fallback_reddit_json(url: str, timeout: int, proxy_url: str | None) -> ExtractResult | None:
    """Fallback for Reddit posts via Reddit JSON endpoint."""
    client = SmartHttpClient(timeout=timeout, proxy_url=proxy_url)
    try:
        clean = url.split("?", 1)[0].rstrip("/")
        json_url = f"{clean}/.json"
        resp = client.get(json_url, headers={"Accept": "application/json"})
        if resp.status_code != 200 or not resp.text.startswith("["):
            return None
        import json

        payload = json.loads(resp.text)
        post = payload[0]["data"]["children"][0]["data"]
        title = post.get("title") or "Reddit Video"
        uploader = post.get("author")
        thumb = post.get("thumbnail") if str(post.get("thumbnail", "")).startswith("http") else None

        media = post.get("secure_media") or post.get("media") or {}
        rv = media.get("reddit_video") or {}
        formats: list[MediaFormat] = []
        if rv.get("fallback_url"):
            formats.append(
                MediaFormat(
                    format_id="reddit-fallback-mp4",
                    url=str(rv["fallback_url"]),
                    ext="mp4",
                    quality=f"{rv.get('height')}p" if rv.get("height") else "MP4",
                    width=rv.get("width"),
                    height=rv.get("height"),
                    protocol="http",
                    is_video_only=True,
                    has_audio=False,
                    source_engine="reddit-json-fallback",
                    note="Reddit video stream (no audio)",
                )
            )
        if rv.get("hls_url"):
            formats.append(
                MediaFormat(
                    format_id="reddit-hls",
                    url=str(rv["hls_url"]),
                    ext="mp4",
                    quality="HLS (with audio)",
                    width=rv.get("width"),
                    height=rv.get("height"),
                    protocol="hls",
                    has_audio=True,
                    source_engine="reddit-json-fallback",
                    note="Reddit HLS stream",
                )
            )
        if not formats:
            return None
        return ExtractResult(
            source_url=url,
            title=title,
            platform="reddit",
            extractor="reddit-json-fallback",
            thumbnail=thumb,
            duration=float(rv["duration"]) if rv.get("duration") else None,
            uploader=f"u/{uploader}" if uploader else None,
            formats=sorted(formats, key=lambda f: f.score(), reverse=True),
            engines_tried=["reddit-json-fallback"],
        )
    except Exception:
        return None
    finally:
        client.close()


def extract_with_ytdlp(
    url: str,
    timeout: int = 25,
    proxy_url: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> tuple[ExtractResult | None, str]:
    """Run yt-dlp extraction. Returns (ExtractResult | None, extractor_key)."""
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": min(timeout, 20),
        "http_headers": {
            "User-Agent": DEFAULT_USER_AGENT,
            **(custom_headers or {}),
        },
    }
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    extractor_key = ""
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None, ""
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info)
            extractor_key = str(info.get("extractor_key") or info.get("extractor") or "")
            formats = _parse_ytdlp_formats(info)
            if not formats:
                return None, extractor_key

            return (
                ExtractResult(
                    source_url=url,
                    title=str(info.get("title") or "Video"),
                    platform=_classify_platform(url, extractor_key),
                    extractor=f"ytdlp:{extractor_key or 'auto'}",
                    thumbnail=info.get("thumbnail"),
                    duration=float(info["duration"]) if info.get("duration") else None,
                    uploader=info.get("uploader") or info.get("channel"),
                    formats=sorted(formats, key=lambda f: f.score(), reverse=True),
                    engines_tried=[f"ytdlp:{extractor_key or 'auto'}"],
                ),
                extractor_key,
            )
    except Exception:
        platform = _classify_platform(url)
        if platform == "x":
            fx = _fallback_fxtwitter(url, timeout=timeout, proxy_url=proxy_url)
            if fx:
                return fx, "fxtwitter"
            vx = _fallback_vxtwitter(url, timeout=timeout, proxy_url=proxy_url)
            if vx:
                return vx, "vxtwitter"
        elif platform == "reddit":
            rj = _fallback_reddit_json(url, timeout=timeout, proxy_url=proxy_url)
            if rj:
                return rj, "reddit-json"
        return None, ""
