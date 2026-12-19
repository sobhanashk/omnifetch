"""Standalone Playwright Chromium network sniffer microservice for remote cPanel offloading."""

from __future__ import annotations

import hmac
import ipaddress
import os
import socket
from urllib.parse import urlparse

from flask import Flask, jsonify, request
from playwright.sync_api import sync_playwright

app = Flask(__name__)
SNIFFER_TOKEN = os.getenv("SNIFFER_TOKEN", "").strip()
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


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


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "omnifetch-sniffer"})


@app.post("/sniff")
def sniff():
    if SNIFFER_TOKEN:
        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {SNIFFER_TOKEN}"
        if not hmac.compare_digest(auth, expected):
            return jsonify({"error": "Unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    url = str(body.get("url") or "").strip()
    timeout_s = min(max(int(body.get("timeout") or 25), 10), 45)
    if not url or not _is_public_url(url):
        return jsonify({"error": "Invalid or blocked URL"}), 400

    captured: dict[str, dict[str, str]] = {}
    title = "Video"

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
            context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 720})
            page = context.new_page()

            def _on_response(response):
                try:
                    r_url = response.url
                    ct = response.headers.get("content-type", "").lower()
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
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            page.wait_for_timeout(3000)
            title = page.title() or title

            for selector in (
                "button[aria-label*='Play' i]",
                ".vjs-big-play-button",
                ".jw-display-icon-container",
                ".plyr__control--overlaid",
                ".video-link",
                "video",
            ):
                try:
                    loc = page.locator(selector).first
                    if loc.is_visible(timeout=500):
                        loc.click(timeout=1000)
                        page.wait_for_timeout(2000)
                except Exception:
                    pass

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

            cookies = context.cookies()
            cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
            browser.close()
    except Exception as exc:
        return jsonify({"error": str(exc), "formats": []}), 500

    formats = []
    for m_url, meta in captured.items():
        low = m_url.lower()
        ct = meta.get("ct", "")
        proto = "hls" if (".m3u8" in low or "mpegurl" in ct) else ("dash" if ".mpd" in low else "http")
        hdrs = {"Referer": meta.get("referer") or url}
        if cookie_header:
            hdrs["Cookie"] = cookie_header
        formats.append(
            {
                "url": m_url,
                "protocol": proto,
                "ext": "mp4",
                "quality": "HLS" if proto == "hls" else "Sniffed",
                "headers": hdrs,
            }
        )

    return jsonify({"title": title, "formats": formats})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    app.run(host="0.0.0.0", port=port)
