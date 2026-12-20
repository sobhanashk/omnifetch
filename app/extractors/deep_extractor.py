"""Deep webpage, script, JSON-LD, iframe, and HLS/DASH extractor for arbitrary sites."""

from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from app.extractors.hls_parser import estimate_m3u8_duration, parse_mpd, parse_m3u8
from app.extractors.host_resolvers import resolve_third_party_host
from app.extractors.http_client import SmartHttpClient
from app.extractors.js_unpacker import expand_script_variants
from app.models import ExtractResult, HostOption, MediaFormat
from app.security import validate_public_url


_MEDIA_URL_RE = re.compile(
    r"""(?P<url>(?:https?:)?//[^\s"'<>\\`]+?\.(?:m3u8|mpd|mp4|webm|mkv|mov|m4v|flv)(?:\?[^\s"'<>\\`]*)?)""",
    re.IGNORECASE,
)

_QUOTED_REL_MEDIA_RE = re.compile(
    r"""(['"])(?P<url>/[^'"\s<>\\]+?\.(?:m3u8|mpd|mp4|webm|mkv|mov|m4v|flv)(?:\?[^'"\s<>\\]*)?)\1""",
    re.IGNORECASE,
)

_PLAYER_EMBED_URL_RE = re.compile(
    r"""(?:embedUrl|embed_url|iframe_url|playerUrl|player_url|video_iframe|\bSRC)\s*[:=]\s*(['"])((?:https?:)?//[^'"]+|/[^'"]+)\1""",
    re.IGNORECASE,
)

_SKIP_URL_SUBSTRINGS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".css",
    ".js?",
    ".woff",
    "preview",
    "sprite",
    "storyboard",
    "doubleclick",
    "googlesyndication",
    "google-analytics",
    "vast",
    "vpaid",
    "adserver",
)

_SKIP_IFRAME_HOSTS = (
    "googletagmanager.com",
    "googlesyndication.com",
    "doubleclick.net",
    "facebook.com/plugins",
    "platform.twitter.com/widgets",
    "disqus.com",
    "recaptcha",
    "hcaptcha",
    "challenges.cloudflare.com",
)

_KNOWN_HOST_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("dood", "DoodStream"),
    ("d000d", "DoodStream"),
    ("ds2play", "DoodStream"),
    ("do7go", "DoodStream"),
    ("dooood", "DoodStream"),
    ("streamtape", "Streamtape"),
    ("shavetape", "Streamtape"),
    ("advertape", "Streamtape"),
    ("mixdrop", "Mixdrop"),
    ("filemoon", "Filemoon"),
    ("moonplayer", "Filemoon"),
    ("streamwish", "StreamWish"),
    ("vidhide", "Vidhide"),
    ("vidoza", "Vidoza"),
    ("videzz", "Vidoza"),
    ("voe.", "VOE"),
    ("lulustream", "LuluStream"),
    ("lulu", "LuluStream"),
    ("mp4upload", "Mp4Upload"),
    ("sendvid", "SendVid"),
    ("ok.ru", "OK.ru"),
    ("vk.com", "VK"),
    ("sibnet", "Sibnet"),
    ("upstream", "Upstream"),
    ("filelions", "FileLions"),
    ("vidmoly", "Vidmoly"),
    ("uqload", "Uqload"),
    ("vidguard", "VidGuard"),
    ("vtube", "VTube"),
    ("serverhoss", "ServerHoss"),
    ("vidoy", "Vidoy"),
)

_HOST_LABEL_ALIASES: dict[str, str] = {
    "dd": "DoodStream",
    "dood": "DoodStream",
    "doodstream": "DoodStream",
    "st": "Streamtape",
    "streamtape": "Streamtape",
    "md": "Mixdrop",
    "mixdrop": "Mixdrop",
    "fm": "Filemoon",
    "filemoon": "Filemoon",
    "sw": "StreamWish",
    "streamwish": "StreamWish",
    "vh": "Vidhide",
    "vidhide": "Vidhide",
    "voe": "VOE",
    "vidoza": "Vidoza",
    "vz": "Vidoza",
    "lulu": "LuluStream",
    "lulustream": "LuluStream",
    "mp4upload": "Mp4Upload",
    "ok": "OK.ru",
    "ok.ru": "OK.ru",
    "vk": "VK",
}

_ONCLICK_URL_RE = re.compile(r"""['"]((?:https?:)?//[^'"\s<>]+|/[^'"\s<>]+)['"]""")


