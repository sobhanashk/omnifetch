"""Media downloader supporting direct HTTP, yt-dlp merging, ffmpeg HLS/DASH, and pure-Python AES-128 HLS."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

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


class DownloadCancelledError(RuntimeError):
    """Raised when a user cancels an active download."""


class DownloadTimeoutError(RuntimeError):
    """Raised when a download stalls or exceeds allowed server duration."""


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
            if v:
                merged[str(k)] = str(v)
    return merged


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
) -> Path:
    """Download file using parallel HTTP Range requests into pre-allocated file."""
    part_size = (total_size + workers - 1) // workers
    ranges: list[tuple[int, int]] = []
    for i in range(workers):
        start = i * part_size
        if start >= total_size:
            break
        end = min(total_size - 1, start + part_size - 1)
        ranges.append((start, end))

    # Pre-allocate output file size on disk.
    with open(out_path, "wb") as fh:
        fh.seek(total_size - 1)
        fh.write(b"\0")

    write_lock = threading.Lock()
    downloaded_counter = [0]

    def _fetch_range(byte_range: tuple[int, int]) -> None:
        if cancel_check and cancel_check():
            raise DownloadCancelledError("Download cancelled by user.")
        start, end = byte_range
        pos = start
        req_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
        req_headers["Range"] = f"bytes={start}-{end}"

        if curl_requests is not None:
            kwargs: dict[str, Any] = {
                "headers": req_headers,
                "timeout": 90,
                "allow_redirects": True,
                "stream": True,
                "impersonate": "chrome",
            }
            if settings.proxy_url:
                kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
            resp = curl_requests.get(media_url, **kwargs)
            if resp.status_code not in {200, 206}:
                raise RuntimeError(f"Range HTTP {resp.status_code}")
            chunk_iter = resp.iter_content(chunk_size=262144)
            with open(out_path, "r+b") as fh:
                for chunk in chunk_iter:
                    if cancel_check and cancel_check():
                        raise DownloadCancelledError("Download cancelled by user.")
                    if not chunk:
                        continue
                    with write_lock:
                        fh.seek(pos)
                        fh.write(chunk)
                        pos += len(chunk)
                        downloaded_counter[0] += len(chunk)
                        cur = downloaded_counter[0]
                    if progress_cb:
                        progress_cb(min(cur * 100.0 / total_size, 99.0), cur, total_size, None)
            return

        with httpx.Client(timeout=90, follow_redirects=True, proxy=settings.proxy_url) as client:
            with client.stream("GET", media_url, headers={**headers, "Range": f"bytes={start}-{end}"}) as resp:
                if resp.status_code not in {200, 206}:
                    raise RuntimeError(f"Range HTTP {resp.status_code}")
                with open(out_path, "r+b") as fh:
                    for chunk in resp.iter_bytes(chunk_size=262144):
                        if cancel_check and cancel_check():
                            raise DownloadCancelledError("Download cancelled by user.")
                        if not chunk:
                            continue
                        with write_lock:
                            fh.seek(pos)
                            fh.write(chunk)
                            pos += len(chunk)
                            downloaded_counter[0] += len(chunk)
                            cur = downloaded_counter[0]
                        if progress_cb:
                            progress_cb(min(cur * 100.0 / total_size, 99.0), cur, total_size, None)

    try:
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            list(pool.map(_fetch_range, ranges))
    except (DownloadCancelledError, DownloadTimeoutError):
        out_path.unlink(missing_ok=True)
        raise

    if progress_cb:
        size = out_path.stat().st_size
        progress_cb(100.0, size, size, None)
    return out_path


def _download_http_stream(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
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
            )
        except DownloadCancelledError:
            out_path.unlink(missing_ok=True)
            raise
        except Exception:
            out_path.unlink(missing_ok=True)

    if curl_requests is not None:
        try:
            curl_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
            kwargs: dict[str, Any] = {
                "headers": curl_headers,
                "timeout": 60,
                "allow_redirects": True,
                "stream": True,
                "impersonate": "chrome",
            }
            if settings.proxy_url:
                kwargs["proxies"] = {"http": settings.proxy_url, "https": settings.proxy_url}
            resp = curl_requests.get(media_url, **kwargs)
            if resp.status_code < 400:
                total_raw = resp.headers.get("content-length")
                total = int(total_raw) if total_raw and str(total_raw).isdigit() else None
                downloaded = 0
                with open(out_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=262144):
                        if cancel_check and cancel_check():
                            raise DownloadCancelledError("Download cancelled by user.")
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            pct = (downloaded * 100.0 / total) if total else 0.0
                            progress_cb(min(pct, 99.0), downloaded, total, None)
                if progress_cb:
                    size = out_path.stat().st_size
                    progress_cb(100.0, size, size, None)
                return out_path
        except DownloadCancelledError:
            out_path.unlink(missing_ok=True)
            raise
        except Exception:
            pass

    try:
        with httpx.Client(timeout=60, follow_redirects=True, proxy=settings.proxy_url) as client:
            with client.stream("GET", media_url, headers=headers) as resp:
                resp.raise_for_status()
                total_raw = resp.headers.get("content-length")
                total = int(total_raw) if total_raw and total_raw.isdigit() else None
                downloaded = 0
                with open(out_path, "wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=262144):
                        if cancel_check and cancel_check():
                            raise DownloadCancelledError("Download cancelled by user.")
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            pct = (downloaded * 100.0 / total) if total else 0.0
                            progress_cb(min(pct, 99.0), downloaded, total, None)
    except (DownloadCancelledError, DownloadTimeoutError):
        out_path.unlink(missing_ok=True)
        raise
    if progress_cb:
        size = out_path.stat().st_size
        progress_cb(100.0, size, size, None)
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
        # Retry without aac_adtstoasc for non-AAC audio streams (e.g., MP3/Opus).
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


def _download_hls_pure_python(
    media_url: str,
    out_path: Path,
    headers: dict[str, str],
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> Path:
    """Pure-Python HLS downloader fallback for hosts without ffmpeg."""
    with httpx.Client(timeout=30, follow_redirects=True, proxy=settings.proxy_url) as client:
        pl_resp = client.get(media_url, headers=headers)
        pl_resp.raise_for_status()
        playlist_url = str(pl_resp.url)
        text = pl_resp.text

        # If master playlist, pick highest bandwidth stream.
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
            pl_resp = client.get(best_uri, headers=headers)
            pl_resp.raise_for_status()
            playlist_url = str(pl_resp.url)
            text = pl_resp.text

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
                k_resp = client.get(key_info[0], headers=headers)
                k_resp.raise_for_status()
                key_cache[key_info[0]] = k_resp.content

        init_bytes = b""
        if init_uri:
            init_resp = client.get(init_uri, headers=headers)
            init_resp.raise_for_status()
            init_bytes = init_resp.content

    def _fetch_seg(item: tuple[int, str, tuple[str, bytes | None] | None, int]) -> tuple[int, bytes]:
        idx, seg_url, key_info, seq_num = item
        data = b""
        last_exc: Exception | None = None
        for attempt in range(3):
            if cancel_check and cancel_check():
                raise DownloadCancelledError("Download cancelled by user.")
            try:
                with httpx.Client(timeout=30, follow_redirects=True, proxy=settings.proxy_url) as seg_client:
                    r = seg_client.get(seg_url, headers=headers)
                    r.raise_for_status()
                    data = r.content
                    last_exc = None
                    break
            except DownloadCancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                time.sleep(0.8 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        if key_info:
            key_url, iv_bytes = key_info
            key = key_cache[key_url]
            iv = iv_bytes if iv_bytes is not None else seq_num.to_bytes(16, "big")
            data = _decrypt_aes128(data, key, iv)
        return idx, data

    # Adjust extension to .ts if no ffmpeg remuxer.
    ts_path = out_path.with_suffix(".ts") if not init_bytes else out_path
    total_segs = len(segments)
    tasks = [(i, seg[0], seg[1], seg[2]) for i, seg in enumerate(segments)]
    pending: dict[int, bytes] = {}
    next_write = 0
    completed = 0
    downloaded_bytes = 0

    try:
        with open(ts_path, "wb") as fh:
            if init_bytes:
                fh.write(init_bytes)
            with ThreadPoolExecutor(max_workers=6) as pool:
                for idx, data in pool.map(_fetch_seg, tasks):
                    if cancel_check and cancel_check():
                        raise DownloadCancelledError("Download cancelled by user.")
                    pending[idx] = data
                    completed += 1
                    downloaded_bytes += len(data)
                    while next_write in pending:
                        fh.write(pending.pop(next_write))
                        next_write += 1
                    if progress_cb:
                        pct = (completed * 100.0) / total_segs
                        progress_cb(min(pct, 99.0), downloaded_bytes, None, None)
    except (DownloadCancelledError, DownloadTimeoutError):
        ts_path.unlink(missing_ok=True)
        raise

    if progress_cb:
        size = ts_path.stat().st_size
        progress_cb(100.0, size, size, None)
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
    """Download media file to output_dir using the optimal engine for its protocol."""
    target_dir = output_dir or settings.download_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    for candidate_url in (source_url, media_url):
        ok, reason = validate_public_url(candidate_url)
        if not ok:
            raise ValueError(reason)

    req_headers = _build_req_headers(headers)
    out_path = _make_unique_path(target_dir, title, ext)
    stem_path = out_path.with_suffix("")

    if protocol == "ytdlp" or format_id == "ytdlp-best-merged":
        fmt_spec = "bestvideo+bestaudio/best" if settings.ffmpeg_path else "best"
        return _download_with_ytdlp(source_url, stem_path, fmt_spec, req_headers, progress_cb, cancel_check)

    if protocol in {"hls", "dash"}:
        if settings.ffmpeg_path:
            try:
                return _download_hls_ffmpeg(media_url, out_path, req_headers, progress_cb)
            except Exception:
                # Fallback to yt-dlp for resilient HLS/DASH segment handling.
                try:
                    return _download_with_ytdlp(media_url, stem_path, "best", req_headers, progress_cb, cancel_check)
                except DownloadCancelledError:
                    raise
                except Exception:
                    if protocol == "hls":
                        return _download_hls_pure_python(media_url, out_path, req_headers, progress_cb, cancel_check)
                    raise
        if protocol == "hls":
            return _download_hls_pure_python(media_url, out_path, req_headers, progress_cb, cancel_check)
        return _download_with_ytdlp(media_url, stem_path, "best", req_headers, progress_cb, cancel_check)

    return _download_http_stream(media_url, out_path, req_headers, progress_cb, cancel_check)
