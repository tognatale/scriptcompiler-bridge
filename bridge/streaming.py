import asyncio
import http.client
import json
import logging
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlparse

from starlette.responses import Response, StreamingResponse

from .url_loader import _impersonate_args, _yt_dlp_error
from .ytdlp_utils import get_ytdlp_path

logger = logging.getLogger(__name__)

STREAM_START_PATH = "/videos/relay/start"
STREAM_PATH_PREFIX = "/videos/relay/"

VIDEO_SITES = (
    "pornhub.com", "eporner.com", "xvideos.com", "xhamster.com",
    "spankbang.com", "xnxx.com", "youporn.com", "redtube.com",
)

_FORMAT = (
    "best[protocol^=http][height<=?720][vcodec!=?none][acodec!=?none]"
    "/best[height<=?720][vcodec!=?none][acodec!=?none]"
    "/best[vcodec!=?none][acodec!=?none]"
)
_RESOLVE_TIMEOUT = 30.0
_UPSTREAM_TIMEOUT = 20
_CHUNK_SIZE = 256 * 1024
_MAX_STREAMS = 50
_PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
_URI_ATTR = re.compile(r'URI="([^"]*)"')


@dataclass
class Stream:
    id: str
    page_url: str
    media_url: str
    headers: dict[str, str]
    is_hls: bool
    expires_at: float
    segments: list[str] = field(default_factory=list)


_streams: dict[str, Stream] = {}


def is_supported_page(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and any(host == site or host.endswith("." + site) for site in VIDEO_SITES)


async def _resolve(page_url: str) -> dict:
    ytdlp = get_ytdlp_path()
    if ytdlp is None:
        raise ValueError("yt-dlp binary not found. Please reinstall the bridge.")

    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    proc = await asyncio.create_subprocess_exec(
        ytdlp,
        "--dump-json",
        "--no-playlist",
        *_impersonate_args(),
        "-f", _FORMAT,
        page_url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_RESOLVE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise ValueError("Timed out resolving the video (30s)")

    if proc.returncode != 0:
        raise ValueError(_yt_dlp_error(stderr.decode("utf-8", errors="replace"), "yt-dlp returned an error"))

    try:
        return json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Failed to parse yt-dlp output: {e}")


def _expires_at(media_url):
    try:
        return float(parse_qs(urlparse(media_url).query)["expire"][0]) - 60
    except (KeyError, ValueError):
        return time.time() + 3600 - 60


async def refresh_stream(stream: Stream) -> Stream:
    info = await _resolve(stream.page_url)
    media_url = info.get("url")
    if not media_url:
        raise ValueError("No playable format found")
    stream.media_url = media_url
    stream.headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
    stream.is_hls = "m3u8" in (info.get("protocol") or "")
    stream.expires_at = _expires_at(media_url)
    logger.info("Resolved stream %s (hls=%s)", stream.id, stream.is_hls)
    logger.debug("Stream %s media URL: %s", stream.id, media_url)
    return stream


async def open_stream(page_url: str) -> Stream:
    if not is_supported_page(page_url):
        raise ValueError("UNSUPPORTED_SITE")
    stream = next((s for s in _streams.values() if s.page_url == page_url), None)
    if stream is None:
        stream = Stream(secrets.token_urlsafe(12), page_url, "", {}, False, 0.0)
        await refresh_stream(stream)
        _streams[stream.id] = stream
        while len(_streams) > _MAX_STREAMS:
            del _streams[next(iter(_streams))]
    elif time.time() >= stream.expires_at:
        await refresh_stream(stream)
    return stream


def get_stream(stream_id: str) -> Stream | None:
    return _streams.get(stream_id)


def rewrite_playlist(text: str, base_url: str, stream: Stream, local_prefix: str) -> str:
    known = {url: i for i, url in enumerate(stream.segments)}

    def local(uri):
        url = urljoin(base_url, uri.strip())
        if url not in known:
            known[url] = len(stream.segments)
            stream.segments.append(url)
        return f"{local_prefix}/{known[url]}"

    lines = []
    for line in text.splitlines():
        if line.startswith("#"):
            line = _URI_ATTR.sub(lambda m: f'URI="{local(m.group(1))}"', line)
        elif line.strip():
            line = local(line)
        lines.append(line)
    return "\n".join(lines) + "\n"


def _urlopen(url, headers, range_header):
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("Upstream URL is not http")
    request_headers = dict(headers)
    if range_header:
        request_headers["Range"] = range_header
    return urllib.request.urlopen(urllib.request.Request(url, headers=request_headers), timeout=_UPSTREAM_TIMEOUT)


async def _open_upstream(stream, url_of, range_header):
    try:
        return await asyncio.to_thread(_urlopen, url_of(), stream.headers, range_header)
    except HTTPError as e:
        e.close()
        if e.code not in (403, 410):
            raise
    await refresh_stream(stream)
    return await asyncio.to_thread(_urlopen, url_of(), stream.headers, range_header)


def _read_text(upstream):
    with upstream:
        return upstream.read().decode("utf-8-sig", errors="replace")


def _chunks(upstream):
    with upstream:
        while chunk := upstream.read(_CHUNK_SIZE):
            yield chunk


def _is_playlist(upstream):
    content_type = (upstream.headers.get("Content-Type") or "").lower()
    return "mpegurl" in content_type or urlparse(upstream.url).path.endswith(".m3u8")


async def _relay(stream, url_of, range_header, playlist):
    try:
        upstream = await _open_upstream(stream, url_of, None if playlist else range_header)
        if playlist or _is_playlist(upstream):
            text = await asyncio.to_thread(_read_text, upstream)
            body = rewrite_playlist(text, upstream.url, stream, f"{STREAM_PATH_PREFIX}{stream.id}")
            return Response(body, media_type=_PLAYLIST_TYPE, headers={"Cache-Control": "no-cache"})
    except (OSError, ValueError, http.client.HTTPException) as e:
        logger.warning("Stream %s upstream failed: %s %s", stream.id, type(e).__name__, getattr(e, "code", ""))
        return Response(status_code=502)

    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    for name in ("Content-Range", "Content-Length", "Content-Type"):
        value = upstream.headers.get(name)
        if value:
            headers[name] = value
    return StreamingResponse(_chunks(upstream), status_code=upstream.status, headers=headers)


async def relay(stream: Stream, range_header: str | None) -> Response:
    return await _relay(stream, lambda: stream.media_url, range_header, stream.is_hls)


async def relay_segment(stream: Stream, index: int, range_header: str | None) -> Response:
    if not 0 <= index < len(stream.segments):
        return Response(status_code=404)
    return await _relay(stream, lambda: stream.segments[index], range_header, False)
