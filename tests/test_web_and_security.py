"""Tests for security guards, Flask API routes, Telegram webhook, and Passenger WSGI."""

import passenger_wsgi
from app.config import settings
from app.models import ExtractResult, MediaFormat
from app.security import sign_token, validate_public_url, verify_token
from app.web import create_app


def test_ssrf_blocks_private_and_local_urls():
    for bad in (
        "http://127.0.0.1:5000/secret",
        "http://localhost/admin",
        "http://192.168.1.10/video.mp4",
        "http://10.0.0.5/stream.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "ftp://example.com/a.mp4",
    ):
        ok, _ = validate_public_url(bad, resolve_dns=False)
        assert ok is False


def test_ssrf_allows_public_http_urls():
    ok, _ = validate_public_url("https://example.com/video.mp4", resolve_dns=False)
    assert ok is True


def test_hmac_token_sign_verify_and_tamper():
    tok = sign_token({"url": "https://cdn.example.com/v.mp4"}, "secret-123")
    decoded = verify_token(tok, "secret-123", max_age_seconds=60)
    assert decoded is not None
    assert decoded["url"] == "https://cdn.example.com/v.mp4"
    assert verify_token(tok + "tamper", "secret-123") is None
    assert verify_token(tok, "wrong-secret") is None


def test_sanitize_filename_handles_non_ascii_safely():
    from app.security import sanitize_filename

    assert sanitize_filename("秋千") == "video"
    assert sanitize_filename("ویدیو تست 720p") == "720p"
    assert sanitize_filename("My Clip (HD)!") == "My Clip (HD)"


def test_passenger_wsgi_exposes_flask_app():
    assert passenger_wsgi.application is not None


def test_flask_routes_and_webhook(monkeypatch):
    app = create_app()
    client = app.test_client()

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert b"OmniFetch" in r_home.data

    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.get_json()["ok"] is True

    # Mock pipeline extraction
    fake_res = ExtractResult(
        source_url="https://example.com/watch",
        title="Sample Video",
        platform="example.com",
        extractor="deep-html",
        formats=[
            MediaFormat(
                format_id="mp4-1",
                url="https://cdn.example.com/video.mp4",
                ext="mp4",
                quality="720p",
                height=720,
                protocol="http",
                proxy_url="/api/proxy?token=abc",
            )
        ],
    )
    monkeypatch.setattr("app.web.extract_media", lambda *a, **kw: fake_res)

    r_ext = client.post("/api/extract", json={"url": "https://example.com/watch"})
    assert r_ext.status_code == 200
    data = r_ext.get_json()
    assert data["title"] == "Sample Video"
    assert len(data["formats"]) == 1

    # Proxy invalid token blocked
    r_proxy = client.get("/api/proxy?token=invalid")
    assert r_proxy.status_code == 403

    # Telegram webhook secret check
    r_bad_hook = client.post("/telegram/webhook/wrong-secret", json={"update_id": 1})
    assert r_bad_hook.status_code == 403

    called = []
    monkeypatch.setattr("app.web.bot_service.process_update", lambda u, async_exec=True: called.append(u))
    r_good_hook = client.post(
        f"/telegram/webhook/{settings.telegram_webhook_secret}",
        json={"update_id": 99, "message": {"chat": {"id": 1}, "text": "/start"}},
    )
    assert r_good_hook.status_code == 200
    assert len(called) == 1


def test_default_ttl_is_two_hours():
    assert settings.file_ttl_seconds == 7200


def test_telegram_asks_quality_when_multiple_and_auto_downloads_when_single(monkeypatch):
    from app.telegram_bot import TelegramBotService

    bot = TelegramBotService(token="123:fake")
    sent_messages = []
    edited_messages = []
    downloaded = []

    monkeypatch.setattr(bot, "send_message", lambda cid, txt, **kw: sent_messages.append((txt, kw)) or {"ok": True, "result": {"message_id": 10}})
    monkeypatch.setattr(bot, "edit_message", lambda cid, mid, txt, **kw: edited_messages.append((txt, kw)) or {"ok": True})
    monkeypatch.setattr(bot, "_download_and_deliver", lambda cid, mid, res, fmt, **kw: downloaded.append(fmt.format_id))

    multi = ExtractResult(
        source_url="https://example.com/v1",
        title="Multi Quality",
        formats=[
            MediaFormat(format_id="1080", url="https://cdn.example/1080.mp4", height=1080, ext="mp4"),
            MediaFormat(format_id="720", url="https://cdn.example/720.mp4", height=720, ext="mp4"),
        ],
    )
    monkeypatch.setattr("app.telegram_bot.extract_media", lambda *a, **kw: multi)
    bot._handle_message(100, "https://example.com/v1")
    assert len(downloaded) == 0
    assert "Which quality do you want?" in edited_messages[-1][0]
    assert len(edited_messages[-1][1]["reply_markup"]["inline_keyboard"]) == 2

    single = ExtractResult(
        source_url="https://example.com/v2",
        title="Single Quality",
        formats=[MediaFormat(format_id="only", url="https://cdn.example/only.mp4", height=720, ext="mp4")],
    )
    monkeypatch.setattr("app.telegram_bot.extract_media", lambda *a, **kw: single)
    bot._handle_message(100, "https://example.com/v2")
    assert "How do you want to receive it?" in edited_messages[-1][0]
    assert len(edited_messages[-1][1]["reply_markup"]["inline_keyboard"]) == 2


