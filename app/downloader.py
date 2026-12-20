"""Media downloader with 6-connection Range resume, 4x retry/refresh, curl_cffi HLS, and live speed."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urljoin

import httpx
import yt_dlp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

try:
    from curl_cffi import requests as curl_requests  # type: ignore
except Exception:  # pragma: no cover
    curl_requests = None

from app.config import settings
from app.extractors.hls_parser import _parse_attr_list
from app.extractors.http_client import DEFAULT_USER_AGENT
from app.security import sanitize_filename, validate_public_url


ProgressCallback = Callable[[float, int, int | None, float | None], None]
CancelCheck = Callable[[], bool]
RefreshCallback = Callable[[], tuple[str, dict[str, str]] | None]


class DownloadCancelledError(RuntimeError):
    """Raised when a user cancels an active download."""


class DownloadTimeoutError(RuntimeError):
    """Raised when a download stalls after all retries."""


class _SpeedTracker:
    """Thread-safe rolling byte/sec speed estimator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_time = time.monotonic()
        self._last_bytes = 0
        self._speed = 0.0

    def update(self, total_downloaded: int) -> float:
        now = time.monotonic()
        with self._lock:
            dt = now - self._last_time
            if dt >= 0.5:
                db = max(0, total_downloaded - self._last_bytes)
                inst = db / dt
                self._speed = inst if self._speed == 0.0 else (self._speed * 0.6 + inst * 0.4)
                self._last_time = now
                self._last_bytes = total_downloaded
            return self._speed


def _make_unique_path(directory: Path, stem: str, ext: str) -> Path:
    safe_stem = sanitize_filename(stem)
    safe_ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    candidate = directory / f"{safe_stem}.{safe_ext}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{safe_stem}_{counter}.{safe_ext}"
        counter += 1
    return candidate


def _build_req_headers(headers: dict[str, str] | None) -> dict[str, str]:
    merged = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        for k, v in headers.items():
            if not v:
                continue
            val = str(v)
            try:
                val.encode("latin-1")
            except UnicodeEncodeError:
                val = quote(val, safe=":/?#[]@!$&'()*+,;=%-")
            merged[str(k)] = val
    return merged


def _sleep_cancelable(seconds: float, cancel_check: CancelCheck | None) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cancel_check and cancel_check():
            raise DownloadCancelledError("Download cancelled by user.")
        time.sleep(min(0.25, max(0.0, end - time.monotonic())))


def _make_default_refresher(source_url: str, format_id: str, protocol: str) -> RefreshCallback:
    """Build a callback that re-extracts source_url when a signed link/cookie expires mid-download."""
    lock = threading.Lock()
    last_refresh = [0.0]
    cached: list[tuple[str, dict[str, str]] | None] = [None]

    def _refresh() -> tuple[str, dict[str, str]] | None:
        with lock:
            now = time.monotonic()
            # Reuse fresh URL if another parallel worker just refreshed within 15s.
            if cached[0] and (now - last_refresh[0]) < 15.0:
                return cached[0]
            try:
                from app.extractors.pipeline import extract_media

                res = extract_media(source_url, deep=True)
                match = next((f for f in res.formats if f.format_id == format_id), None)
                if not match:
                    match = next((f for f in res.formats if f.protocol == protocol), None)
                if not match and res.formats:
                    match = res.formats[0]
                if match:
                    cached[0] = (match.url, _build_req_headers(match.headers))
                    last_refresh[0] = now
                    return cached[0]
            except Exception:
                return None
        return None

    return _refresh


def _probe_range_support(media_url: str, headers: dict[str, str]) -> int | None:
    """Return total byte size if server supports Range requests, else None."""
    probe_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    probe_headers["Range"] = "bytes=0-0"
    try:
        if curl_requests is not None:
            kwargs: dict[str, Any] = {
                "headers": probe_headers,
                "timeout": 12,
                "allow_redirects": True,
                "impersonate": "chrome",
            }
            if settings.proxy_url:
                kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
            resp = curl_requests.get(media_url, **kwargs)
            status = resp.status_code
            cr = resp.headers.get("content-range", "")
        else:
            with httpx.Client(timeout=12, follow_redirects=True, proxy=settings.proxy_url) as client:
                resp = client.get(media_url, headers={**headers, "Range": "bytes=0-0"})
                status = resp.status_code
                cr = resp.headers.get("content-range", "")

        if status == 206 and "/" in cr:
            tail = cr.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                return int(tail)
    except Exception:
        pass
    return None


