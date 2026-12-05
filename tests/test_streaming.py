import asyncio
import json

import pytest

from bridge import streaming

PAGE = "https://www.pornhub.com/view_video.php?viewkey=a"
INFO = {"url": "https://cdn.example/v.mp4", "http_headers": {"Referer": "r"}, "protocol": "https"}


@pytest.fixture
def resolve_calls(monkeypatch):
    calls = []

    def use(info):
        async def fake_resolve(page_url):
            calls.append(page_url)
            return info

        monkeypatch.setattr(streaming, "_resolve", fake_resolve)
        return calls

    return use


def test_supported_pages():
    for url in [
        "https://www.pornhub.com/view_video.php?viewkey=a",
        "https://de.pornhub.com/x",
        "https://xhamster.com/videos/a",
    ]:
        assert streaming.is_supported_page(url) is True, url
    for url in [
        "http://www.pornhub.com/x",
        "https://pornhub.com.evil.example/x",
        "https://evil-pornhub.com/x",
        "https://127.0.0.1/x",
        "https://localhost/x",
        "not a url",
    ]:
        assert streaming.is_supported_page(url) is False, url


def test_open_stream_uses_cache(resolve_calls):
    calls = resolve_calls(INFO)
    first = asyncio.run(streaming.open_stream(PAGE))
    second = asyncio.run(streaming.open_stream(PAGE))
    assert first.id == second.id
    assert len(calls) == 1
    assert first.media_url == "https://cdn.example/v.mp4"
    assert first.headers == {"Referer": "r"}
    assert first.is_hls is False
    assert streaming.get_stream(first.id) is first


def test_open_stream_rejects_unsupported(resolve_calls):
    calls = resolve_calls(INFO)
    with pytest.raises(ValueError, match="UNSUPPORTED_SITE"):
        asyncio.run(streaming.open_stream("https://evil.example/x"))
    assert calls == []


def test_hls_flag(resolve_calls):
    resolve_calls({**INFO, "url": "https://cdn.example/v.m3u8?expire=2000000000", "protocol": "m3u8_native"})
    stream = asyncio.run(streaming.open_stream(PAGE))
    assert stream.is_hls is True
    assert stream.expires_at == 2000000000 - 60


def test_expired_cache_resolves_again(resolve_calls, monkeypatch):
    calls = resolve_calls(INFO)
    stream = asyncio.run(streaming.open_stream(PAGE))
    monkeypatch.setattr(streaming.time, "time", lambda: stream.expires_at + 1)
    again = asyncio.run(streaming.open_stream(PAGE))
    assert len(calls) == 2
    assert again.id == stream.id


def test_unknown_id():
    assert streaming.get_stream("nope") is None


def test_concurrent_starts_share_one_resolve(monkeypatch):
    calls = []

    async def fake_resolve(page_url):
        calls.append(page_url)
        await asyncio.sleep(0.05)
        return INFO

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)

    async def start_twice():
        return await asyncio.gather(streaming.open_stream(PAGE), streaming.open_stream(PAGE))

    first, second = asyncio.run(start_twice())
    assert first is second
    assert calls == [PAGE]


def test_at_most_two_resolves_at_once(monkeypatch):
    running = []
    peak = []

    async def fake_resolve(page_url):
        running.append(page_url)
        peak.append(len(running))
        await asyncio.sleep(0.05)
        running.remove(page_url)
        return INFO

    monkeypatch.setattr(streaming, "_resolve", fake_resolve)
    pages = [f"https://www.pornhub.com/view_video.php?viewkey={i}" for i in range(5)]

    async def start_all():
        return await asyncio.gather(*(streaming.open_stream(page) for page in pages))

    streams = asyncio.run(start_all())
    assert len({stream.id for stream in streams}) == 5
    assert streaming._MAX_RESOLVES == 2
    assert max(peak) == 2


def test_resolve_never_uses_the_generic_extractor(monkeypatch):
    seen = []

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return json.dumps(INFO).encode(), b""

    async def fake_exec(*args, **kwargs):
        seen.append(args)
        return FakeProc()

    monkeypatch.setattr(streaming, "get_ytdlp_path", lambda: "yt-dlp")
    monkeypatch.setattr(streaming.asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(streaming._resolve(PAGE)) == INFO
    args = list(seen[0])
    assert args[args.index("--ies") + 1] == "default,-generic"
    assert args[args.index("-f") + 1] == streaming._FORMAT
    assert args[-1] == PAGE
