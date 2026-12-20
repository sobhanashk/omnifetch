"""Tests for deep HTML/JS/iframe recursive extraction using a mocked HTTP client."""

from app.extractors import deep_extractor
from app.extractors.http_client import HttpResponse


class _FakeHttpClient:
    def __init__(self, *args, **kwargs):
        self.pages = {
            "https://obscure-site.example/watch/42": HttpResponse(
                url="https://obscure-site.example/watch/42",
                status_code=200,
                content_type="text/html",
                text="""
                <html>
                  <head>
                    <meta property="og:title" content="Custom Indie Film" />
                    <meta property="og:image" content="/poster.jpg" />
                  </head>
                  <body>
                    <iframe data-src="https://embed-host.example/e/xyz99"></iframe>
                  </body>
                </html>
                """,
            ),
            "https://embed-host.example/e/xyz99": HttpResponse(
                url="https://embed-host.example/e/xyz99",
                status_code=200,
                content_type="text/html",
                text=(
                    "<script>"
                    "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p}"
                    "('0.1({2:[{3:\"4://5.6/7/8.9\"}]});',10,10,'jwplayer|setup|sources|file|https|media|embed-host|s|master|m3u8'.split('|')))"
                    "</script>"
                ),
            ),
            "https://media.embed-host/s/master.m3u8": HttpResponse(
                url="https://media.embed-host/s/master.m3u8",
                status_code=200,
                content_type="application/vnd.apple.mpegurl",
                text="""#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=854x480
480.m3u8
""",
            ),
        }

    def get(self, url, referer=None, headers=None, timeout=None):
        if url in self.pages:
            return self.pages[url]
        return HttpResponse(url=url, status_code=404, content_type="text/html", text="")

    def close(self):
        pass


def test_deep_extractor_follows_lazy_iframe_unpacks_js_and_expands_hls(monkeypatch):
    monkeypatch.setattr(deep_extractor, "SmartHttpClient", _FakeHttpClient)
    monkeypatch.setattr(deep_extractor, "validate_public_url", lambda u: (True, ""))

    res = deep_extractor.extract_deep("https://obscure-site.example/watch/42")
    assert res.title == "Custom Indie Film"
    assert res.thumbnail == "https://obscure-site.example/poster.jpg"
    urls = {f.url for f in res.formats}
    assert "https://media.embed-host/s/1080.m3u8" in urls
    assert "https://media.embed-host/s/480.m3u8" in urls
    assert res.formats[0].height == 1080
    assert res.formats[0].headers.get("Referer") == "https://embed-host.example/e/xyz99"


def test_deep_extractor_discovers_hidden_third_party_host_buttons(monkeypatch):
    class _HostButtonsClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, url, referer=None, headers=None, timeout=None):
            return HttpResponse(
                url=url,
                status_code=200,
                content_type="text/html",
                text="""
                <html>
                  <head><title>Hidden Mirrors Page</title></head>
                  <body>
                    <button data-url="https://dood.re/e/abc123">DD</button>
                    <a href="https://streamtape.com/e/xyz789">Streamtape</a>
                    <li onclick="loadPlayer('https://mixdrop.co/e/m456')">Mixdrop</li>
                  </body>
                </html>
                """,
            )

        def close(self):
            pass

    monkeypatch.setattr(deep_extractor, "SmartHttpClient", _HostButtonsClient)
    monkeypatch.setattr(deep_extractor, "validate_public_url", lambda u, **kw: (True, ""))
    res = deep_extractor.extract_deep("https://custom-streaming.example/video/1")
    assert len(res.hosts) == 3
    names = [h.name for h in res.hosts]
    assert any("DoodStream" in n and "DD" in n for n in names)
    assert any("Streamtape" in n for n in names)
    assert any("Mixdrop" in n for n in names)