def _download_http_parallel(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    total_size: int,
    workers: int = 6,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    refresh_cb: RefreshCallback | None = None,
) -> Path:
    """Download file using 6 parallel HTTP Range workers with 4x resume retries and URL refresh."""
    part_size = (total_size + workers - 1) // workers
    ranges: list[tuple[int, int]] = []
    for i in range(workers):
        start = i * part_size
        if start >= total_size:
            break
        end = min(total_size - 1, start + part_size - 1)
        ranges.append((start, end))

    with open(out_path, "wb") as fh:
        fh.seek(total_size - 1)
        fh.write(b"\0")

    state_lock = threading.Lock()
    downloaded_counter = [0]
    speed_tracker = _SpeedTracker()
    shared_target: list[Any] = [media_url, dict(headers)]

    def _fetch_range(byte_range: tuple[int, int]) -> None:
        start, end = byte_range
        pos = start
        max_retries = 4

        for attempt in range(max_retries + 1):
            if cancel_check and cancel_check():
                raise DownloadCancelledError("Download cancelled by user.")
            if pos > end:
                return

            with state_lock:
                cur_url, cur_headers = shared_target[0], dict(shared_target[1])

            try:
                if curl_requests is not None:
                    req_headers = {k: v for k, v in cur_headers.items() if k.lower() != "user-agent"}
                    req_headers["Range"] = f"bytes={pos}-{end}"
                    kwargs: dict[str, Any] = {
                        "headers": req_headers,
                        "timeout": 45,
                        "allow_redirects": True,
                        "stream": True,
                        "impersonate": "chrome",
                    }
                    if settings.proxy_url:
                        kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
                    resp = curl_requests.get(cur_url, **kwargs)
                    if resp.status_code not in {200, 206}:
                        raise RuntimeError(f"Range HTTP {resp.status_code}")
                    with open(out_path, "r+b") as fh:
                        for chunk in resp.iter_content(chunk_size=262144):
                            if cancel_check and cancel_check():
                                raise DownloadCancelledError("Download cancelled by user.")
                            if not chunk:
                                continue
                            remaining = (end - pos) + 1
                            if remaining <= 0:
                                break
                            piece = chunk[:remaining]
                            with state_lock:
                                fh.seek(pos)
                                fh.write(piece)
                                pos += len(piece)
                                downloaded_counter[0] += len(piece)
                                cur = downloaded_counter[0]
                            spd = speed_tracker.update(cur)
                            if progress_cb:
                                progress_cb(min(cur * 100.0 / total_size, 99.0), cur, total_size, spd)
                else:
                    with httpx.Client(timeout=45, follow_redirects=True, proxy=settings.proxy_url) as client:
                        with client.stream("GET", cur_url, headers={**cur_headers, "Range": f"bytes={pos}-{end}"}) as resp:
                            if resp.status_code not in {200, 206}:
                                raise RuntimeError(f"Range HTTP {resp.status_code}")
                            with open(out_path, "r+b") as fh:
                                for chunk in resp.iter_bytes(chunk_size=262144):
                                    if cancel_check and cancel_check():
                                        raise DownloadCancelledError("Download cancelled by user.")
                                    if not chunk:
                                        continue
                                    remaining = (end - pos) + 1
                                    if remaining <= 0:
                                        break
                                    piece = chunk[:remaining]
                                    with state_lock:
                                        fh.seek(pos)
                                        fh.write(piece)
                                        pos += len(piece)
                                        downloaded_counter[0] += len(piece)
                                        cur = downloaded_counter[0]
                                    spd = speed_tracker.update(cur)
                                    if progress_cb:
                                        progress_cb(min(cur * 100.0 / total_size, 99.0), cur, total_size, spd)

                if pos > end:
                    return
                raise RuntimeError("Incomplete range stream (connection dropped early).")
            except (DownloadCancelledError, DownloadTimeoutError):
                raise
            except Exception:
                if attempt >= max_retries:
                    raise
                # Refresh signed URL/cookies on 2nd+ retry in case token expired.
                if attempt >= 1 and refresh_cb:
                    refreshed = refresh_cb()
                    if refreshed:
                        with state_lock:
                            shared_target[0], shared_target[1] = refreshed
                _sleep_cancelable(2.0 * (attempt + 1), cancel_check)

    try:
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            list(pool.map(_fetch_range, ranges))
    except (DownloadCancelledError, DownloadTimeoutError):
        out_path.unlink(missing_ok=True)
        raise

    if progress_cb:
        size = out_path.stat().st_size
        progress_cb(100.0, size, size, speed_tracker.update(size))
    return out_path