def _identify_host_provider(url: str, label_text: str) -> tuple[str | None, str]:
    """Match a URL or button label to a known 3rd-party video host provider."""
    host = (urlparse(url).hostname or "").lower()
    path = (urlparse(url).path or "").lower()
    for needle, provider in _KNOWN_HOST_PROVIDERS:
        if needle in host:
            clean_label = label_text.strip()
            display = f"{provider} ({clean_label})" if clean_label and clean_label.lower() != provider.lower() and len(clean_label) <= 24 else provider
            return provider, display

    norm_label = re.sub(r"\s+", " ", label_text.strip()).lower()
    if norm_label in _HOST_LABEL_ALIASES:
        provider = _HOST_LABEL_ALIASES[norm_label]
        display = f"{provider} ({label_text.strip()})" if norm_label != provider.lower() else provider
        return provider, display

    if any(k in norm_label for k in ("server ", "mirror", "player ", "embed", "stream ")) and (
        "/e/" in path or "/embed" in path or "/player" in path or host != ""
    ):
        return "embed", label_text.strip()[:30]

    return None, ""


def _extract_host_buttons(soup: BeautifulSoup, page_url: str) -> list[HostOption]:
    """Discover hidden/clickable 3rd-party host buttons (e.g. DoodStream, DD, Streamtape, Mixdrop)."""
    hosts: list[HostOption] = []
    seen_urls: set[str] = set()
    page_host = (urlparse(page_url).hostname or "").lower()

    for elem in soup.find_all(["a", "button", "li", "div", "span", "option"]):
        label = elem.get_text(" ", strip=True)
        if len(label) > 60:
            label = ""

        raw_candidates: list[str] = []
        for attr in ("data-embed", "data-iframe", "data-player", "data-video", "data-url", "data-src", "data-link", "data-server", "value", "href"):
            val = elem.get(attr)
            if isinstance(val, str) and val.strip():
                raw_candidates.append(val.strip())

        onclick = elem.get("onclick")
        if isinstance(onclick, str) and onclick.strip():
            raw_candidates.extend(_ONCLICK_URL_RE.findall(onclick))

        for raw in raw_candidates:
            if raw.startswith(("#", "javascript:", "mailto:")):
                continue
            norm = _normalize_candidate_url(raw, page_url)
            if not norm or norm == page_url or norm in seen_urls:
                continue
            low = norm.lower()
            if any(skip in low for skip in _SKIP_IFRAME_HOSTS):
                continue
            provider, display_name = _identify_host_provider(norm, label)
            if not provider:
                continue
            # Avoid picking normal navigation links on the same domain unless they look like embeds/players.
            cand_host = (urlparse(norm).hostname or "").lower()
            if cand_host == page_host and not any(k in low for k in ("/e/", "/embed", "/player", "server=", "mirror=")):
                continue
            ok, _ = validate_public_url(norm, resolve_dns=False)
            if not ok:
                continue
            seen_urls.add(norm)
            hosts.append(HostOption(name=display_name, url=norm, provider=provider, referer=page_url))
            break

    return hosts[:12]


def _normalize_candidate_url(raw: str, base_url: str) -> str | None:
    cleaned = raw.strip().strip("\\").replace("\\/", "/")
    if not cleaned or cleaned.startswith("data:") or cleaned.startswith("blob:"):
        return None
    if cleaned.startswith("//"):
        scheme = urlparse(base_url).scheme or "https"
        cleaned = f"{scheme}:{cleaned}"
    elif cleaned.startswith("/"):
        cleaned = urljoin(base_url, cleaned)
    if not cleaned.startswith(("http://", "https://")):
        return None
    lower = cleaned.lower()
    if any(bad in lower for bad in _SKIP_URL_SUBSTRINGS):
        return None
    return cleaned


def _infer_protocol_and_ext(url: str) -> tuple[str, str]:
    lower = url.lower().split("?", 1)[0]
    if lower.endswith(".m3u8") or ".m3u8" in url.lower():
        return "hls", "mp4"
    if lower.endswith(".mpd") or ".mpd" in url.lower():
        return "dash", "mp4"
    for ext in ("mp4", "webm", "mkv", "mov", "m4v", "flv"):
        if lower.endswith(f".{ext}"):
            return "http", ext
    return "http", "mp4"


def _parse_iso_duration(val: str | None) -> float | None:
    if not val:
        return None
    if str(val).isdigit():
        return float(val)
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", str(val).strip())
    if not m:
        return None
    h, mins, secs = m.groups()
    return (int(h or 0) * 3600) + (int(mins or 0) * 60) + float(secs or 0)


