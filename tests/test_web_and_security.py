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
