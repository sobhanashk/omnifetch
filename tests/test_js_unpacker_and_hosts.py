"""Unit tests for JS unpacker, third-party host resolvers, and HLS/DASH parsers."""

from app.extractors.hls_parser import estimate_m3u8_duration, parse_mpd, parse_m3u8
from app.extractors.host_resolvers import resolve_third_party_host
from app.extractors.http_client import SmartHttpClient
from app.extractors.js_unpacker import decode_js_escapes, expand_script_variants, unpack_packed_js


def test_unpack_packed_js_extracts_hls_source():
    packed = (
        "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p}"
        "('0.1({2:[{3:\"4://5.6/7/8.9\"}]});',10,10,'jwplayer|setup|sources|file|https|cdn|example|vid|master|m3u8'.split('|')))"
    )
    unpacked = unpack_packed_js(packed)
    assert len(unpacked) == 1
    assert 'https://cdn.example/vid/master.m3u8' in unpacked[0]


def test_decode_js_escapes_and_atob():
    raw = r'var u = "https:\/\/cdn.site.com\/v\x2fclip.mp4"; var b = atob("aHR0cHM6Ly9zdHJlYW0udGVzdC9wbGF5Lm0zdTg=");'
    decoded = decode_js_escapes(raw)
    assert "https://cdn.site.com/v/clip.mp4" in decoded
    assert "https://stream.test/play.m3u8" in decoded


def test_streamtape_resolver():
    html = """
    <script>
    document.getElementById('robotlink').innerHTML = '//streamtape.com/get_' + ('xxxyyyvideo?id=123&expires=999').substring(6);
    </script>
    """
    client = SmartHttpClient()
    try:
        formats = resolve_third_party_host("https://streamtape.com/e/abc", html, client)
    finally:
        client.close()
    assert len(formats) == 1
    assert formats[0].url == "https://streamtape.com/get_video?id=123&expires=999&stream=1"


def test_mixdrop_packed_resolver():
    packed = (
        "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p}"
        "('0.1=\"//2.3/4/5.6\";',7,7,'MDCore|wurl|s1|mixdrop|v|abc123|mp4'.split('|')))"
    )
    client = SmartHttpClient()
    try:
        formats = resolve_third_party_host("https://mixdrop.co/e/abc123", packed, client)
    finally:
        client.close()
    assert len(formats) == 1
    assert formats[0].url == "https://s1.mixdrop/v/abc123.mp4"


def test_expand_script_variants_includes_decoded():
    raw = r'{"file":"https:\/\/host.invalid\/hls\/index.m3u8"}'
    variants = expand_script_variants(raw)
    assert any("https://host.invalid/hls/index.m3u8" in v for v in variants)


def test_parse_m3u8_master_and_audio():
    m3u8 = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",URI="audio_en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720,FRAME-RATE=30,CODECS="avc1.4d401f"
720p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
360p/index.m3u8
"""
    formats = parse_m3u8("https://cdn.example.com/hls/master.m3u8", m3u8)
    assert len(formats) == 3
    assert formats[0].height == 720
    assert formats[0].url == "https://cdn.example.com/hls/720p/index.m3u8"
    assert formats[2].is_audio_only is True
    assert formats[2].url == "https://cdn.example.com/hls/audio_en.m3u8"


def test_parse_mpd_representations():
    mpd = """<?xml version="1.0"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet mimeType="video/mp4">
          <Representation width="1920" height="1080" bandwidth="4500000" mimeType="video/mp4" codecs="avc1.640028"/>
        </AdaptationSet>
      </Period>
    </MPD>"""
    formats = parse_mpd("https://cdn.example.com/dash/manifest.mpd", mpd)
    assert len(formats) == 1
    assert formats[0].height == 1080
    assert formats[0].protocol == "dash"


def test_kvs_player_resolver():
    html = """
    <script>
    var flashvars = {
      license_code: '$123456789012345',
      video_url: 'https://cdn.site.example/get_file/1/abc/1000/1001/1001.mp4/?br=500',
      video_url_text: '480p',
      video_alt_url: 'https://cdn.site.example/videos/not-a-video-page/',
      video_alt_url_text: '1080p',
      video_alt_url2: 'https://cdn.site.example/get_file/1/def/1000/1001/1001_720p.mp4/',
      video_alt_url2_text: '720p'
    };
    </script>
    """
    client = SmartHttpClient()
    try:
        formats = resolve_third_party_host("https://cdn.site.example/videos/demo/", html, client)
    finally:
        client.close()
    urls = {f.url for f in formats}
    assert "https://cdn.site.example/get_file/1/abc/1000/1001/1001.mp4/?br=500" in urls
    assert "https://cdn.site.example/get_file/1/def/1000/1001/1001_720p.mp4/" in urls
    assert "https://cdn.site.example/videos/not-a-video-page/" not in urls


def test_estimate_m3u8_duration():
    pl = "#EXTM3U\n#EXTINF:10.5,\nseg1.ts\n#EXTINF:9.5,\nseg2.ts\n#EXT-X-ENDLIST\n"
    assert estimate_m3u8_duration(pl) == 20.0
