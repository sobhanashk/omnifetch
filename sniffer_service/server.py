"""Standalone Playwright Chromium network sniffer microservice for remote cPanel offloading."""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import socket
import threading
import urllib.request
from urllib.parse import urlparse

from flask import Flask, jsonify, request
from playwright.sync_api import sync_playwright

app = Flask(__name__)
SNIFFER_TOKEN = os.getenv("SNIFFER_TOKEN", "").strip()
_MEDIA_TEXT_RE = re.compile(
    r"""(https?://[^\s"'<>\\`]+?\.(?:m3u8|mpd|mp4|webm|mkv|mov)(?:\?[^\s"'<>\\`]*)?)""",
    re.IGNORECASE,
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_STATIC_AD_DOMAINS: set[str] = {
    "livejasmin.com",
    "vcmdiawe.com",
    "wpadmngr.com",
    "tubecup.net",
    "googlesyndication.com",
    "doubleclick.net",
    "googletagmanager.com",
    "google-analytics.com",
    "exoclick.com",
    "juicyads.com",
    "trafficjunky.com",
    "trafficjunky.net",
    "popads.net",
    "adsterra.com",
    "samletfalco.com",
    "toftcucule.com",
    "nereserv.com",
    "metricswpsh.com",
    "enrtx.com",
}

_AD_HOSTS: set[str] = set(_STATIC_AD_DOMAINS)


def _load_community_ad_hosts() -> None:
    """Load Peter Lowe's public ad-server domain list once at startup (anti-adblock safe stubbing)."""
    url = "https://pgl.yoyo.org/adservers/serverlist.php?hostformat=plain&showintro=0"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
        loaded = {line.strip().lower() for line in text.splitlines() if line.strip() and not line.startswith("#")}
        if loaded:
            _AD_HOSTS.update(loaded)
    except Exception:
        pass


threading.Thread(target=_load_community_ad_hosts, daemon=True).start()


def _is_ad_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    parts = host.split(".")
    for i in range(len(parts) - 1):
        suffix = ".".join(parts[i:])
        if suffix in _AD_HOSTS:
            return True
    return False


def _is_public_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        return True
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _extract_total_size(cl: int, content_range: str) -> int:
    if content_range and "/" in content_range:
        tail = content_range.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    return cl


def _is_media_response(url: str, status: int, ct: str, cl: int, has_cr: bool) -> bool:
    if _is_ad_url(url):
        return False
    low = url.lower()
    if any(bad in low for bad in ("preview", "thumb", "sprite", ".jpg", ".png", ".gif", ".webp", ".svg", ".css", ".woff")):
        return False
    path_only = low.split("?", 1)[0]
    if ".m3u8" in low or ".mpd" in low:
        return True
    if any(path_only.endswith(ext) for ext in (".mp4", ".webm", ".mkv", ".mov", ".m4v", ".flv")):
        return True
    if any(k in ct for k in ("mpegurl", "dash+xml", "video/", "audio/mp4")):
        return True
    if status == 206 and has_cr and "text/" not in ct and "javascript" not in ct:
        return True
    if "octet-stream" in ct and cl >= 500_000:
        return True
    return False


_REMOVE_OVERLAYS_JS = """
() => {
  try {
    document.querySelectorAll('div, a, section, aside, iframe').forEach(el => {
      const style = window.getComputedStyle(el);
      const pos = style.position;
      const z = parseInt(style.zIndex || '0', 10);
      if ((pos === 'fixed' || pos === 'absolute') && z >= 999) {
        if (el.matches('.video-link, [class*="play"], [id*="player"]') || el.querySelector('video, .video-link, .plyr, .video-js, .jwplayer, #videq_iframe, .vv-player')) return;
        const rect = el.getBoundingClientRect();
        if (rect.width >= 200 && rect.height >= 150) {
          const op = parseFloat(style.opacity || '1');
          const bg = style.backgroundColor || '';
          const isTransparent = op < 0.25 || bg === 'rgba(0, 0, 0, 0)' || bg === 'transparent';
          if (isTransparent || el.tagName === 'A') {
            el.style.pointerEvents = 'none';
            el.style.display = 'none';
          }
        }
      }
    });
  } catch (e) {}
}
"""


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "omnifetch-sniffer", "ad_hosts_loaded": len(_AD_HOSTS)})