def _extract_metadata(soup: BeautifulSoup, page_url: str) -> tuple[str | None, str | None, float | None, list[str]]:
    """Extract title, thumbnail, duration, and JSON-LD embed/content URLs."""
    title = None
    thumb = None
    duration = None
    extra_urls: list[str] = []

    og_title = soup.find("meta", attrs={"property": "og:title"}) or soup.find("meta", attrs={"name": "twitter:title"})
    if og_title and og_title.get("content"):
        title = str(og_title["content"]).strip()
    elif soup.title and soup.title.string:
        title = soup.title.string.strip()

    og_img = soup.find("meta", attrs={"property": "og:image"}) or soup.find("meta", attrs={"name": "twitter:image"})
    if og_img and og_img.get("content"):
        thumb = urljoin(page_url, str(og_img["content"]).strip())

    for prop in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content"):
            extra_urls.append(str(tag["content"]).strip())

    for ld_script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = ld_script.string or ld_script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop(0)
            if not isinstance(item, dict):
                continue
            if "@graph" in item and isinstance(item["@graph"], list):
                stack.extend(item["@graph"])
            item_type = str(item.get("@type", "")).lower()
            if "video" in item_type or "contentUrl" in item or "embedUrl" in item:
                title = title or item.get("name")
                if not thumb and isinstance(item.get("thumbnailUrl"), str):
                    thumb = urljoin(page_url, item["thumbnailUrl"])
                duration = duration or _parse_iso_duration(item.get("duration"))
                for key in ("contentUrl", "embedUrl"):
                    val = item.get(key)
                    if isinstance(val, str):
                        extra_urls.append(val)

    return title, thumb, duration, extra_urls


def _extract_dom_candidates(soup: BeautifulSoup, base_url: str) -> tuple[list[str], list[str]]:
    """Return (media_urls, iframe_urls) from DOM tags and data attributes."""
    media_urls: list[str] = []
    iframe_urls: list[str] = []

    for video in soup.find_all("video"):
        for attr in ("src", "data-src", "data-video", "data-hls", "data-mp4", "data-file"):
            if video.get(attr):
                media_urls.append(str(video[attr]))
        for source in video.find_all("source"):
            for attr in ("src", "data-src"):
                if source.get(attr):
                    media_urls.append(str(source[attr]))

    for source in soup.find_all("source"):
        if source.get("src"):
            media_urls.append(str(source["src"]))

    # Generic elements carrying data-video / data-hls / data-file / data-embed
    for elem in soup.find_all(True):
        for attr in ("data-video", "data-hls", "data-m3u8", "data-mp4", "data-file", "data-stream"):
            val = elem.get(attr)
            if isinstance(val, str) and val.strip():
                media_urls.append(val.strip())
        for attr in ("data-embed", "data-iframe", "data-player"):
            val = elem.get(attr)
            if isinstance(val, str) and val.strip():
                iframe_urls.append(val.strip())

    for frame in soup.find_all(["iframe", "embed", "frame"]):
        for attr in ("src", "data-src", "data-lazy-src", "data-url"):
            val = frame.get(attr)
            if isinstance(val, str) and val.strip():
                iframe_urls.append(val.strip())
                break

    return media_urls, iframe_urls


def _scan_text_for_urls(raw_text: str, base_url: str) -> tuple[list[str], list[str]]:
    """Scan raw/unpacked JS and HTML for media URLs and embed iframe URLs."""
    media_urls: list[str] = []
    iframe_urls: list[str] = []
    for variant in expand_script_variants(raw_text):
        for m in _MEDIA_URL_RE.finditer(variant):
            media_urls.append(m.group("url"))
        for m in _QUOTED_REL_MEDIA_RE.finditer(variant):
            media_urls.append(m.group("url"))
        for m in _PLAYER_EMBED_URL_RE.finditer(variant):
            iframe_urls.append(m.group(2))
    return media_urls, iframe_urls


