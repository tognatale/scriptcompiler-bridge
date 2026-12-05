import asyncio
import http.client
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.responses import StreamingResponse

from bridge import streaming

DATA = bytes(range(256)) * 4096
REAL_ADDRESS_CHECK = streaming._is_public_address


class Upstream:
    def __init__(self):
        self.forbid = 0
        self.redirect = None
        self.content_type = "video/mp4"
        self.requests = []
        self.url = ""


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setattr(streaming, "_is_public_address", lambda ip: str(ip) == "127.0.0.1" or REAL_ADDRESS_CHECK(ip))
    state = Upstream()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests.append(self.headers)
            if state.forbid:
                state.forbid -= 1
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if state.redirect:
                self.send_response(302)
                self.send_header("Location", state.redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            range_header = self.headers.get("Range")
            if range_header:
                first, last = range_header.removeprefix("bytes=").split("-")
                start = int(first)
                if start >= len(DATA):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(DATA)}")
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = int(last) if last else len(DATA) - 1
                body = DATA[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
            else:
                body = DATA
                self.send_response(200)
            self.send_header("Content-Type", state.content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_port}/v.mp4"
    yield state
    httpd.shutdown()
    httpd.server_close()


def make_stream(media_url, headers=None, is_hls=False):
    return streaming.Stream(
        id="s1",
        page_url="https://www.pornhub.com/view_video.php?viewkey=a",
        media_url=media_url,
        headers=headers or {},
        is_hls=is_hls,
        expires_at=4102444800.0,
        segments=[],
    )


def call(coro):
    async def go():
        response = await coro
        if isinstance(response, StreamingResponse):
            body = b"".join([chunk async for chunk in response.body_iterator])
        else:
            body = response.body
        return response, body

    return asyncio.run(go())


def test_relay_full(upstream):
    response, body = call(streaming.relay(make_stream(upstream.url), None))
    assert response.status_code == 200
    assert body == DATA
    assert response.headers["accept-ranges"] == "bytes"


def test_relay_range(upstream):
    response, body = call(streaming.relay(make_stream(upstream.url), "bytes=100-199"))
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 100-199/1048576"
    assert body == DATA[100:200]
    assert len(body) == 100


def test_relay_reresolves_once_on_403(upstream, monkeypatch):
    refreshes = []

    async def refresh(stream):
        refreshes.append(stream.id)
        return stream

    monkeypatch.setattr(streaming, "refresh_stream", refresh)
    stream = make_stream(upstream.url)

    upstream.forbid = 1
    response, body = call(streaming.relay(stream, "bytes=0-99"))
    assert response.status_code == 206
    assert body == DATA[:100]
    assert len(refreshes) == 1

    refreshes.clear()
    upstream.forbid = 2
    response, _ = call(streaming.relay(stream, "bytes=0-99"))
    assert response.status_code == 502
    assert len(refreshes) == 1


def test_relay_passes_headers(upstream):
    stream = make_stream(upstream.url, headers={"Referer": "https://www.pornhub.com/"})
    call(streaming.relay(stream, "bytes=0-9"))
    assert upstream.requests[-1].get("Referer") == "https://www.pornhub.com/"
    assert upstream.requests[-1].get("Range") == "bytes=0-9"


MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\nlow/index.m3u8\n"
MEDIA = (
    "#EXTM3U\n"
    "#EXT-X-TARGETDURATION:10\n"
    '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
    "#EXTINF:10,\n"
    "seg0.ts\n"
    "#EXTINF:10,\n"
    "seg1.ts\n"
    "#EXT-X-ENDLIST\n"
)


def test_rewrite_playlist():
    stream = make_stream("https://cdn.example/hls/master.m3u8", is_hls=True)
    master = streaming.rewrite_playlist(MASTER, "https://cdn.example/hls/master.m3u8", stream, "/p")
    media = streaming.rewrite_playlist(MEDIA, "https://cdn.example/hls/low/index.m3u8", stream, "/p")
    assert master.splitlines() == ["#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=1000000", "/p/0"]
    assert media.splitlines() == [
        "#EXTM3U",
        "#EXT-X-TARGETDURATION:10",
        '#EXT-X-KEY:METHOD=AES-128,URI="/p/1"',
        "#EXTINF:10,",
        "/p/2",
        "#EXTINF:10,",
        "/p/3",
        "#EXT-X-ENDLIST",
    ]
    assert stream.segments == [
        "https://cdn.example/hls/low/index.m3u8",
        "https://cdn.example/hls/low/key.bin",
        "https://cdn.example/hls/low/seg0.ts",
        "https://cdn.example/hls/low/seg1.ts",
    ]
    assert "cdn.example" not in master + media


def test_segment_out_of_range():
    response, _ = call(streaming.relay_segment(make_stream("https://cdn.example/v.m3u8", is_hls=True), 99, None))
    assert response.status_code == 404


@pytest.fixture
def connects(monkeypatch):
    hosts = []
    real_connect = http.client.HTTPConnection.connect

    def spy(self):
        hosts.append(self.host)
        return real_connect(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", spy)
    return hosts


def test_playlist_entries_to_private_addresses_are_refused(connects):
    stream = make_stream("https://cdn.example/hls/v.m3u8", is_hls=True)
    playlist = "#EXTM3U\n" + "".join(
        f"#EXTINF:10,\n{url}\n"
        for url in ["http://127.0.0.1:9876/settings", "http://localhost:9876/health", "http://10.0.0.1/seg.ts", "https://192.168.1.1/seg.ts"]
    )
    streaming.rewrite_playlist(playlist, "https://cdn.example/hls/v.m3u8", stream, "/p")
    for index in range(4):
        response, _ = call(streaming.relay_segment(stream, index, None))
        assert response.status_code == 502
    assert connects == []


def test_redirect_to_private_address_is_refused(upstream, connects, monkeypatch):
    refreshes = []

    async def refresh(stream):
        refreshes.append(stream.id)
        return stream

    monkeypatch.setattr(streaming, "refresh_stream", refresh)
    upstream.redirect = "http://192.168.1.1/v.mp4"
    response, _ = call(streaming.relay(make_stream(upstream.url), None))
    assert response.status_code == 502
    assert connects == ["127.0.0.1"]
    assert refreshes == []


def test_segment_cap():
    assert streaming._MAX_SEGMENTS == 20000
    stream = make_stream("https://cdn.example/hls/v.m3u8", is_hls=True)
    stream.segments = [f"https://cdn.example/hls/{i}.ts" for i in range(20000)]
    out = streaming.rewrite_playlist("#EXTM3U\n#EXTINF:10,\nnew.ts\n0.ts\n", "https://cdn.example/hls/v.m3u8", stream, "/p")
    assert out.splitlines() == ["#EXTM3U", "#EXTINF:10,", "/p/20000", "/p/0"]
    assert len(stream.segments) == 20000
    response, _ = call(streaming.relay_segment(stream, 20000, None))
    assert response.status_code == 404


def test_stream_cap(monkeypatch):
    async def fake_resolve(page_url):
        return {"url": "https://cdn.example/v.mp4", "http_headers": {}, "protocol": "https"}

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)

    async def open_many():
        return [await streaming.open_stream(f"https://www.pornhub.com/view_video.php?viewkey={i}") for i in range(51)]

    streams = asyncio.run(open_many())
    assert len(streaming._streams) == 50
    assert streaming.get_stream(streams[0].id) is None
    assert streaming.get_stream(streams[1].id) is streams[1]
    assert streaming.get_stream(streams[50].id) is streams[50]


def test_unsafe_content_type_becomes_octet_stream(upstream):
    upstream.content_type = "text/html; charset=utf-8"
    response, body = call(streaming.relay(make_stream(upstream.url), "bytes=0-9"))
    assert response.status_code == 206
    assert body == DATA[:10]
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"


def test_default_referer_is_the_page_origin(upstream, monkeypatch):
    infos = [
        {"url": upstream.url, "http_headers": {"User-Agent": "UA"}, "protocol": "https"},
        {"url": upstream.url, "http_headers": {"Referer": "https://www.redtube.com/own"}, "protocol": "https"},
    ]

    async def fake_resolve(page_url):
        return infos.pop(0)

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    stream = asyncio.run(streaming.open_stream("https://www.redtube.com/123456"))
    call(streaming.relay(stream, "bytes=0-9"))
    assert upstream.requests[-1].get("Referer") == "https://www.redtube.com/"

    asyncio.run(streaming.refresh_stream(stream))
    call(streaming.relay(stream, "bytes=0-9"))
    assert upstream.requests[-1].get("Referer") == "https://www.redtube.com/own"


def test_range_past_end_passes_416(upstream, monkeypatch):
    refreshes = []

    async def refresh(stream):
        refreshes.append(stream.id)
        return stream

    monkeypatch.setattr(streaming, "refresh_stream", refresh)
    response, body = call(streaming.relay(make_stream(upstream.url), "bytes=52428800-"))
    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */1048576"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert body == b""
    assert refreshes == []


def test_peer_address_is_checked_after_connect(upstream, monkeypatch):
    monkeypatch.setattr(streaming, "_is_public_address", REAL_ADDRESS_CHECK)
    monkeypatch.setattr(streaming, "_check_upstream", lambda url: None)
    response, _ = call(streaming.relay(make_stream(upstream.url), None))
    assert response.status_code == 502
    assert upstream.requests == []


def test_playlist_larger_than_cap_is_refused(upstream, monkeypatch):
    assert streaming._MAX_PLAYLIST_BYTES == 8 * 1024 * 1024
    monkeypatch.setattr(streaming, "_MAX_PLAYLIST_BYTES", 1000)
    response, _ = call(streaming.relay(make_stream(upstream.url, is_hls=True), None))
    assert response.status_code == 502


def test_part_403_does_not_resolve_again(upstream, monkeypatch):
    refreshes = []

    async def refresh(stream):
        refreshes.append(stream.id)
        return stream

    monkeypatch.setattr(streaming, "refresh_stream", refresh)
    stream = make_stream("https://cdn.example/hls/v.m3u8", is_hls=True)
    stream.segments = [upstream.url]
    upstream.forbid = 1
    response, _ = call(streaming.relay_segment(stream, 0, None))
    assert response.status_code == 502
    assert refreshes == []
    assert len(upstream.requests) == 1


def test_relay_ignores_system_proxy(upstream, monkeypatch):
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        proxy = f"http://127.0.0.1:{dead.getsockname()[1]}"
        for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
            monkeypatch.setenv(name, proxy)
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(streaming, "_opener", streaming._build_opener())
        response, body = call(streaming.relay(make_stream(upstream.url), "bytes=0-9"))
    assert response.status_code == 206
    assert body == DATA[:10]
    assert len(upstream.requests) == 1
