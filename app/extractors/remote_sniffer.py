"""Remote headless Playwright sniffer client for shared hosts without Chromium."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

from app.config import settings
from app.extractors.hls_parser import parse_m3u8
from app.extractors.http_client import SmartHttpClient
from app.models import ExtractResult, MediaFormat
from app.security import validate_public_url


def extract_with_remote_sniffer(url: str, timeout: int = 35) -> ExtractResult | None:
    """Delegate browser sniffing to an external Playwright microservice."""
    if not settings.remote_sniffer_url:
        return None

    endpoint = settings.remote_sniffer_url
    if not endpoint.endswith("/sniff"):
        endpoint = f"{endpoint}/sniff"

    headers = {"Content-Type": "application/json"}
    if settings.remote_sniffer_token:
        headers["Authorization"] = f"Bearer {settings.remote_sniffer_token}"

    try:
        with httpx.Client(timeout=max(timeout, 95)) as client:
            resp = client.post(endpoint, json={"url": url, "timeout": timeout}, headers=headers)
            if resp.status_code != 200:
                return None
            data = resp.json()
    except Exception:
        return None

    raw_formats = data.get("formats") or []
    if not raw_formats:
        return None

    http_client = SmartHttpClient(timeout=12, proxy_url=settings.proxy_url)
    formats: list[MediaFormat] = []
    seen: set[str] = set()
    try:
        for idx, item in enumerate(raw_formats, start=1):
            m_url = str(item.get("url") or "").strip()
            if not m_url or m_url in seen:
                continue
            ok, _ = validate_public_url(m_url)
            if not ok:
                continue
            seen.add(m_url)

            proto = str(item.get("protocol") or ("hls" if ".m3u8" in m_url.lower() else "http")).lower()
            ext = str(item.get("ext") or "mp4").lower()
            req_headers = {str(k): str(v) for k, v in (item.get("headers") or {}).items() if v}
            req_headers.setdefault("Referer", url)

            if proto == "hls":
                try:
                    pl_resp = http_client.get(m_url, referer=req_headers.get("Referer"), headers=req_headers, timeout=10)
                    variants = parse_m3u8(pl_resp.url, pl_resp.text, headers=req_headers, source_engine="remote-sniffer")
                    if variants:
                        formats.extend(variants)
                        continue
                except Exception:
                    pass

            fs_raw = item.get("filesize")
            filesize = int(fs_raw) if isinstance(fs_raw, (int, float)) and fs_raw > 0 else None
            formats.append(
                MediaFormat(
                    format_id=f"rs-{idx}",
                    url=m_url,
                    ext=ext,
                    quality=str(item.get("quality") or ("HLS" if proto == "hls" else "Sniffed")),
                    filesize=filesize,
                    protocol=proto,
                    has_audio=True,
                    source_engine="remote-sniffer",
                    headers=req_headers,
                    note="Captured via remote browser sniffer",
                )
            )
    finally:
        http_client.close()

    if not formats:
        return None

    return ExtractResult(
        source_url=url,
        title=str(data.get("title") or "Video"),
        platform=urlparse(url).hostname or "web",
        extractor="remote-sniffer",
        thumbnail=data.get("thumbnail"),
        formats=sorted(formats, key=lambda f: f.score(), reverse=True),
        engines_tried=["remote-sniffer"],
    )