def _download_http_stream(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    refresh_cb: RefreshCallback | None = None,
) -> Path:
    total_size = _probe_range_support(media_url, headers)
    if total_size and total_size >= 1024 * 1024:
        try:
            return _download_http_parallel(
                media_url,
                out_path,
                headers,
                total_size,
                workers=6,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                refresh_cb=refresh_cb,
            )
        except (DownloadCancelledError, DownloadTimeoutError):
            out_path.unlink(missing_ok=True)
            raise
        except Exception:
            out_path.unlink(missing_ok=True)

    # Single-stream with Range resume (4 retries + optional URL refresh).
    speed_tracker = _SpeedTracker()
    cur_url = media_url
    cur_headers = dict(headers)
    downloaded = 0
    total = total_size
    max_retries = 4

    try:
        for attempt in range(max_retries + 1):
            if cancel_check and cancel_check():
                raise DownloadCancelledError("Download cancelled by user.")
            req_headers = dict(cur_headers)
            if downloaded > 0:
                req_headers["Range"] = f"bytes={downloaded}-"

            try:
                if curl_requests is not None:
                    curl_hdrs = {k: v for k, v in req_headers.items() if k.lower() != "user-agent"}
                    kwargs: dict[str, Any] = {
                        "headers": curl_hdrs,
                        "timeout": 45,
                        "allow_redirects": True,
                        "stream": True,
                        "impersonate": "chrome",
                    }
                    if settings.proxy_url:
                        kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
                    resp = curl_requests.get(cur_url, **kwargs)
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    resumed = downloaded > 0 and resp.status_code == 206
                    mode = "ab" if resumed else "wb"
                    if not resumed:
                        downloaded = 0
                        cl = resp.headers.get("content-length")
                        if cl and str(cl).isdigit():
                            total = int(cl)
                    with open(out_path, mode) as fh:
                        for chunk in resp.iter_content(chunk_size=262144):
                            if cancel_check and cancel_check():
                                raise DownloadCancelledError("Download cancelled by user.")
                            if not chunk:
                                continue
                            fh.write(chunk)
                            downloaded += len(chunk)
                            spd = speed_tracker.update(downloaded)
                            if progress_cb:
                                pct = (downloaded * 100.0 / total) if total else 0.0
                                progress_cb(min(pct, 99.0), downloaded, total, spd)
                else:
                    with httpx.Client(timeout=45, follow_redirects=True, proxy=settings.proxy_url) as client:
                        with client.stream("GET", cur_url, headers=req_headers) as resp:
                            resp.raise_for_status()
                            resumed = downloaded > 0 and resp.status_code == 206
                            mode = "ab" if resumed else "wb"
                            if not resumed:
                                downloaded = 0
                                cl = resp.headers.get("content-length")
                                if cl and cl.isdigit():
                                    total = int(cl)
                            with open(out_path, mode) as fh:
                                for chunk in resp.iter_bytes(chunk_size=262144):
                                    if cancel_check and cancel_check():
                                        raise DownloadCancelledError("Download cancelled by user.")
                                    if not chunk:
                                        continue
                                    fh.write(chunk)
                                    downloaded += len(chunk)
                                    spd = speed_tracker.update(downloaded)
                                    if progress_cb:
                                        pct = (downloaded * 100.0 / total) if total else 0.0
                                        progress_cb(min(pct, 99.0), downloaded, total, spd)

                if total and downloaded < total:
                    raise RuntimeError(f"Stream ended early ({downloaded}/{total} bytes).")
                break
            except (DownloadCancelledError, DownloadTimeoutError):
                raise
            except Exception:
                if attempt >= max_retries:
                    raise
                if attempt >= 1 and refresh_cb:
                    refreshed = refresh_cb()
                    if refreshed:
                        cur_url, cur_headers = refreshed
                _sleep_cancelable(2.0 * (attempt + 1), cancel_check)
    except (DownloadCancelledError, DownloadTimeoutError):
        out_path.unlink(missing_ok=True)
        raise

    if progress_cb:
        size = out_path.stat().st_size
        progress_cb(100.0, size, size, speed_tracker.update(size))
    return out_path