@app.post("/sniff")
def sniff():
    if SNIFFER_TOKEN:
        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {SNIFFER_TOKEN}"
        if not hmac.compare_digest(auth, expected):
            return jsonify({"error": "Unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    url = str(body.get("url") or "").strip()
    timeout_s = min(max(int(body.get("timeout") or 30), 10), 50)
    debug_mode = bool(body.get("debug", False))
    if not url or not _is_public_url(url):
        return jsonify({"error": "Invalid or blocked URL"}), 400

    captured: dict[str, dict[str, object]] = {}
    debug_responses: list[dict[str, object]] = []
    debug_frames: list[str] = []
    title = "Video"
    cookie_header = ""

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1280, "height": 720},
                locale="en-US",
            )
            # Hide webdriver flag and block JS popups before they spawn.
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                "window.open = () => null;"
            )
            page = context.new_page()

            def _close_popup(new_page):
                if new_page != page:
                    try:
                        new_page.close()
                    except Exception:
                        pass

            context.on("page", _close_popup)

            target_host = (urlparse(url).hostname or "").lower()
            target_root = ".".join(target_host.split(".")[-2:]) if "." in target_host else target_host

            def _route_filter(route):
                try:
                    req = route.request
                    r_url = req.url
                    if _is_ad_url(r_url):
                        # Return 200 empty JS so anti-adblock checks pass while blocking ad scripts.
                        if req.resource_type == "script":
                            route.fulfill(status=200, content_type="application/javascript", body="window.adsbygoogle=[];")
                        else:
                            route.abort()
                        return
                    if req.resource_type in {"image", "font"}:
                        route.abort()
                        return
                    if req.is_navigation_request():
                        is_main = False
                        try:
                            is_main = req.frame == page.main_frame
                        except Exception:
                            is_main = False
                        if is_main:
                            r_host = (urlparse(r_url).hostname or "").lower()
                            if r_host and target_root and not r_host.endswith(target_root) and r_url != url:
                                route.fulfill(status=204, body="")
                                return
                    route.continue_()
                except Exception:
                    try:
                        route.continue_()
                    except Exception:
                        pass

            page.route("**/*", _route_filter)

            def _record_media(m_url: str, ct: str, referer: str, size: int = 0) -> None:
                prev = captured.get(m_url)
                prev_size = int(prev.get("size") or 0) if prev else 0
                if not prev or size > prev_size:
                    captured[m_url] = {
                        "ct": ct or (str(prev.get("ct") or "") if prev else ""),
                        "referer": referer,
                        "size": max(size, prev_size),
                    }

            def _on_response(response):
                try:
                    r_url = response.url
                    if not r_url.startswith(("http://", "https://")):
                        return
                    headers = response.headers
                    ct = headers.get("content-type", "").lower()
                    cl_raw = headers.get("content-length", "")
                    cl = int(cl_raw) if cl_raw.isdigit() else 0
                    cr = headers.get("content-range", "")
                    has_cr = bool(cr)
                    total_size = _extract_total_size(cl, cr)
                    status = response.status

                    if debug_mode and len(debug_responses) < 60:
                        if not any(r_url.lower().split("?", 1)[0].endswith(x) for x in (".css", ".png", ".jpg", ".svg", ".woff2", ".ico")):
                            debug_responses.append({"status": status, "ct": ct[:40], "cl": total_size, "url": r_url[:180]})

                    if _is_media_response(r_url, status, ct, cl, has_cr):
                        _record_media(r_url, ct, response.request.headers.get("referer", url), total_size)
                    elif status == 200 and any(k in ct for k in ("text/html", "application/json")):
                        r_host = (urlparse(r_url).hostname or "").lower()
                        if target_root and r_host.endswith(target_root):
                            try:
                                body_txt = response.text()
                                cleaned_txt = body_txt.replace("\\/", "/")
                                for m in _MEDIA_TEXT_RE.finditer(cleaned_txt):
                                    cand = m.group(1)
                                    if _is_media_response(cand, 200, "", 0, False):
                                        _record_media(cand, "", r_url, 0)
                            except Exception:
                                pass
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            page.wait_for_timeout(3000)
            title = page.title() or title

            play_selectors = (
                ".video-link",
                "button[aria-label*='Play' i]",
                ".vjs-big-play-button",
                ".jw-display-icon-container",
                ".plyr__control--overlaid",
                "video",
            )
            for _round in range(3):
                for frame in list(page.frames):
                    try:
                        frame.evaluate(_REMOVE_OVERLAYS_JS)
                        frame.evaluate(
                            "document.querySelectorAll('video').forEach(v => { try { v.muted = true; v.play(); } catch(e){} })"
                        )
                    except Exception:
                        pass
                    for selector in play_selectors:
                        try:
                            loc = frame.locator(selector).first
                            if loc.is_visible(timeout=200):
                                loc.click(timeout=500, force=True)
                                page.wait_for_timeout(700)
                        except Exception:
                            pass
                try:
                    page.mouse.click(640, 360)
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                for frame in list(page.frames):
                    try:
                        srcs = frame.eval_on_selector_all(
                            "video, video source, source",
                            "els => els.map(e => e.currentSrc || e.src || e.getAttribute('src') || '').filter(Boolean)",
                        )
                        for s in srcs:
                            if isinstance(s, str) and s.startswith(("http://", "https://")) and not _is_ad_url(s):
                                _record_media(s, "video/mp4", frame.url or url, 0)
                    except Exception:
                        pass
                if captured:
                    break

            # Poll up to 10s for late-loading player iframes (exits immediately once a stream is captured).
            for _wait in range(10):
                if captured:
                    break
                page.wait_for_timeout(1000)
                for frame in list(page.frames):
                    try:
                        frame.evaluate(_REMOVE_OVERLAYS_JS)
                        frame.evaluate(
                            "document.querySelectorAll('.video-link, .plyr__control--overlaid, .vjs-big-play-button').forEach(el => { try { el.click(); } catch(e){} });"
                        )
                    except Exception:
                        pass
                    try:
                        vl = frame.locator(".video-link").first
                        if vl.is_visible(timeout=150):
                            vl.click(timeout=400, force=True)
                    except Exception:
                        pass
                    try:
                        frame.evaluate(
                            "document.querySelectorAll('video').forEach(v => { try { v.muted = true; v.play(); } catch(e){} })"
                        )
                        srcs = frame.eval_on_selector_all(
                            "video, video source, source",
                            "els => els.map(e => e.currentSrc || e.src || e.getAttribute('src') || '').filter(Boolean)",
                        )
                        for s in srcs:
                            if isinstance(s, str) and s.startswith(("http://", "https://")) and not _is_ad_url(s):
                                _record_media(s, "video/mp4", frame.url or url, 0)
                        f_html = frame.content().replace("\\/", "/")
                        for m in _MEDIA_TEXT_RE.finditer(f_html):
                            cand = m.group(1)
                            if _is_media_response(cand, 200, "", 0, False):
                                _record_media(cand, "", frame.url or url, 0)
                    except Exception:
                        pass

            for frame in list(page.frames):
                debug_frames.append(frame.url)

            cookies = context.cookies()
            cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
            browser.close()
    except Exception as exc:
        return jsonify({"error": str(exc), "formats": []}), 500

    formats = []
    for m_url, meta in captured.items():
        low = m_url.lower()
        ct = str(meta.get("ct") or "")
        size = int(meta.get("size") or 0)
        proto = "hls" if (".m3u8" in low or "mpegurl" in ct) else ("dash" if ".mpd" in low else "http")
        hdrs = {"Referer": str(meta.get("referer") or url)}
        if cookie_header:
            hdrs["Cookie"] = cookie_header
        formats.append(
            {
                "url": m_url,
                "protocol": proto,
                "ext": "mp4",
                "quality": "HLS" if proto == "hls" else "Sniffed",
                "filesize": size if size > 0 else None,
                "headers": hdrs,
            }
        )

    # Rank HLS/DASH and largest video files first so short ad clips never beat the main video.
    formats.sort(key=lambda f: (1 if f["protocol"] in {"hls", "dash"} else 0, int(f.get("filesize") or 0)), reverse=True)

    out: dict[str, object] = {"title": title, "formats": formats}
    if debug_mode:
        out["debug_frames"] = debug_frames
        out["debug_responses"] = debug_responses
    return jsonify(out)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    app.run(host="0.0.0.0", port=port)
