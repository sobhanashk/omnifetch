"""SSRF validation, filename sanitization, and HMAC-signed proxy/file tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import socket
import time
from typing import Any
from urllib.parse import urlparse


_FILENAME_SAFE_RE = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)


def is_ip_public(ip_str: str) -> bool:
    """Return True only if IP address is globally routable."""
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, resolve_dns: bool = True) -> tuple[bool, str]:
    """Validate URL scheme and guard against SSRF into private/internal networks."""
    if not url or not isinstance(url, str):
        return False, "Empty URL."

    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        return False, "Only http:// and https:// URLs are allowed."

    host = parsed.hostname
    if not host:
        return False, "URL has no valid hostname."

    lowered = host.lower()
    if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(".local"):
        return False, "Local hostnames are blocked."

    # Check literal IP host directly.
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        if not is_ip_public(host):
            return False, "Private or loopback IP addresses are blocked."
        return True, ""
    except ValueError:
        pass

    if not resolve_dns:
        return True, ""

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        # Allow extraction attempt to fail naturally with network error if DNS is flaky,
        # unless host resolves to an internal address.
        return True, ""

    for info in infos:
        addr = info[4][0]
        if not is_ip_public(addr):
            return False, f"Resolved IP {addr} is in a restricted range."
    return True, ""


def sanitize_filename(name: str, fallback: str = "video", max_len: int = 100) -> str:
    """Create a filesystem-safe filename stem."""
    cleaned = _FILENAME_SAFE_RE.sub("_", (name or "").strip())
    cleaned = re.sub(r"[_\s]+", " ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def sign_token(payload: dict[str, Any], secret: str) -> str:
    """Sign JSON payload with HMAC-SHA256 into a URL-safe token."""
    body = dict(payload)
    body.setdefault("iat", int(time.time()))
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_token(token: str, secret: str, max_age_seconds: int = 7200) -> dict[str, Any] | None:
    """Verify HMAC-SHA256 token and return decoded payload or None."""
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    iat = payload.get("iat")
    if not isinstance(iat, (int, float)) or (time.time() - iat) > max_age_seconds:
        return None
    return payload
