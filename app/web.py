"""Flask web application, REST API, signed stream proxy, and Telegram webhook."""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import Iterator

import httpx
from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context

from app.config import settings
from app.extractors.browser_extractor import is_playwright_available
from app.extractors.http_client import DEFAULT_USER_AGENT
from app.extractors.pipeline import extract_media
from app.jobs import job_manager
from app.security import sanitize_filename, validate_public_url, verify_token
from app.telegram_bot import bot_service


def create_app() -> Flask:
    """Create and configure the Flask WSGI application."""
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.config["SECRET_KEY"] = settings.app_secret

    @app.get("/")
    def index() -> str:
        return render_template("index.html", telegram_enabled=bot_service.enabled)

    @app.get("/health")
    def health() -> Response:
        try:
            import curl_cffi  # type: ignore  # noqa: F401
            has_curl_cffi = True
        except Exception:
            has_curl_cffi = False

        return jsonify(
            {
                "ok": True,
                "ffmpeg": bool(settings.ffmpeg_path),
                "curl_cffi": has_curl_cffi,
                "playwright": is_playwright_available(),
                "telegram_enabled": bot_service.enabled,
                "telegram_mode": settings.telegram_mode,
            }
        )

    @app.post("/api/extract")
    def api_extract() -> tuple[Response, int] | Response:
        payload = request.get_json(silent=True) or {}
        url = str(payload.get("url") or "").strip()
        if not url:
            return jsonify({"error": "URL is required."}), 400

        deep = bool(payload.get("deep", True))
        use_browser = payload.get("use_browser")
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else None
        custom_headers = (
            {str(k): str(v) for k, v in raw_headers.items() if k and v}
            if raw_headers
            else None
        )

        try:
            result = extract_media(
                url,
                deep=deep,
                use_browser=use_browser,
                custom_headers=custom_headers,
            )
            return jsonify(result.to_dict())
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": f"Extraction failed: {exc}"}), 500

    @app.post("/api/download")
    def api_download() -> tuple[Response, int] | Response:
        payload = request.get_json(silent=True) or {}
        source_url = str(payload.get("source_url") or "").strip()
        media_url = str(payload.get("media_url") or "").strip()
        format_id = str(payload.get("format_id") or "best").strip()
        title = str(payload.get("title") or "Video").strip()
        ext = str(payload.get("ext") or "mp4").strip()
        protocol = str(payload.get("protocol") or "http").strip()
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        headers = {str(k): str(v) for k, v in raw_headers.items() if k and v}

        if not source_url or not media_url:
            return jsonify({"error": "source_url and media_url are required."}), 400

        for u in (source_url, media_url):
            ok, reason = validate_public_url(u)
            if not ok:
                return jsonify({"error": reason}), 400

        job = job_manager.start_job(
            source_url=source_url,
            media_url=media_url,
            format_id=format_id,
            title=title,
            ext=ext,
            protocol=protocol,
            headers=headers,
        )
        return jsonify(job.to_dict()), 202

    @app.get("/api/jobs/<job_id>")
    def api_job_status(job_id: str) -> tuple[Response, int] | Response:
        job = job_manager.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found."}), 404
        return jsonify(job.to_dict())

    @app.get("/api/files/<token>")
    def api_download_file(token: str) -> tuple[Response, int] | Response:
        data = verify_token(token, settings.app_secret, max_age_seconds=settings.file_ttl_seconds)
        if not data or not data.get("file"):
            return jsonify({"error": "Invalid or expired download link."}), 403

        safe_name = Path(str(data["file"])).name
        target = (settings.download_dir / safe_name).resolve()
        if target.parent != settings.download_dir.resolve() or not target.is_file():
            return jsonify({"error": "File not found or expired."}), 404

        return send_file(target, as_attachment=True, download_name=safe_name)

    @app.get("/api/proxy")
    def api_proxy() -> tuple[Response, int] | Response:
        token = request.args.get("token", "")
        data = verify_token(token, settings.app_secret, max_age_seconds=settings.file_ttl_seconds)
        if not data or not data.get("url"):
            return jsonify({"error": "Invalid or expired stream token."}), 403

        target_url = str(data["url"])
        ok, reason = validate_public_url(target_url)
        if not ok:
            return jsonify({"error": reason}), 403

        req_headers = {"User-Agent": DEFAULT_USER_AGENT}
        stored_headers = data.get("headers") or {}
        if isinstance(stored_headers, dict):
            for k, v in stored_headers.items():
                if v:
                    req_headers[str(k)] = str(v)

        range_hdr = request.headers.get("Range")
        if range_hdr:
            req_headers["Range"] = range_hdr

        client = httpx.Client(timeout=30, follow_redirects=True, proxy=settings.proxy_url)
        stream_ctx = client.stream("GET", target_url, headers=req_headers)
        upstream = stream_ctx.__enter__()

        if upstream.status_code >= 400:
            code = upstream.status_code
            stream_ctx.__exit__(None, None, None)
            client.close()
            return jsonify({"error": f"Upstream returned HTTP {code}"}), 502

        def _generate() -> Iterator[bytes]:
            try:
                for chunk in upstream.iter_bytes(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                stream_ctx.__exit__(None, None, None)
                client.close()

        resp_headers: dict[str, str] = {}
        for h in ("content-type", "content-length", "content-range", "accept-ranges"):
            if h in upstream.headers:
                resp_headers[h.title()] = upstream.headers[h]
        if request.args.get("dl") == "1":
            ext = sanitize_filename(str(data.get("ext") or "mp4"), fallback="mp4", max_len=10)
            name = sanitize_filename(str(data.get("title") or "video"), fallback="video", max_len=80)
            ascii_name = name.encode("ascii", "ignore").decode("ascii").strip(" ._") or "video"
            resp_headers["Content-Disposition"] = f'attachment; filename="{ascii_name}.{ext}"'

        return Response(
            stream_with_context(_generate()),
            status=upstream.status_code,
            headers=resp_headers,
        )

    @app.post("/telegram/webhook/<secret>")
    def telegram_webhook(secret: str) -> tuple[Response, int] | Response:
        if not hmac.compare_digest(secret, settings.telegram_webhook_secret):
            return jsonify({"error": "Forbidden"}), 403
        update = request.get_json(silent=True)
        if not isinstance(update, dict):
            return jsonify({"error": "Invalid update payload"}), 400
        # Run webhook updates synchronously so cPanel Passenger does not suspend background threads.
        bot_service.process_update(update, async_exec=False)
        return jsonify({"ok": True})

    @app.get("/telegram/setup-webhook/<secret>")
    def telegram_setup_webhook(secret: str) -> tuple[Response, int] | Response:
        if not hmac.compare_digest(secret, settings.telegram_webhook_secret):
            return jsonify({"error": "Forbidden"}), 403
        if not bot_service.enabled:
            return jsonify({"error": "TELEGRAM_BOT_TOKEN not configured"}), 400
        base = request.args.get("base_url") or settings.public_base_url
        res = bot_service.set_webhook(base, settings.telegram_webhook_secret)
        return jsonify(res)

    return app


app = create_app()
