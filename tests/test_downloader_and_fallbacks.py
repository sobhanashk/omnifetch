"""Tests for pure-Python AES-128 HLS decryption and X.com / Reddit fallbacks."""

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.downloader import _decrypt_aes128
from app.extractors import ytdlp_extractor
from app.extractors.http_client import HttpResponse


def test_decrypt_aes128_roundtrip():
    key = b"0123456789abcdef"
    iv = b"abcdef9876543210"
    plaintext = b"TS_SEGMENT_FAKE_PAYLOAD_BYTES"
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len

    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    assert _decrypt_aes128(ciphertext, key, iv) == plaintext


def test_fxtwitter_fallback_parses_x_video(monkeypatch):
    class _FakeFxClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, url, **kw):
            return HttpResponse(
                url=url,
                status_code=200,
                content_type="application/json",
                text='{"tweet":{"text":"Demo X video","author":{"screen_name":"demo"},"media":{"videos":[{"url":"https://video.twimg.com/demo.mp4","width":1280,"height":720,"duration":12.5,"thumbnail_url":"https://pbs.twimg.com/thumb.jpg","variants":[{"url":"https://video.twimg.com/demo.m3u8","content_type":"application/x-mpegURL"}]}]}}}',
            )

        def close(self):
            pass

    monkeypatch.setattr(ytdlp_extractor, "SmartHttpClient", _FakeFxClient)
    res = ytdlp_extractor._fallback_fxtwitter("https://x.com/demo/status/123456789", 10, None)
    assert res is not None
    assert res.platform == "x"
    assert res.uploader == "@demo"
    assert len(res.formats) == 2


def test_reddit_json_fallback_parses_reddit_video(monkeypatch):
    class _FakeRedditClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, url, **kw):
            return HttpResponse(
                url=url,
                status_code=200,
                content_type="application/json",
                text='[{"data":{"children":[{"data":{"title":"Reddit Clip","author":"tester","thumbnail":"https://b.thumbs.redditmedia.com/x.jpg","secure_media":{"reddit_video":{"fallback_url":"https://v.redd.it/abc/DASH_720.mp4","hls_url":"https://v.redd.it/abc/HLSPlaylist.m3u8","height":720,"width":1280,"duration":15}}}}]}}]',
            )

        def close(self):
            pass

    monkeypatch.setattr(ytdlp_extractor, "SmartHttpClient", _FakeRedditClient)
    res = ytdlp_extractor._fallback_reddit_json("https://www.reddit.com/r/videos/comments/abc/demo/", 10, None)
    assert res is not None
    assert res.platform == "reddit"
    assert len(res.formats) == 2
    assert any(f.protocol == "hls" and f.has_audio for f in res.formats)


def test_parallel_range_download_reassembles_exact_bytes(tmp_path, monkeypatch):
    from app import downloader

    payload = bytes((i % 251 for i in range(15000)))

    class _FakeResp:
        def __init__(self, start: int, end: int):
            self.status_code = 206
            self.data = payload[start : end + 1]

        def iter_content(self, chunk_size=1024):
            for i in range(0, len(self.data), chunk_size):
                yield self.data[i : i + chunk_size]

    class _FakeCurl:
        @staticmethod
        def get(url, headers=None, **kw):
            rng = headers["Range"].removeprefix("bytes=")
            s, e = rng.split("-", 1)
            return _FakeResp(int(s), int(e))

    monkeypatch.setattr(downloader, "curl_requests", _FakeCurl)
    out = tmp_path / "video.mp4"
    progress_calls = []
    downloader._download_http_parallel(
        "https://cdn.example/video.mp4",
        out,
        {},
        len(payload),
        workers=6,
        progress_cb=lambda pct, dl, tot, spd: progress_calls.append(pct),
    )
    assert out.read_bytes() == payload
    assert progress_calls[-1] == 100.0


def test_parallel_download_cancel_deletes_partial_file(tmp_path, monkeypatch):
    import pytest
    from app import downloader

    out = tmp_path / "cancel.mp4"
    with pytest.raises(downloader.DownloadCancelledError):
        downloader._download_http_parallel(
            "https://cdn.example/video.mp4",
            out,
            {},
            15000,
            workers=6,
            cancel_check=lambda: True,
        )
    assert not out.exists()


def test_http_stream_resumes_from_offset_and_refreshes_url_on_error(tmp_path, monkeypatch):
    from app import downloader

    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    calls = []

    class _FlakyResp:
        def __init__(self, status_code: int, data: bytes, total: int | None = None):
            self.status_code = status_code
            self._data = data
            self.headers = {"content-length": str(total if total is not None else len(data))}

        def iter_content(self, chunk_size=262144):
            if self._data:
                yield self._data

    class _FlakyCurl:
        @staticmethod
        def get(url, headers=None, **kw):
            calls.append((url, headers.get("Range")))
            if len(calls) == 1:
                # Deliver only first 10 bytes then drop early.
                return _FlakyResp(200, payload[:10], total=len(payload))
            if len(calls) == 2:
                # Simulate expired token on first resume retry.
                return _FlakyResp(403, b"")
            # After refresh_cb runs, resume cleanly from byte 10!
            rng = headers["Range"].removeprefix("bytes=").rstrip("-")
            offset = int(rng)
            return _FlakyResp(206, payload[offset:])

    monkeypatch.setattr(downloader, "curl_requests", _FlakyCurl)
    monkeypatch.setattr(downloader, "_probe_range_support", lambda *a, **kw: None)
    monkeypatch.setattr(downloader, "_sleep_cancelable", lambda *a, **kw: None)

    refreshed = []
    out = tmp_path / "resumed.mp4"
    downloader._download_http_stream(
        "https://cdn.example/old.mp4",
        out,
        {},
        refresh_cb=lambda: refreshed.append(1) or ("https://cdn.example/fresh.mp4", {}),
    )
    assert out.read_bytes() == payload
    assert len(refreshed) == 1
    assert calls[-1] == ("https://cdn.example/fresh.mp4", "bytes=10-")