def _expand_manifest_if_needed(
    fmt: MediaFormat,
    client: SmartHttpClient,
    seen_manifests: set[str],
) -> list[MediaFormat]:
    """Fetch .m3u8 or .mpd manifest to enumerate resolutions and confirm reachability."""
    if fmt.url in seen_manifests:
        return []
    seen_manifests.add(fmt.url)

    referer = fmt.headers.get("Referer")
    try:
        resp = client.get(fmt.url, referer=referer, headers=fmt.headers, timeout=12)
    except Exception:
        return [fmt]

    if resp.status_code >= 400 or not resp.text:
        return [fmt]

    if fmt.protocol == "hls" and "#EXTM3U" in resp.text:
        variants = parse_m3u8(resp.url, resp.text, headers=fmt.headers, source_engine=fmt.source_engine)
        if variants:
            # Estimate filesize for HLS variants using duration from one media playlist.
            dur = estimate_m3u8_duration(resp.text)
            if dur is None and variants[0].url != resp.url:
                try:
                    sub_resp = client.get(variants[0].url, referer=referer, headers=fmt.headers, timeout=8)
                    if sub_resp.status_code < 400 and "#EXTINF:" in sub_resp.text:
                        dur = estimate_m3u8_duration(sub_resp.text)
                except Exception:
                    pass
            if dur:
                for v in variants:
                    if not v.filesize and v.tbr:
                        v.filesize = int((v.tbr * 1000.0 / 8.0) * dur)

            # Keep master playlist as a fallback/auto option plus all resolved variants.
            auto_fmt = MediaFormat(
                format_id=f"{fmt.format_id}-auto",
                url=resp.url,
                ext="mp4",
                quality="Auto (HLS Master)",
                protocol="hls",
                has_audio=True,
                source_engine=fmt.source_engine,
                headers=fmt.headers,
                note="Adaptive HLS master playlist",
            )
            return variants + [auto_fmt]

    if fmt.protocol == "dash" and "<MPD" in resp.text:
        variants = parse_mpd(resp.url, resp.text, headers=fmt.headers, source_engine=fmt.source_engine)
        if variants:
            return variants

    return [fmt]