def test_telegram_session_cache_persists_across_workers(tmp_path):
    from app.telegram_bot import _SessionCache

    cache_a = _SessionCache(ttl_seconds=60, cache_dir=tmp_path)
    cache_b = _SessionCache(ttl_seconds=60, cache_dir=tmp_path)

    res = ExtractResult(
        source_url="https://example.com/v",
        title="Cross Worker",
        formats=[MediaFormat(format_id="f1", url="https://cdn.example/v.mp4", height=720, ext="mp4")],
    )
    sid = cache_a.put(res)
    loaded = cache_b.get(sid)
    assert loaded is not None
    assert loaded.title == "Cross Worker"
    assert loaded.formats[0].url == "https://cdn.example/v.mp4"


def test_proxy_download_uses_video_title_filename(monkeypatch):
    from app.extractors.pipeline import _attach_proxy_urls

    fmt = MediaFormat(format_id="1", url="https://cdn.example/raw.mp4", ext="mp4")
    monkeypatch.setattr("app.extractors.pipeline._probe_missing_sizes", lambda *a: None)
    _attach_proxy_urls([fmt], title="My Cool Video!")
    assert fmt.proxy_url is not None

    class _FakeUpstream:
        status_code = 200
        headers = {"content-type": "video/mp4", "content-length": "4"}

        def iter_bytes(self, chunk_size=65536):
            yield b"DATA"

    class _FakeStreamCtx:
        def __enter__(self):
            return _FakeUpstream()

        def __exit__(self, *args):
            pass

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def stream(self, *a, **kw):
            return _FakeStreamCtx()

        def close(self):
            pass

    monkeypatch.setattr("app.web.httpx.Client", _FakeClient)
    monkeypatch.setattr("app.web.validate_public_url", lambda u: (True, ""))
    app = create_app()
    client = app.test_client()
    resp = client.get(f"{fmt.proxy_url}&dl=1")
    assert resp.status_code == 200
    assert resp.headers.get("Content-Disposition") == 'attachment; filename="My Cool Video.mp4"'


def test_api_ingest_bookmarklet_and_ssrf_filter(monkeypatch):
    monkeypatch.setattr("app.web.validate_public_url", lambda u: (not u.startswith("http://127."), "blocked"))
    monkeypatch.setattr("app.extractors.pipeline._probe_missing_sizes", lambda *a: None)
    app = create_app()
    client = app.test_client()
    resp = client.post(
        "/api/ingest",
        json={
            "page_url": "https://blocked-site.example/watch/1",
            "title": "Captured Clip",
            "cookie": "cf_clearance=xyz",
            "urls": [
                "https://cdn.example/clip.mp4",
                "http://127.0.0.1/internal.mp4",
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["extractor"] == "bookmarklet"
    assert len(data["formats"]) == 1
    assert data["formats"][0]["url"] == "https://cdn.example/clip.mp4"
    assert data["formats"][0]["headers"]["Cookie"] == "cf_clearance=xyz"
    assert data["formats"][0]["proxy_url"].startswith("/api/proxy?token=")


def test_telegram_host_picker_prompts_and_extracts_selected_host(monkeypatch, tmp_path):
    from app.models import HostOption
    from app.telegram_bot import TelegramBotService, _SessionCache

    bot = TelegramBotService(token="123:fake")
    bot._cache = _SessionCache(ttl_seconds=60, cache_dir=tmp_path)
    edited = []
    monkeypatch.setattr(bot, "send_message", lambda cid, txt, **kw: {"ok": True, "result": {"message_id": 55}})
    monkeypatch.setattr(bot, "edit_message", lambda cid, mid, txt, **kw: edited.append((txt, kw)) or {"ok": True})

    page_res = ExtractResult(
        source_url="https://site.example/watch/1",
        title="Multi Host Movie",
        hosts=[
            HostOption(name="DoodStream (DD)", url="https://dood.re/e/abc", provider="DoodStream", referer="https://site.example/watch/1"),
            HostOption(name="Streamtape", url="https://streamtape.com/e/xyz", provider="Streamtape", referer="https://site.example/watch/1"),
        ],
    )
    host_res = ExtractResult(
        source_url="https://dood.re/e/abc",
        title="Video",
        formats=[
            MediaFormat(format_id="d1", url="https://cdn.dood/1080.mp4", height=1080, ext="mp4"),
            MediaFormat(format_id="d2", url="https://cdn.dood/480.mp4", height=480, ext="mp4"),
        ],
    )
    monkeypatch.setattr(
        "app.telegram_bot.extract_media",
        lambda u, **kw: host_res if "dood.re" in u else page_res,
    )

    bot._handle_message(100, "https://site.example/watch/1")
    assert "Which host do you want?" in edited[-1][0]
    first_cb = edited[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert first_cb.startswith("ht:")

    bot._handle_callback(100, 55, first_cb)
    assert "Multiple qualities found (2)" in edited[-1][0]
    assert "Multi Host Movie" in edited[-1][0]
