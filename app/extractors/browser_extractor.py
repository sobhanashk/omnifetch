"""Optional Playwright headless browser network-sniffer for JS-heavy players."""

from __future__ import annotations

from urllib.parse import urlparse

from app.extractors.hls_parser import parse_m3u8
from app.extractors.http_client import DEFAULT_USER_AGENT, SmartHttpClient
from app.models import ExtractResult, MediaFormat
from app.security import validate_public_url

try:
    from playwright.sync_api import sync_playwright  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    sync_playwright = None


def is_playwright_available() -> bool:
    """Return True if playwright package is importable."""
    return sync_playwright is not None


def extract_with_browser(
    url: str,
    timeout: int = 25,
    proxy_url: str | None = None,
) -> ExtractResult | None:
    """Open URL in headless Chromium, click player, and sniff network media streams."""
    if sync_playwright is None:
        return None

    ok, _ = validate_public_url(url)
    if not ok:
        return None

    captured: dict[str, dict[str, str]] = {}
    page_title = "Video"

    try:
        with sync_playwright() as p:
            launch_kwargs: dict[str, object] = {
                "headless": True,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            if proxy_url:
                launch_kwargs["proxy"] = {"server": proxy_url}

            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(user_agent=DEFAULT_USER_AGENT, ignore_https_errors=False)
            page = context.new_page()

            def _on_response(response) -> None:  # type: ignore[no-untyped-def]
                try:
                    r_url = response.url
                    headers = response.headers
                    ct = headers.get("content-type", "").lower()
                    low = r_url.lower()
                    is_media = (
                        ".m3u8" in low
                        or ".mpd" in low
                        or any(low.split("?", 1)[0].endswith(ext) for ext in (".mp4", ".webm", ".mkv", ".mov"))
                        or any(k in ct for k in ("mpegurl", "dash+xml", "video/"))
                    )
                    if is_media and r_url.startswith(("http://", "https://")) and "preview" not in low:
                        captured[r_url] = {
                            "ct": ct,
                            "referer": response.request.headers.get("referer", url),
                        }
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            page.wait_for_timeout(2500)
            page_title = page.title() or page_title

            # Try clicking common play overlays to trigger lazy-loaded streams.
            for selector in (
                "button[aria-label*='Play' i]",
                ".vjs-big-play-button",
                ".jw-display-icon-container",
                ".plyr__control--overlaid",
                "video",
            ):
                try:
                    loc = page.locator(selector).first
                    if loc.is_visible(timeout=400):
                        loc.click(timeout=800)
                        page.wait_for_timeout(1500)
                except Exception:
                    pass

            # Also collect <video>/<source> src from live DOM & frames.
            for frame in page.frames:
                try:
                    srcs = frame.eval_on_selector_all(
                        "video, video source, source",
                        "els => els.map(e => e.src || e.getAttribute('src') || '').filter(Boolean)",
                    )
                    for s in srcs:
                        if isinstance(s, str) and s.startswith(("http://", "https://")):
                            captured.setdefault(s, {"ct": "", "referer": frame.url or url})
                except Exception:
                    pass

            browser.close()
    except Exception:
        return None

    if not captured:
        return None

    client = SmartHttpClient(timeout=timeout, proxy_url=proxy_url)
    formats: list[MediaFormat] = []
    try:
        for idx, (m_url, meta) in enumerate(captured.items(), start=1):
            low = m_url.lower()
            ct = meta.get("ct", "")
            req_headers = {"Referer": meta.get("referer") or url}
            if ".m3u8" in low or "mpegurl" in ct:
                try:
                    resp = client.get(m_url, referer=req_headers["Referer"], timeout=10)
                    variants = parse_m3u8(resp.url, resp.text, headers=req_headers, source_engine="playwright")
                    if variants:
                        formats.extend(variants)
                        continue
                except Exception:
                    pass
                formats.append(
                    MediaFormat(
                        format_id=f"pw-hls-{idx}",
                        url=m_url,
                        ext="mp4",
                        quality="HLS",
                        protocol="hls",
                        has_audio=True,
                        source_engine="playwright",
                        headers=req_headers,
                    )
                )
            elif ".mpd" in low or "dash+xml" in ct:
                formats.append(
                    MediaFormat(
                        format_id=f"pw-dash-{idx}",
                        url=m_url,
                        ext="mp4",
                        quality="DASH",
                        protocol="dash",
                        has_audio=True,
                        source_engine="playwright",
                        headers=req_headers,
                    )
                )
            else:
                formats.append(
                    MediaFormat(
                        format_id=f"pw-mp4-{idx}",
                        url=m_url,
                        ext="mp4",
                        quality="Browser Sniffed",
                        protocol="http",
                        has_audio=True,
                        source_engine="playwright",
                        headers=req_headers,
                    )
                )
    finally:
        client.close()

    return ExtractResult(
        source_url=url,
        title=page_title,
        platform=urlparse(url).hostname or "web",
        extractor="playwright",
        formats=sorted(formats, key=lambda f: f.score(), reverse=True),
        engines_tried=["playwright"],
    )
