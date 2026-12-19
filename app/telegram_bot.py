"""Telegram Bot handler supporting both cPanel webhook and local long-polling."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from urllib.parse import quote

import httpx

from app.config import settings
from app.downloader import DownloadCancelledError, DownloadTimeoutError, download_media
from app.extractors.browser_extractor import is_playwright_available
from app.extractors.pipeline import extract_media
from app.models import ExtractResult, MediaFormat
from app.security import sign_token

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


class _SessionCache:
    """File-backed TTL cache so multi-worker cPanel Passenger processes share sessions."""

    def __init__(self, ttl_seconds: int = 1800, cache_dir: Path | None = None) -> None:
        self._ttl = ttl_seconds
        self._dir = cache_dir or (settings.download_dir / ".tg_sessions")
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _cleanup_expired(self, now: float) -> None:
        try:
            for item in self._dir.glob("*.json"):
                if now - item.stat().st_mtime > self._ttl:
                    item.unlink(missing_ok=True)
        except Exception:
            pass

    def put(self, result: ExtractResult) -> str:
        sid = uuid.uuid4().hex[:10]
        now = time.time()
        payload = {
            "ts": now,
            "result": {
                "source_url": result.source_url,
                "title": result.title,
                "platform": result.platform,
                "extractor": result.extractor,
                "thumbnail": result.thumbnail,
                "duration": result.duration,
                "uploader": result.uploader,
                "warnings": result.warnings,
                "engines_tried": result.engines_tried,
                "formats": [
                    {
                        "format_id": f.format_id,
                        "url": f.url,
                        "ext": f.ext,
                        "quality": f.quality,
                        "width": f.width,
                        "height": f.height,
                        "fps": f.fps,
                        "tbr": f.tbr,
                        "filesize": f.filesize,
                        "vcodec": f.vcodec,
                        "acodec": f.acodec,
                        "protocol": f.protocol,
                        "is_audio_only": f.is_audio_only,
                        "is_video_only": f.is_video_only,
                        "has_audio": f.has_audio,
                        "source_engine": f.source_engine,
                        "headers": f.headers,
                        "proxy_url": f.proxy_url,
                        "note": f.note,
                    }
                    for f in result.formats
                ],
            },
        }
        with self._lock:
            self._cleanup_expired(now)
            (self._dir / f"{sid}.json").write_text(json.dumps(payload), encoding="utf-8")
        return sid

    def mark_update_seen(self, update_id: int) -> bool:
        """Return True if update_id is new; False if already processed."""
        marker = self._dir / f"upd_{update_id}.seen"
        with self._lock:
            if marker.exists():
                return False
            marker.write_text("1", encoding="utf-8")
            return True

    def get(self, sid: str) -> ExtractResult | None:
        if not re.fullmatch(r"[0-9a-f]{10}", sid):
            return None
        path = self._dir / f"{sid}.json"
        with self._lock:
            if not path.is_file():
                return None
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            ts = float(payload.get("ts") or 0)
            if time.time() - ts > self._ttl:
                path.unlink(missing_ok=True)
                return None
            raw = payload.get("result") or {}
            formats = [MediaFormat(**f) for f in raw.get("formats", [])]
            return ExtractResult(
                source_url=raw.get("source_url", ""),
                title=raw.get("title", "Video"),
                platform=raw.get("platform", "web"),
                extractor=raw.get("extractor", "pipeline"),
                thumbnail=raw.get("thumbnail"),
                duration=raw.get("duration"),
                uploader=raw.get("uploader"),
                formats=formats,
                warnings=raw.get("warnings", []),
                engines_tried=raw.get("engines_tried", []),
            )


class _ProgressReader:
    """File wrapper reporting upload bytes read by httpx."""

    def __init__(self, fh: Any, total: int, callback: Any) -> None:
        self._fh = fh
        self._total = total
        self._sent = 0
        self._callback = callback

    def read(self, size: int = -1) -> bytes:
        chunk = self._fh.read(size)
        if chunk and self._callback:
            self._sent += len(chunk)
            pct = (self._sent * 100.0 / self._total) if self._total else 0.0
            self._callback(min(pct, 99.0), self._sent, self._total)
        return chunk

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fh, name)


class TelegramBotService:
    """Synchronous httpx-based Telegram Bot API service (Passenger WSGI safe)."""

    def __init__(self, token: str | None = None) -> None:
        self.token = (token if token is not None else settings.telegram_bot_token).strip()
        self._cache = _SessionCache()
        self._pool = ThreadPoolExecutor(max_workers=4)

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if not self.token:
            return {"ok": False, "description": "TELEGRAM_BOT_TOKEN not configured"}
        with httpx.Client(timeout=timeout, proxy=settings.proxy_url) as client:
            resp = client.post(self._api_url(method), json=payload or {})
            return resp.json()

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload)

    def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._call("editMessageText", payload)

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text})

    def send_media_file(
        self,
        chat_id: int,
        file_path: Path,
        caption: str,
        is_audio: bool = False,
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        suffix = file_path.suffix.lower()
        if is_audio:
            method, field = "sendAudio", "audio"
        elif suffix in {".mp4", ".mov", ".m4v"}:
            method, field = "sendVideo", "video"
        else:
            method, field = "sendDocument", "document"

        total_size = file_path.stat().st_size
        with httpx.Client(timeout=300.0, proxy=settings.proxy_url) as client:
            with open(file_path, "rb") as fh:
                reader: Any = _ProgressReader(fh, total_size, progress_cb) if progress_cb else fh
                files = {field: (file_path.name, reader)}
                data = {"chat_id": str(chat_id), "caption": caption[:1024]}
                if method == "sendVideo":
                    data["supports_streaming"] = "true"
                resp = client.post(self._api_url(method), data=data, files=files)
                return resp.json()

    def set_webhook(self, public_base_url: str, secret: str) -> dict[str, Any]:
        hook_url = f"{public_base_url.rstrip('/')}/telegram/webhook/{secret}"
        return self._call("setWebhook", {"url": hook_url, "drop_pending_updates": False})

    def delete_webhook(self) -> dict[str, Any]:
        return self._call("deleteWebhook", {"drop_pending_updates": False})

    def _is_authorized(self, user_id: int | None) -> bool:
        allowed = settings.telegram_allowed_users
        if not allowed:
            return True
        return user_id is not None and user_id in allowed

    def process_update(self, update: dict[str, Any], async_exec: bool = True) -> None:
        """Process a single Telegram Update object."""
        update_id = update.get("update_id")
        if isinstance(update_id, int) and not self._cache.mark_update_seen(update_id):
            return

        if "message" in update:
            msg = update["message"]
            chat_id = msg.get("chat", {}).get("id")
            user_id = msg.get("from", {}).get("id")
            text = (msg.get("text") or msg.get("caption") or "").strip()
            if not chat_id:
                return
            if not self._is_authorized(user_id):
                self.send_message(chat_id, "Unauthorized user.")
                return
            if async_exec:
                self._pool.submit(self._safe_handle_message, chat_id, text)
            else:
                self._safe_handle_message(chat_id, text)

        elif "callback_query" in update:
            cq = update["callback_query"]
            cq_id = cq.get("id", "")
            user_id = cq.get("from", {}).get("id")
            msg = cq.get("message") or {}
            chat_id = msg.get("chat", {}).get("id")
            message_id = msg.get("message_id")
            data = cq.get("data") or ""
            if not chat_id or not message_id:
                return
            if not self._is_authorized(user_id):
                self.answer_callback(cq_id, "Unauthorized.")
                return
            self.answer_callback(cq_id, "Processing...")
            if async_exec:
                self._pool.submit(self._safe_handle_callback, chat_id, message_id, data)
            else:
                self._safe_handle_callback(chat_id, message_id, data)

    def _safe_handle_message(self, chat_id: int, text: str) -> None:
        try:
            self._handle_message(chat_id, text)
        except Exception as exc:
            logger.exception("Unhandled error in _handle_message")
            try:
                self.send_message(chat_id, f"Error processing request: {exc}")
            except Exception:
                pass

    def _safe_handle_callback(self, chat_id: int, message_id: int, data: str) -> None:
        try:
            self._handle_callback(chat_id, message_id, data)
        except Exception as exc:
            logger.exception("Unhandled error in _handle_callback")
            try:
                self.edit_message(chat_id, message_id, f"Error processing action: {exc}")
            except Exception:
                pass

    def _handle_message(self, chat_id: int, text: str) -> None:
        if text.startswith("/start") or text.startswith("/help"):
            self.send_message(
                chat_id,
                "Universal Video Downloader Bot\n\n"
                "Send any video page URL (X.com, Reddit, YouTube, TikTok, HLS .m3u8, "
                "or custom/third-party streaming websites).\n\n"
                "Commands:\n"
                "/deep <url> - Force deep iframe + script scan\n"
                "/status - Check server engines\n"
                "/help - Show this help",
            )
            return

        if text.startswith("/status"):
            pw_state = "available" if is_playwright_available() else "not installed"
            ff_state = "available" if settings.ffmpeg_path else "missing (pure-Python HLS active)"
            self.send_message(
                chat_id,
                f"Engine Status:\n"
                f"- ffmpeg: {ff_state}\n"
                f"- playwright: {pw_state}\n"
                f"- max TG upload: {settings.max_tg_file_mb} MB",
            )
            return

        force_deep = text.startswith("/deep")
        urls = _URL_RE.findall(text)
        if not urls:
            self.send_message(chat_id, "Send a valid http:// or https:// video URL.")
            return

        target_url = urls[0].rstrip(".,)>]")
        status_msg = self.send_message(chat_id, f"Analyzing URL...\n{target_url}")
        msg_id = status_msg.get("result", {}).get("message_id")

        try:
            result = extract_media(target_url, deep=True, use_browser=True if force_deep else None)
        except Exception as exc:
            err_text = f"Extraction failed: {exc}"
            if msg_id:
                self.edit_message(chat_id, msg_id, err_text)
            else:
                self.send_message(chat_id, err_text)
            return

        if not result.formats:
            err_text = "No downloadable video streams found on this page."
            if result.warnings:
                err_text += "\n\nNotes:\n- " + "\n- ".join(result.warnings[:3])
            if msg_id:
                self.edit_message(chat_id, msg_id, err_text)
            else:
                self.send_message(chat_id, err_text)
            return

        choices = self._pick_distinct_formats(result.formats)
        result.formats = choices
        sid = self._cache.put(result)

        if len(choices) == 1:
            self._ask_delivery_mode(chat_id, msg_id or 0, sid, 0, result, choices[0])
            return

        buttons: list[list[dict[str, str]]] = []
        for idx, fmt in enumerate(choices[:8]):
            buttons.append([{"text": fmt.label(), "callback_data": f"dl:{sid}:{idx}"}])

        summary = (
            f"{result.title[:120]}\n"
            f"Platform: {result.platform} | Engine: {result.extractor}\n"
            f"Multiple qualities found ({len(choices)}). Which quality do you want?"
        )
        markup = {"inline_keyboard": buttons}
        if msg_id:
            self.edit_message(chat_id, msg_id, summary, reply_markup=markup)
        else:
            self.send_message(chat_id, summary, reply_markup=markup)

    def _ask_delivery_mode(
        self,
        chat_id: int,
        message_id: int,
        sid: str,
        idx: int,
        result: ExtractResult,
        fmt: MediaFormat,
    ) -> None:
        # Exact Content-Length for HTTP; 25% safety margin for estimated HLS/DASH sizes.
        limit = settings.max_tg_file_bytes if fmt.protocol == "http" else int(settings.max_tg_file_bytes * 1.25)
        if fmt.filesize and fmt.filesize > limit:
            self._deliver_link(chat_id, message_id, result, fmt)
            return

        markup = {
            "inline_keyboard": [
                [{"text": f"Send as File (<={settings.max_tg_file_mb}MB)", "callback_data": f"sf:{sid}:{idx}"}],
                [{"text": "Get 2h Download Link", "callback_data": f"lk:{sid}:{idx}"}],
            ]
        }
        text = (
            f"{result.title[:120]}\n"
            f"Selected: {fmt.label()}\n"
            f"How do you want to receive it?"
        )
        if message_id:
            self.edit_message(chat_id, message_id, text, reply_markup=markup)
        else:
            self.send_message(chat_id, text, reply_markup=markup)

    @staticmethod
    def _pick_distinct_formats(formats: list[MediaFormat]) -> list[MediaFormat]:
        """Keep best format per distinct (height, is_audio_only, ext, protocol)."""
        seen_keys: set[tuple[int | None, bool, str, str]] = set()
        distinct: list[MediaFormat] = []
        for fmt in formats:
            key = (fmt.height, fmt.is_audio_only, fmt.ext, fmt.protocol)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            distinct.append(fmt)
        return distinct or formats

    def _handle_callback(self, chat_id: int, message_id: int, data: str) -> None:
        parts = data.split(":")
        if len(parts) != 3:
            self.send_message(chat_id, "Invalid action.")
            return
        action, sid, idx_str = parts
        if action == "cx":
            if re.fullmatch(r"[0-9a-f]{10}", sid):
                cancel_dir = settings.download_dir / ".cancel"
                cancel_dir.mkdir(parents=True, exist_ok=True)
                (cancel_dir / f"{sid}.cancel").write_text("1", encoding="utf-8")
                self.edit_message(chat_id, message_id, "Cancelling download...")
            return

        if not idx_str.isdigit():
            return
        idx = int(idx_str)

        result = self._cache.get(sid)
        if not result or idx >= len(result.formats):
            self.edit_message(chat_id, message_id, "Session expired. Please send the URL again.")
            return

        fmt: MediaFormat = result.formats[idx]
        if action == "dl":
            self._ask_delivery_mode(chat_id, message_id, sid, idx, result, fmt)
            return

        if action == "lk":
            self._deliver_link(chat_id, message_id, result, fmt)
            return

        if action == "sf":
            self._download_and_deliver(chat_id, message_id, result, fmt)
            return

    def _deliver_link(self, chat_id: int, message_id: int, result: ExtractResult, fmt: MediaFormat) -> None:
        ttl_hours = max(1, round(settings.file_ttl_seconds / 3600))
        if fmt.protocol == "http" and fmt.proxy_url:
            link = f"{settings.public_base_url}{fmt.proxy_url}&dl=1"
            text = (
                f"{result.title[:120]}\n"
                f"Quality: {fmt.label()}\n"
                f"Download link (expires in {ttl_hours} hours):\n{link}"
            )
            if message_id:
                self.edit_message(chat_id, message_id, text)
            else:
                self.send_message(chat_id, text)
            return

        # HLS / DASH / yt-dlp merge -> download to server and give 2h file link
        self._download_and_deliver(chat_id, message_id, result, fmt, force_link=True)

    def _download_and_deliver(
        self,
        chat_id: int,
        message_id: int,
        result: ExtractResult,
        fmt: MediaFormat,
        force_link: bool = False,
    ) -> None:
        ttl_hours = max(1, round(settings.file_ttl_seconds / 3600))
        started_at = time.time()
        last_progress_at = [started_at]
        last_update = [0.0]
        max_download_seconds = 100.0 if settings.telegram_mode == "webhook" else 600.0
        stall_seconds = 30.0
        cancel_id = uuid.uuid4().hex[:10]
        cancel_dir = settings.download_dir / ".cancel"
        cancel_dir.mkdir(parents=True, exist_ok=True)
        cancel_flag = cancel_dir / f"{cancel_id}.cancel"
        cancel_markup = {"inline_keyboard": [[{"text": "Cancel Download", "callback_data": f"cx:{cancel_id}:0"}]]}

        def _check_abort() -> bool:
            if cancel_flag.exists():
                return True
            now = time.time()
            if now - last_progress_at[0] > stall_seconds:
                raise DownloadTimeoutError(f"Download stalled (no data for {int(stall_seconds)}s).")
            if now - started_at > max_download_seconds:
                raise DownloadTimeoutError(
                    f"Download exceeded {int(max_download_seconds)}s server webhook limit."
                )
            return False

        def _throttled_edit(stage: str, pct: float, done: int, total: int | None, allow_cancel: bool = False) -> None:
            last_progress_at[0] = time.time()
            if not message_id:
                return
            now = time.time()
            if now - last_update[0] < 3.0 and pct < 99.0:
                return
            last_update[0] = now
            done_mb = done / (1024 * 1024)
            if total:
                tot_mb = total / (1024 * 1024)
                msg = f"{stage}: {pct:.0f}% ({done_mb:.1f} / {tot_mb:.1f} MB)\n{result.title[:80]}"
            else:
                msg = f"{stage}: {done_mb:.1f} MB\n{result.title[:80]}"
            try:
                self.edit_message(chat_id, message_id, msg, reply_markup=cancel_markup if allow_cancel else None)
            except Exception:
                pass

        if message_id:
            self.edit_message(
                chat_id,
                message_id,
                f"Downloading ({fmt.label()}): 0%\n{result.title[:80]}",
                reply_markup=cancel_markup,
            )
        saved_path: Path | None = None
        try:
            saved_path = download_media(
                source_url=result.source_url,
                media_url=fmt.url,
                format_id=fmt.format_id,
                title=result.title,
                ext=fmt.ext,
                protocol=fmt.protocol,
                headers=fmt.headers,
                output_dir=settings.download_dir,
                progress_cb=lambda pct, dl, tot, _spd: _throttled_edit("Downloading", pct, dl, tot, allow_cancel=True),
                cancel_check=_check_abort,
            )
            size = saved_path.stat().st_size
            if not force_link and size <= settings.max_tg_file_bytes:
                last_update[0] = 0.0
                if message_id:
                    self.edit_message(
                        chat_id,
                        message_id,
                        f"Uploading to Telegram: 0% ({size / (1024 * 1024):.1f} MB)\n{result.title[:80]}",
                    )
                tg_resp = self.send_media_file(
                    chat_id,
                    saved_path,
                    caption=f"{result.title[:160]}\n{fmt.label()}",
                    is_audio=fmt.is_audio_only,
                    progress_cb=lambda pct, sent, tot: _throttled_edit("Uploading to Telegram", pct, sent, tot, allow_cancel=False),
                )
                if tg_resp.get("ok"):
                    if message_id:
                        self.edit_message(chat_id, message_id, f"Sent: {result.title[:100]}")
                    saved_path.unlink(missing_ok=True)
                    return
                raise RuntimeError(tg_resp.get("description", "Telegram upload failed"))

            token = sign_token({"file": saved_path.name}, settings.app_secret)
            dl_url = f"{settings.public_base_url}/api/files/{token}"
            mb = size / (1024 * 1024)
            limit_note = "" if force_link else f" (exceeds Telegram {settings.max_tg_file_mb} MB bot limit)"
            text = (
                f"Ready: {mb:.1f} MB{limit_note}.\n"
                f"Download link (expires in {ttl_hours} hours):\n{dl_url}"
            )
            if message_id:
                self.edit_message(chat_id, message_id, text)
            else:
                self.send_message(chat_id, text)
        except DownloadCancelledError:
            if saved_path and saved_path.exists():
                saved_path.unlink(missing_ok=True)
            if message_id:
                self.edit_message(chat_id, message_id, "Download cancelled.")
            else:
                self.send_message(chat_id, "Download cancelled.")
        except DownloadTimeoutError as exc:
            if saved_path and saved_path.exists():
                saved_path.unlink(missing_ok=True)
            web_url = f"{settings.public_base_url}/?url={quote(result.source_url, safe='')}"
            if fmt.protocol == "http" and fmt.proxy_url:
                direct = f"{settings.public_base_url}{fmt.proxy_url}&dl=1"
                err_text = f"{exc}\n\nDirect link (expires in {ttl_hours}h):\n{direct}"
            else:
                err_text = (
                    f"{exc}\n"
                    f"Partial file cleaned up. Download this large video via Web UI instead:\n{web_url}"
                )
            if message_id:
                self.edit_message(chat_id, message_id, err_text)
            else:
                self.send_message(chat_id, err_text)
        except Exception as exc:
            if saved_path and saved_path.exists():
                saved_path.unlink(missing_ok=True)
            if fmt.protocol == "http":
                fallback = f"{settings.public_base_url}{fmt.proxy_url}&dl=1" if fmt.proxy_url else fmt.url
                err_text = f"Server download/upload failed: {exc}\n\nDirect link (expires in {ttl_hours}h):\n{fallback}"
            else:
                err_text = f"HLS/stream download failed: {exc}\n\nStream playlist URL:\n{fmt.url}"
            if message_id:
                self.edit_message(chat_id, message_id, err_text)
            else:
                self.send_message(chat_id, err_text)
        finally:
            cancel_flag.unlink(missing_ok=True)

    def run_polling_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run Telegram long-polling loop (for local dev or VPS without webhook)."""
        if not self.enabled:
            logger.warning("TELEGRAM_BOT_TOKEN not set; polling skipped.")
            return

        self.delete_webhook()
        offset = 0
        logger.info("Telegram bot polling started.")
        while not (stop_event and stop_event.is_set()):
            try:
                with httpx.Client(timeout=40.0, proxy=settings.proxy_url) as client:
                    resp = client.get(
                        self._api_url("getUpdates"),
                        params={"offset": offset, "timeout": 25},
                    )
                    data = resp.json()
                if not data.get("ok"):
                    time.sleep(3)
                    continue
                for update in data.get("result", []):
                    offset = max(offset, update["update_id"] + 1)
                    self.process_update(update, async_exec=True)
            except Exception as exc:
                logger.warning("Telegram polling error: %s", exc)
                time.sleep(3)


bot_service = TelegramBotService()
