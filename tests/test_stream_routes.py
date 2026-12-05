import io
from urllib.error import HTTPError

from bridge import server, streaming
from bridge.streaming import STREAM_PATH_PREFIX, STREAM_START_PATH

FUNSCRIPTED = {"Origin": "https://funscripted.com"}
PAGE = "https://www.pornhub.com/view_video.php?viewkey=a"


def test_capabilities_has_stream(client):
    assert "stream" in client.get("/capabilities").json()["capabilities"]


class _Upstream:
    def close(self):
        pass


def _fake_open_stream(monkeypatch):
    async def fake_open(page_url):
        assert page_url == PAGE
        return streaming.Stream("abc", page_url, "https://cdn.example/v.mp4", {}, False, 4102444800.0, [])

    monkeypatch.setattr(server, "open_stream", fake_open)


def _http_error(code):
    return HTTPError("https://cdn.example/v.mp4", code, "refused", {}, io.BytesIO())


def test_start_stream_ok(client, monkeypatch):
    _fake_open_stream(monkeypatch)
    ranges = []

    def fake_urlopen(url, headers, range_header):
        ranges.append(range_header)
        return _Upstream()

    monkeypatch.setattr(streaming, "_urlopen", fake_urlopen)
    response = client.post(STREAM_START_PATH, json={"url": PAGE}, headers=FUNSCRIPTED)
    assert response.status_code == 200
    assert response.json()["stream_url"].startswith("http://127.0.0.1:9876/")
    assert response.json()["stream_url"] == f"http://127.0.0.1:9876{STREAM_PATH_PREFIX}abc"
    assert response.headers["access-control-allow-origin"] == "https://funscripted.com"
    assert ranges == ["bytes=0-0"]


def test_start_stream_upstream_refused_twice(client, monkeypatch):
    _fake_open_stream(monkeypatch)
    calls = []

    def fake_urlopen(url, headers, range_header):
        calls.append(url)
        raise _http_error(403)

    async def fake_resolve(page_url):
        return {"url": "https://cdn.example/v2.mp4", "protocol": "https"}

    monkeypatch.setattr(streaming, "_urlopen", fake_urlopen)
    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    response = client.post(STREAM_START_PATH, json={"url": PAGE}, headers=FUNSCRIPTED)
    assert response.status_code == 502
    assert response.json() == {"error": "Could not load this video", "code": "RESOLVE_FAILED"}
    assert len(calls) == 2


def test_start_stream_unsupported(client, monkeypatch):
    calls = []

    async def fake_resolve(page_url):
        calls.append(page_url)
        return {}

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    response = client.post(STREAM_START_PATH, json={"url": "https://evil.example/x"}, headers=FUNSCRIPTED)
    assert response.status_code == 400
    assert response.json()["code"] == "UNSUPPORTED_SITE"
    assert calls == []


def test_start_stream_resolve_failed(client, monkeypatch):
    async def fake_resolve(page_url):
        raise ValueError("Video unavailable")

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    response = client.post(STREAM_START_PATH, json={"url": PAGE}, headers=FUNSCRIPTED)
    assert response.status_code == 502
    assert response.json() == {"error": "Could not load this video", "code": "RESOLVE_FAILED"}


def test_stream_unknown_id_404(client):
    assert client.get(f"{STREAM_PATH_PREFIX}nope", headers=FUNSCRIPTED).status_code == 404
    assert client.get(f"{STREAM_PATH_PREFIX}nope/0", headers=FUNSCRIPTED).status_code == 404


def test_start_stream_spawn_error_hides_path(client, monkeypatch):
    async def fake_resolve(page_url):
        raise FileNotFoundError(2, "No such file or directory", "/Users/someone/.scriptcompiler-bridge/bin/yt-dlp")

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    response = client.post(STREAM_START_PATH, json={"url": PAGE}, headers=FUNSCRIPTED)
    assert response.status_code == 502
    assert response.json() == {"error": "Could not load this video", "code": "RESOLVE_FAILED"}
    assert "/Users/" not in response.text
