"""Unified multi-stage video extraction pipeline."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from app.config import settings
from app.extractors.browser_extractor import extract_with_browser, is_playwright_available
from app.extractors.deep_extractor import extract_deep
from app.extractors.http_client import SmartHttpClient
from app.extractors.remote_sniffer import extract_with_remote_sniffer
from app.extractors.ytdlp_extractor import extract_with_ytdlp
from app.models import ExtractResult, MediaFormat
from app.security import sanitize_filename, sign_token, validate_public_url


_KNOWN_PLATFORM_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "x.com",
    "twitter.com",
    "reddit.com",
    "redd.it",
    "v.redd.it",
    "tiktok.com",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "vimeo.com",
    "twitch.tv",
    "dailymotion.com",
    "streamable.com",
    "bilibili.com",
)


def _is_known_platform(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith(f".{d}") for d in _KNOWN_PLATFORM_DOMAINS)


def _probe_missing_sizes(formats: list[MediaFormat]) -> None:
    """Quickly probe Content-Length for top HTTP formats missing filesize."""
    targets = [f for f in formats if f.protocol == "http" and not f.filesize][:6]
    if not targets:
        return

    def _probe_one(fmt: MediaFormat) -> None:
        client = SmartHttpClient(timeout=4, proxy_url=settings.proxy_url)
        try:
            info = client.probe_media(fmt.url, referer=fmt.headers.get("Referer"), headers=fmt.headers)
            if info.get("ok") and isinstance(info.get("filesize"), int):
                fmt.filesize = info["filesize"]
        except Exception:
            pass
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        list(pool.map(_probe_one, targets))


def _attach_proxy_urls(formats: list[MediaFormat], title: str = "video") -> None:
    """Attach signed /api/proxy URLs for direct playback/download bypassing Referer checks."""
    _probe_missing_sizes(formats)
    safe_title = sanitize_filename(title, fallback="video", max_len=80)
    for fmt in formats:
        if fmt.protocol == "ytdlp":
            continue
        token = sign_token(
            {
                "url": fmt.url,
                "headers": fmt.headers,
                "ext": fmt.ext,
                "title": safe_title,
            },
            settings.app_secret,
        )
        fmt.proxy_url = f"/api/proxy?token={token}"


def extract_media(
    url: str,
    deep: bool = True,
    use_browser: bool | None = None,
    custom_headers: dict[str, str] | None = None,
) -> ExtractResult:
    """Run multi-stage extraction: yt-dlp -> deep HTML/JS/iframe -> optional Playwright."""
    cleaned_url = url.strip()
    ok, reason = validate_public_url(cleaned_url)
    if not ok:
        raise ValueError(reason)

    engines_tried: list[str] = []
    warnings: list[str] = []
    known = _is_known_platform(cleaned_url)

    # Stage 1: yt-dlp (primary for known platforms, fast check for any site).
    yt_result, yt_key = extract_with_ytdlp(
        cleaned_url,
        timeout=settings.request_timeout,
        proxy_url=settings.proxy_url,
        custom_headers=custom_headers,
    )
    if yt_result:
        engines_tried.extend(yt_result.engines_tried)
        warnings.extend(yt_result.warnings)
    else:
        engines_tried.append("ytdlp:none")

    # If yt-dlp used a dedicated (non-generic) extractor and found formats, return immediately unless deep forced on unknown site.
    is_dedicated_ytdlp = bool(yt_result and yt_result.formats and yt_key.lower() != "generic")
    if is_dedicated_ytdlp and (known or not deep):
        _attach_proxy_urls(yt_result.formats, yt_result.title)
        return yt_result

    # Stage 2: Deep extractor (JS unpacker + 3rd-party host resolvers + recursive iframes + HLS/DASH expansion).
    deep_result: ExtractResult | None = None
    if deep or not yt_result or not yt_result.formats:
        deep_result = extract_deep(
            cleaned_url,
            timeout=settings.request_timeout,
            proxy_url=settings.proxy_url,
            custom_headers=custom_headers,
        )
        engines_tried.extend(deep_result.engines_tried)
        warnings.extend(deep_result.warnings)

    # Merge yt-dlp + deep_result formats cleanly.
    merged = _merge_results(cleaned_url, yt_result, deep_result, engines_tried, warnings)
    if merged.formats:
        _attach_proxy_urls(merged.formats, merged.title)
        return merged
    # Only return early for host picker when multiple distinct 3rd-party hosts exist;
    # otherwise fall through to Stage 3 (remote-sniffer / Playwright).
    if len(merged.hosts) > 1:
        return merged

    # Stage 3a: Remote headless browser sniffer (for shared hosts like cPanel without Chromium).
    if settings.remote_sniffer_url:
        rs_result = extract_with_remote_sniffer(cleaned_url, timeout=max(settings.request_timeout, 35))
        engines_tried.append("remote-sniffer")
        if rs_result and rs_result.formats:
            rs_result.engines_tried = engines_tried
            rs_result.warnings.extend(warnings)
            _attach_proxy_urls(rs_result.formats, rs_result.title)
            return rs_result

    # Stage 3b: Local Playwright headless browser network sniffer.
    allow_pw = (
        use_browser
        if use_browser is not None
        else settings.enable_playwright in {"auto", "true", "1", "yes", "on"}
    )
    if allow_pw and is_playwright_available():
        pw_result = extract_with_browser(
            cleaned_url,
            timeout=settings.request_timeout,
            proxy_url=settings.proxy_url,
        )
        engines_tried.append("playwright")
        if pw_result and pw_result.formats:
            pw_result.engines_tried = engines_tried
            pw_result.warnings.extend(warnings)
            _attach_proxy_urls(pw_result.formats, pw_result.title)
            return pw_result

    return merged


def _merge_results(
    source_url: str,
    primary: ExtractResult | None,
    secondary: ExtractResult | None,
    engines_tried: list[str],
    warnings: list[str],
) -> ExtractResult:
    if primary and not secondary:
        primary.engines_tried = engines_tried
        return primary
    if secondary and not primary:
        secondary.engines_tried = engines_tried
        return secondary
    if not primary and not secondary:
        return ExtractResult(
            source_url=source_url,
            title="Video",
            platform=urlparse(source_url).hostname or "web",
            extractor="none",
            warnings=warnings,
            engines_tried=engines_tried,
        )

    assert primary is not None and secondary is not None
    by_url: dict[str, MediaFormat] = {}
    for fmt in [*primary.formats, *secondary.formats]:
        existing = by_url.get(fmt.url)
        if not existing or fmt.score() > existing.score():
            by_url[fmt.url] = fmt

    title = primary.title if primary.title and primary.title != "Video" else secondary.title
    hosts_by_url = {h.url: h for h in [*primary.hosts, *secondary.hosts]}
    return ExtractResult(
        source_url=source_url,
        title=title,
        platform=primary.platform if primary.platform != "web" else secondary.platform,
        extractor=f"{primary.extractor}+{secondary.extractor}",
        thumbnail=primary.thumbnail or secondary.thumbnail,
        duration=primary.duration or secondary.duration,
        uploader=primary.uploader or secondary.uploader,
        formats=sorted(by_url.values(), key=lambda f: f.score(), reverse=True),
        hosts=list(hosts_by_url.values()),
        warnings=warnings,
        engines_tried=engines_tried,
    )
