"""HTTP client with browser TLS impersonation (curl_cffi) and httpx fallback."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

try:
    from curl_cffi import requests as curl_requests  # type: ignore
except Exception:  # pragma: no cover - fallback when curl_cffi unavailable
    curl_requests = None


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class HttpResponse:
    """Normalized HTTP response."""

    url: str
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str = ""


class SmartHttpClient:
    """Session-aware HTTP client preferring curl_cffi Chrome impersonation."""

    def __init__(self, timeout: int = 25, proxy_url: str | None = None) -> None:
        self.timeout = timeout
        self.proxy_url = proxy_url
        self._curl_session: Any = None
        if curl_requests is not None:
            try:
                self._curl_session = curl_requests.Session(impersonate="chrome")
            except Exception:
                self._curl_session = None

        proxies = proxy_url if proxy_url else None
        self._httpx_client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            proxy=proxies,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    def _build_headers(
        self,
        referer: str | None = None,
        extra_headers: dict[str, str] | None = None,
        include_default_ua: bool = True,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept-Language": "en-US,en;q=0.9",
        }
        if include_default_ua:
            headers["User-Agent"] = DEFAULT_USER_AGENT
            headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        if referer:
            headers["Referer"] = referer
        if extra_headers:
            headers.update({k: v for k, v in extra_headers.items() if v})
        return headers

    def get(
        self,
        url: str,
        referer: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> HttpResponse:
        """Fetch URL text with Cloudflare-friendly TLS impersonation when available."""
        req_timeout = timeout or self.timeout

        if self._curl_session is not None:
            try:
                curl_headers = self._build_headers(referer=referer, extra_headers=headers, include_default_ua=False)
                kwargs: dict[str, Any] = {
                    "headers": curl_headers,
                    "timeout": req_timeout,
                    "allow_redirects": True,
                }
                if self.proxy_url:
                    kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
                resp = self._curl_session.get(url, **kwargs)
                if int(resp.status_code) == 403:
                    for alt_profile in ("safari", "edge101"):
                        try:
                            alt_resp = curl_requests.get(url, impersonate=alt_profile, **kwargs)
                            if int(alt_resp.status_code) < 400:
                                resp = alt_resp
                                break
                        except Exception:
                            pass
                resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                return HttpResponse(
                    url=str(resp.url),
                    status_code=int(resp.status_code),
                    text=resp.text or "",
                    headers=resp_headers,
                    content_type=resp_headers.get("content-type", ""),
                )
            except Exception:
                pass

        req_headers = self._build_headers(referer=referer, extra_headers=headers, include_default_ua=True)
        resp = self._httpx_client.get(url, headers=req_headers, timeout=req_timeout)
        resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        return HttpResponse(
            url=str(resp.url),
            status_code=int(resp.status_code),
            text=resp.text or "",
            headers=resp_headers,
            content_type=resp_headers.get("content-type", ""),
        )

    def post(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        referer: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        """Send POST request using active session."""
        req_headers = self._build_headers(referer=referer, extra_headers=headers)
        if self._curl_session is not None:
            try:
                kwargs: dict[str, Any] = {
                    "headers": req_headers,
                    "timeout": self.timeout,
                    "allow_redirects": True,
                }
                if data is not None:
                    kwargs["data"] = data
                if json_body is not None:
                    kwargs["json"] = json_body
                if self.proxy_url:
                    kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
                resp = self._curl_session.post(url, **kwargs)
                resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                return HttpResponse(
                    url=str(resp.url),
                    status_code=int(resp.status_code),
                    text=resp.text or "",
                    headers=resp_headers,
                    content_type=resp_headers.get("content-type", ""),
                )
            except Exception:
                pass

        resp = self._httpx_client.post(url, data=data, json=json_body, headers=req_headers)
        resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        return HttpResponse(
            url=str(resp.url),
            status_code=int(resp.status_code),
            text=resp.text or "",
            headers=resp_headers,
            content_type=resp_headers.get("content-type", ""),
        )

    def probe_media(
        self,
        url: str,
        referer: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Probe remote media URL using tiny Range request (prefers curl_cffi)."""
        if self._curl_session is not None:
            try:
                curl_headers = self._build_headers(referer=referer, extra_headers=headers, include_default_ua=False)
                curl_headers["Range"] = "bytes=0-0"
                kwargs: dict[str, Any] = {
                    "headers": curl_headers,
                    "timeout": 10,
                    "allow_redirects": True,
                }
                if self.proxy_url:
                    kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
                resp = self._curl_session.get(url, **kwargs)
                resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                ct = resp_headers.get("content-type", "").split(";")[0].strip().lower()
                cl_raw = resp_headers.get("content-length")
                cr_raw = resp_headers.get("content-range", "")
                size: int | None = None
                if "/" in cr_raw:
                    tail = cr_raw.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        size = int(tail)
                elif cl_raw and cl_raw.isdigit() and int(resp.status_code) == 200:
                    size = int(cl_raw)
                if int(resp.status_code) in {200, 206}:
                    return {
                        "ok": True,
                        "status_code": int(resp.status_code),
                        "url": str(resp.url),
                        "content_type": ct,
                        "filesize": size,
                    }
            except Exception:
                pass

        req_headers = self._build_headers(referer=referer, extra_headers=headers)
        req_headers["Range"] = "bytes=0-0"
        try:
            resp = self._httpx_client.get(url, headers=req_headers, timeout=10)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            ct = resp_headers.get("content-type", "").split(";")[0].strip().lower()
            cl_raw = resp_headers.get("content-length")
            cr_raw = resp_headers.get("content-range", "")
            size = None
            if "/" in cr_raw:
                tail = cr_raw.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    size = int(tail)
            elif cl_raw and cl_raw.isdigit() and resp.status_code == 200:
                size = int(cl_raw)
            return {
                "ok": resp.status_code in {200, 206},
                "status_code": resp.status_code,
                "url": str(resp.url),
                "content_type": ct,
                "filesize": size,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def close(self) -> None:
        try:
            self._httpx_client.close()
        except Exception:
            pass
        if self._curl_session is not None:
            try:
                self._curl_session.close()
            except Exception:
                pass