def extract_deep(
    url: str,
    timeout: int = 25,
    proxy_url: str | None = None,
    custom_headers: dict[str, str] | None = None,
    max_depth: int = 3,
    max_iframes_per_page: int = 8,
) -> ExtractResult:
    """Recursively crawl webpage, unpack JS, resolve embeds/iframes, and expand HLS/DASH."""
    result = ExtractResult(
        source_url=url,
        platform=urlparse(url).hostname or "web",
        extractor="deep-extractor",
        engines_tried=["deep-extractor"],
    )

    client = SmartHttpClient(timeout=timeout, proxy_url=proxy_url)
    visited_pages: set[str] = set()
    seen_media_urls: set[str] = set()
    seen_manifests: set[str] = set()
    discovered: list[MediaFormat] = []

    def _add_candidate(candidate_url: str, referer: str, engine: str = "deep-html", note: str = "") -> None:
        normalized = _normalize_candidate_url(candidate_url, referer)
        if not normalized or normalized in seen_media_urls:
            return
        ok, _ = validate_public_url(normalized)
        if not ok:
            return
        seen_media_urls.add(normalized)
        proto, ext = _infer_protocol_and_ext(normalized)
        req_headers = dict(custom_headers or {})
        req_headers["Referer"] = referer
        fmt = MediaFormat(
            format_id=f"{engine}-{len(discovered) + 1}",
            url=normalized,
            ext=ext,
            quality="HLS" if proto == "hls" else ("DASH" if proto == "dash" else "Direct"),
            protocol=proto,
            has_audio=True,
            source_engine=engine,
            headers=req_headers,
            note=note or f"Found via {engine}",
        )
        if proto in {"hls", "dash"} and len(seen_manifests) < 6:
            expanded = _expand_manifest_if_needed(fmt, client, seen_manifests)
            for item in expanded:
                if item.url not in seen_media_urls or item.url == fmt.url:
                    seen_media_urls.add(item.url)
                    discovered.append(item)
        else:
            discovered.append(fmt)

    def _crawl(page_url: str, referer: str | None, depth: int) -> None:
        if depth > max_depth or page_url in visited_pages:
            return
        ok, reason = validate_public_url(page_url)
        if not ok:
            result.warnings.append(f"Blocked URL {page_url}: {reason}")
            return
        visited_pages.add(page_url)

        try:
            resp = client.get(page_url, referer=referer, headers=custom_headers)
        except Exception as exc:
            result.warnings.append(f"Fetch failed for {page_url}: {exc}")
            return

        if resp.status_code >= 400:
            result.warnings.append(f"HTTP {resp.status_code} on {page_url}")
            if not resp.text:
                return

        ct = resp.content_type.lower()
        # Direct video or playlist URL passed straight as input!
        if any(k in ct for k in ("mpegurl", "x-mpegurl")):
            variants = parse_m3u8(resp.url, resp.text, headers={"Referer": referer or resp.url}, source_engine="direct-hls")
            discovered.extend(variants)
            return
        if "dash+xml" in ct:
            discovered.extend(parse_mpd(resp.url, resp.text, headers={"Referer": referer or resp.url}, source_engine="direct-dash"))
            return
        if ct.startswith("video/") or ct.startswith("audio/"):
            ext = ct.split("/", 1)[-1].split(";")[0].replace("quicktime", "mov")
            discovered.append(
                MediaFormat(
                    format_id="direct-media",
                    url=resp.url,
                    ext=ext if len(ext) <= 5 else "mp4",
                    quality="Direct",
                    protocol="http",
                    has_audio=True,
                    source_engine="direct-http",
                    headers={"Referer": referer} if referer else {},
                )
            )
            return

        soup = BeautifulSoup(resp.text, "lxml")
        title, thumb, duration, meta_urls = _extract_metadata(soup, resp.url)
        if depth == 0:
            if title:
                result.title = title
            if thumb:
                result.thumbnail = thumb
            if duration:
                result.duration = duration
            # Discover clickable/hidden 3rd-party host buttons (DoodStream, DD, Streamtape, Mixdrop, etc.)
            for host_opt in _extract_host_buttons(soup, resp.url):
                if all(h.url != host_opt.url for h in result.hosts):
                    result.hosts.append(host_opt)

        # 1. Try specialized 3rd-party host resolvers on this page/embed.
        host_formats = resolve_third_party_host(resp.url, resp.text, client)
        for hf in host_formats:
            if hf.url not in seen_media_urls:
                seen_media_urls.add(hf.url)
                if hf.protocol in {"hls", "dash"} and len(seen_manifests) < 6:
                    discovered.extend(_expand_manifest_if_needed(hf, client, seen_manifests))
                else:
                    discovered.append(hf)

        # 2. Extract DOM tags, metadata URLs, and raw/unpacked script URLs.
        dom_media, dom_iframes = _extract_dom_candidates(soup, resp.url)
        script_media, script_iframes = _scan_text_for_urls(resp.text, resp.url)

        for cand in [*meta_urls, *dom_media, *script_media]:
            low_cand = cand.lower().split("?", 1)[0]
            if any(low_cand.endswith(ext) for ext in (".m3u8", ".mpd", ".mp4", ".webm", ".mkv", ".mov", ".m4v", ".flv")):
                _add_candidate(cand, resp.url, engine="deep-iframe" if depth > 0 else "deep-html")
            elif cand in meta_urls and depth < max_depth:
                norm_meta = _normalize_candidate_url(cand, resp.url)
                if norm_meta and norm_meta not in visited_pages:
                    dom_iframes.append(norm_meta)

        # 3. Recurse into iframes / embeds.
        iframe_queue: list[str] = []
        for raw_frame in [*dom_iframes, *script_iframes]:
            norm_frame = _normalize_candidate_url(raw_frame, resp.url)
            if not norm_frame or norm_frame in visited_pages:
                continue
            low = norm_frame.lower()
            if any(skip in low for skip in _SKIP_IFRAME_HOSTS):
                continue
            if norm_frame not in iframe_queue:
                iframe_queue.append(norm_frame)

        for frame_url in iframe_queue[:max_iframes_per_page]:
            _crawl(frame_url, referer=resp.url, depth=depth + 1)

    try:
        _crawl(url, referer=None, depth=0)
        # If no direct streams found and exactly 1 hidden 3rd-party host button was detected, crawl it automatically.
        if not discovered and len(result.hosts) == 1:
            _crawl(result.hosts[0].url, referer=result.hosts[0].referer or url, depth=1)
        # Fallback: many file-host sites expose /d/<id> (download) and /e/<id> (embed player).
        if not discovered and not result.hosts:
            parsed_in = urlparse(url)
            if re.match(r"^/(?:d|f)/([A-Za-z0-9_-]+)$", parsed_in.path):
                embed_alt = f"{parsed_in.scheme}://{parsed_in.netloc}/e/{parsed_in.path.rsplit('/', 1)[-1]}"
                _crawl(embed_alt, referer=url, depth=0)
    finally:
        client.close()

    # Deduplicate by (url, format_id) keeping richer entries.
    by_url: dict[str, MediaFormat] = {}
    for fmt in discovered:
        existing = by_url.get(fmt.url)
        if not existing or fmt.score() > existing.score():
            by_url[fmt.url] = fmt

    result.formats = sorted(by_url.values(), key=lambda f: f.score(), reverse=True)
    return result