def _download_hls_ffmpeg(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
) -> Path:
    assert settings.ffmpeg_path is not None
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    cmd = [
        settings.ffmpeg_path,
        "-y",
        "-loglevel",
        "error",
        "-headers",
        header_lines,
        "-i",
        media_url,
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        str(out_path),
    ]
    if progress_cb:
        progress_cb(15.0, 0, None, None)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        cmd_retry = [c for c in cmd if c not in {"-bsf:a", "aac_adtstoasc"}]
        proc = subprocess.run(cmd_retry, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError(proc.stderr.strip() or "ffmpeg HLS download failed")
    if progress_cb:
        size = out_path.stat().st_size
        progress_cb(100.0, size, size, None)
    return out_path


def _decrypt_aes128(data: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    if plain:
        pad = plain[-1]
        if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
            plain = plain[:-pad]
    return plain


def _fetch_bytes_smart(url: str, headers: dict[str, str], timeout: int = 30) -> tuple[str, bytes, str]:
    """Fetch URL bytes preferring curl_cffi Chrome impersonation with httpx fallback."""
    if curl_requests is not None:
        curl_hdrs = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
        kwargs: dict[str, Any] = {
            "headers": curl_hdrs,
            "timeout": timeout,
            "allow_redirects": True,
            "impersonate": "chrome",
        }
        if settings.proxy_url:
            kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
        resp = curl_requests.get(url, **kwargs)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        return str(resp.url), resp.content, resp.text or ""

    with httpx.Client(timeout=timeout, follow_redirects=True, proxy=settings.proxy_url) as client:
        r = client.get(url, headers=headers)
        r.raise_for_status()
        return str(r.url), r.content, r.text


def _parse_hls_media_playlist(
    media_url: str,
    headers: dict[str, str],
) -> tuple[list[tuple[str, tuple[str, bytes | None] | None, int]], dict[str, bytes], bytes]:
    """Resolve HLS master->media playlist, AES keys, and optional fMP4 init segment."""
    playlist_url, _, text = _fetch_bytes_smart(media_url, headers, timeout=30)

    if "#EXT-X-STREAM-INF" in text:
        best_bw = -1
        best_uri = ""
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(lines):
                attrs = _parse_attr_list(line.split(":", 1)[1])
                bw = int(attrs.get("BANDWIDTH", "0") or 0)
                nxt = lines[i + 1]
                if not nxt.startswith("#") and bw >= best_bw:
                    best_bw = bw
                    best_uri = urljoin(playlist_url, nxt)
        if not best_uri:
            raise RuntimeError("No stream found in HLS master playlist.")
        playlist_url, _, text = _fetch_bytes_smart(best_uri, headers, timeout=30)

    segments: list[tuple[str, tuple[str, bytes | None] | None, int]] = []
    current_key: tuple[str, bytes | None] | None = None
    media_seq = 0
    init_uri: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            val = line.split(":", 1)[1].strip()
            if val.isdigit():
                media_seq = int(val)
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _parse_attr_list(line.split(":", 1)[1])
            if attrs.get("URI"):
                init_uri = urljoin(playlist_url, attrs["URI"])
        elif line.startswith("#EXT-X-KEY:"):
            attrs = _parse_attr_list(line.split(":", 1)[1])
            method = attrs.get("METHOD", "NONE").upper()
            if method == "NONE":
                current_key = None
            elif method == "AES-128" and attrs.get("URI"):
                key_url = urljoin(playlist_url, attrs["URI"])
                iv_bytes: bytes | None = None
                if attrs.get("IV"):
                    iv_hex = attrs["IV"].lower().removeprefix("0x").zfill(32)
                    iv_bytes = bytes.fromhex(iv_hex)
                current_key = (key_url, iv_bytes)
        elif not line.startswith("#"):
            seg_url = urljoin(playlist_url, line)
            segments.append((seg_url, current_key, media_seq + len(segments)))

    if not segments:
        raise RuntimeError("HLS playlist contains no downloadable segments.")

    key_cache: dict[str, bytes] = {}
    for _, key_info, _ in segments:
        if key_info and key_info[0] not in key_cache:
            _, key_bytes, _ = _fetch_bytes_smart(key_info[0], headers, timeout=20)
            key_cache[key_info[0]] = key_bytes

    init_bytes = b""
    if init_uri:
        _, init_bytes, _ = _fetch_bytes_smart(init_uri, headers, timeout=20)

    return segments, key_cache, init_bytes


def _download_hls_pure_python(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    refresh_cb: RefreshCallback | None = None,
) -> Path:
    """Pure-Python 6-worker HLS downloader with curl_cffi, 4x retry, playlist refresh, and resume."""
    segments, key_cache, init_bytes = _parse_hls_media_playlist(media_url, headers)
    total_segs = len(segments)
    ts_path = out_path.with_suffix(".ts") if not init_bytes else out_path

    state_lock = threading.Lock()
    shared_state: dict[str, Any] = {
        "segments": segments,
        "key_cache": key_cache,
        "headers": dict(headers),
        "refreshed_at": 0.0,
    }
    speed_tracker = _SpeedTracker()

    def _try_refresh_playlist() -> bool:
        if not refresh_cb:
            return False
        with state_lock:
            now = time.monotonic()
            if now - shared_state["refreshed_at"] < 15.0:
                return True
            refreshed = refresh_cb()
            if not refreshed:
                return False
            new_url, new_headers = refreshed
            try:
                new_segs, new_keys, _ = _parse_hls_media_playlist(new_url, new_headers)
                if len(new_segs) >= total_segs:
                    shared_state["segments"] = new_segs
                    shared_state["key_cache"].update(new_keys)
                    shared_state["headers"] = new_headers
                    shared_state["refreshed_at"] = now
                    return True
            except Exception:
                return False
        return False

    def _fetch_seg(idx: int) -> tuple[int, bytes]:
        last_exc: Exception | None = None
        for attempt in range(5):  # initial + 4 retries
            if cancel_check and cancel_check():
                raise DownloadCancelledError("Download cancelled by user.")
            with state_lock:
                seg_url, key_info, seq_num = shared_state["segments"][idx]
                cur_headers = dict(shared_state["headers"])
            try:
                _, data, _ = _fetch_bytes_smart(seg_url, cur_headers, timeout=30)
                if not data:
                    raise RuntimeError("Empty HLS segment received.")
                if key_info:
                    key_url, iv_bytes = key_info
                    with state_lock:
                        key = shared_state["key_cache"][key_url]
                    iv = iv_bytes if iv_bytes is not None else seq_num.to_bytes(16, "big")
                    data = _decrypt_aes128(data, key, iv)
                return idx, data
            except (DownloadCancelledError, DownloadTimeoutError):
                raise
            except Exception as exc:
                last_exc = exc
                if attempt >= 4:
                    break
                # Refresh playlist/cookies if segment fails twice (e.g. token expired mid-download).
                if attempt >= 1:
                    _try_refresh_playlist()
                _sleep_cancelable(2.0 * (attempt + 1), cancel_check)

        raise last_exc or RuntimeError(f"HLS segment {idx} failed after 4 retries.")

    pending: dict[int, bytes] = {}
    next_write = 0
    completed = 0
    downloaded_bytes = 0

    try:
        with open(ts_path, "wb") as fh:
            if init_bytes:
                fh.write(init_bytes)
            with ThreadPoolExecutor(max_workers=6) as pool:
                for idx, data in pool.map(_fetch_seg, range(total_segs)):
                    if cancel_check and cancel_check():
                        raise DownloadCancelledError("Download cancelled by user.")
                    pending[idx] = data
                    completed += 1
                    downloaded_bytes += len(data)
                    while next_write in pending:
                        fh.write(pending.pop(next_write))
                        next_write += 1
                    spd = speed_tracker.update(downloaded_bytes)
                    if progress_cb:
                        pct = (completed * 100.0) / total_segs
                        progress_cb(min(pct, 99.0), downloaded_bytes, None, spd)
    except (DownloadCancelledError, DownloadTimeoutError):
        ts_path.unlink(missing_ok=True)
        raise

    if progress_cb:
        size = ts_path.stat().st_size
        progress_cb(100.0, size, size, speed_tracker.update(size))
    return ts_path


def _download_with_ytdlp(
    target_url: str,
    out_stem_path: Path,
    format_spec: str,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> Path:
    def _hook(d: dict[str, Any]) -> None:
        if cancel_check and cancel_check():
            raise DownloadCancelledError("Download cancelled by user.")
        if not progress_cb:
            return
        status = d.get("status")
        if status == "downloading":
            dl = int(d.get("downloaded_bytes") or 0)
            tot = d.get("total_bytes") or d.get("total_bytes_estimate")
            tot_int = int(tot) if tot else None
            pct = (dl * 100.0 / tot_int) if tot_int else 0.0
            speed = float(d["speed"]) if d.get("speed") else None
            progress_cb(min(pct, 99.0), dl, tot_int, speed)
        elif status == "finished":
            dl = int(d.get("downloaded_bytes") or 0)
            progress_cb(99.5, dl, dl or None, None)

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": format_spec,
        "outtmpl": f"{out_stem_path}.%(ext)s",
        "merge_output_format": "mp4",
        "http_headers": headers,
        "concurrent_fragment_downloads": 6,
        "retries": 4,
        "fragment_retries": 4,
        "continuedl": True,
        "progress_hooks": [_hook],
    }
    if settings.ffmpeg_path:
        opts["ffmpeg_location"] = os.path.dirname(settings.ffmpeg_path) or settings.ffmpeg_path
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target_url, download=True)
        final_file = ydl.prepare_filename(info)
        candidate = Path(final_file)
        mp4_candidate = candidate.with_suffix(".mp4")
        if mp4_candidate.exists():
            candidate = mp4_candidate
        elif not candidate.exists():
            matches = list(out_stem_path.parent.glob(f"{out_stem_path.name}.*"))
            if matches:
                candidate = matches[0]
        if not candidate.exists():
            raise RuntimeError("yt-dlp finished without creating output file.")
        if progress_cb:
            size = candidate.stat().st_size
            progress_cb(100.0, size, size, None)
        return candidate


def download_media(
    source_url: str,
    media_url: str,
    format_id: str,
    title: str,
    ext: str = "mp4",
    protocol: str = "http",
    headers: dict[str, str] | None = None,
    output_dir: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> Path:
    """Download media file to output_dir using the optimal engine with smart retry/resume."""
    target_dir = output_dir or settings.download_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    for candidate_url in (source_url, media_url):
        ok, reason = validate_public_url(candidate_url)
        if not ok:
            raise ValueError(reason)

    req_headers = _build_req_headers(headers)
    out_path = _make_unique_path(target_dir, title, ext)
    stem_path = out_path.with_suffix("")
    refresh_cb = _make_default_refresher(source_url, format_id, protocol)

    if protocol == "ytdlp" or format_id == "ytdlp-best-merged":
        fmt_spec = "bestvideo+bestaudio/best" if settings.ffmpeg_path else "best"
        return _download_with_ytdlp(source_url, stem_path, fmt_spec, req_headers, progress_cb, cancel_check)

    if protocol in {"hls", "dash"}:
        if settings.ffmpeg_path:
            try:
                return _download_hls_ffmpeg(media_url, out_path, req_headers, progress_cb)
            except Exception:
                try:
                    return _download_with_ytdlp(media_url, stem_path, "best", req_headers, progress_cb, cancel_check)
                except (DownloadCancelledError, DownloadTimeoutError):
                    raise
                except Exception:
                    if protocol == "hls":
                        return _download_hls_pure_python(
                            media_url, out_path, req_headers, progress_cb, cancel_check, refresh_cb
                        )
                    raise
        if protocol == "hls":
            return _download_hls_pure_python(media_url, out_path, req_headers, progress_cb, cancel_check, refresh_cb)
        return _download_with_ytdlp(media_url, stem_path, "best", req_headers, progress_cb, cancel_check)

    return _download_http_stream(media_url, out_path, req_headers, progress_cb, cancel_check, refresh_cb)
