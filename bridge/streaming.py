import asyncio
import http.client
import ipaddress
import json
import logging
import re
import secrets
import socket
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
    "best[protocol^=http][protocol!*=dash][height<=?720][vcodec!=?none][acodec!=?none]"
    "/best[height<=?720][vcodec!=?none][acodec!=?none]"
    "/best[vcodec!=?none][acodec!=?none]"
)
_RESOLVE_TIMEOUT = 30.0
_UPSTREAM_TIMEOUT = 20
_CHUNK_SIZE = 256 * 1024
_MAX_STREAMS = 50
_MAX_SEGMENTS = 20000
_MAX_PLAYLIST_BYTES = 8 * 1024 * 1024
_MAX_RESOLVES = 2
_PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
_SAFE_TYPES = ("application/vnd.apple.mpegurl", "application/x-mpegurl", "video/mp2t", "application/octet-stream")
_SAFE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
}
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
_pending: dict[str, asyncio.Task] = {}
_resolve_slots = asyncio.Semaphore(_MAX_RESOLVES)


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
        "--ies", "default,-generic",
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
    async with _resolve_slots:
        info = await _resolve(stream.page_url)
    media_url = info.get("url")
    if not media_url:
        raise ValueError("No playable format found")
    stream.media_url = media_url
    stream.headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
    if not any(k.lower() == "referer" for k in stream.headers):
        stream.headers["Referer"] = f"https://{urlparse(stream.page_url).hostname}/"
    stream.is_hls = "m3u8" in (info.get("protocol") or "")
    stream.expires_at = _expires_at(media_url)
    logger.info("Resolved stream %s (hls=%s)", stream.id, stream.is_hls)
    logger.debug("Stream %s media URL: %s", stream.id, media_url)
    return stream


async def _start(page_url, stream):
    if stream is not None:
        return await refresh_stream(stream)
    stream = Stream(secrets.token_urlsafe(12), page_url, "", {}, False, 0.0)
    await refresh_stream(stream)
    _streams[stream.id] = stream
    while len(_streams) > _MAX_STREAMS:
        del _streams[next(iter(_streams))]
    return stream


async def open_stream(page_url: str) -> Stream:
    if not is_supported_page(page_url):
        raise ValueError("UNSUPPORTED_SITE")
    stream = next((s for s in _streams.values() if s.page_url == page_url), None)
    if stream is not None and time.time() < stream.expires_at:
        return stream
    task = _pending.get(page_url)
    if task is None:
        task = asyncio.create_task(_start(page_url, stream))
        _pending[page_url] = task
        task.add_done_callback(lambda _: _pending.pop(page_url, None))
    return await asyncio.shield(task)


def get_stream(stream_id: str) -> Stream | None:
    return _streams.get(stream_id)


def rewrite_playlist(text: str, base_url: str, stream: Stream, local_prefix: str) -> str:
    known = {url: i for i, url in enumerate(stream.segments)}

    def local(uri):
        url = urljoin(base_url, uri.strip())
        if url not in known and len(stream.segments) < _MAX_SEGMENTS:
            known[url] = len(stream.segments)
            stream.segments.append(url)
        return f"{local_prefix}/{known.get(url, _MAX_SEGMENTS)}"

    lines = []
    for line in text.splitlines():
        if line.startswith("#"):
            line = _URI_ATTR.sub(lambda m: f'URI="{local(m.group(1))}"', line)
        elif line.strip():
            line = local(line)
        lines.append(line)
    return "\n".join(lines) + "\n"


def _is_public_address(ip):
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not (
        ip.is_loopback or ip.is_private or ip.is_link_local
        or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    )


def _check_upstream(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Upstream URL is not http")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    for *_, address in socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM):
        if not _is_public_address(ipaddress.ip_address(address[0])):
            raise ValueError("Upstream address not allowed")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_upstream(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _PeerChecked:
    def connect(self):
        super().connect()
        if not _is_public_address(ipaddress.ip_address(self.sock.getpeername()[0])):
            self.sock.close()
            raise ValueError("Upstream address not allowed")


class _CheckedHTTPConnection(_PeerChecked, http.client.HTTPConnection):
    pass


class _CheckedHTTPSConnection(_PeerChecked, http.client.HTTPSConnection):
    pass


class _CheckedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_CheckedHTTPConnection, req)


class _CheckedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_CheckedHTTPSConnection, req, context=self._context)


def _build_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _CheckedRedirects, _CheckedHTTPHandler, _CheckedHTTPSHandler,
    )


_opener = _build_opener()


def _urlopen(url, headers, range_header):
    _check_upstream(url)
    request_headers = dict(headers)
    if range_header:
        request_headers["Range"] = range_header
    return _opener.open(urllib.request.Request(url, headers=request_headers), timeout=_UPSTREAM_TIMEOUT)


async def _open_upstream(stream, url_of, range_header, refresh):
    try:
        return await asyncio.to_thread(_urlopen, url_of(), stream.headers, range_header)
    except HTTPError as e:
        e.close()
        if not refresh or e.code not in (403, 410):
            raise
    await refresh_stream(stream)
    return await asyncio.to_thread(_urlopen, url_of(), stream.headers, range_header)


def _read_text(upstream):
    with upstream:
        data = upstream.read(_MAX_PLAYLIST_BYTES + 1)
    if len(data) > _MAX_PLAYLIST_BYTES:
        raise ValueError("Playlist too large")
    return data.decode("utf-8-sig", errors="replace")


def _chunks(upstream):
    with upstream:
        while chunk := upstream.read(_CHUNK_SIZE):
            yield chunk


def _safe_type(value):
    kind = (value or "").split(";")[0].strip().lower()
    return kind if kind.startswith(("video/", "audio/")) or kind in _SAFE_TYPES else "application/octet-stream"


def _response_headers(upstream_headers, names):
    headers = {**_SAFE_HEADERS, "Accept-Ranges": "bytes", "Content-Type": _safe_type(upstream_headers.get("Content-Type"))}
    headers.update({name: upstream_headers[name] for name in names if upstream_headers.get(name)})
    return headers


def _is_playlist(upstream):
    content_type = (upstream.headers.get("Content-Type") or "").lower()
    return "mpegurl" in content_type or urlparse(upstream.url).path.endswith(".m3u8")


async def _relay(stream, url_of, range_header, playlist, refresh):
    try:
        upstream = await _open_upstream(stream, url_of, None if playlist else range_header, refresh)
        if playlist or _is_playlist(upstream):
            text = await asyncio.to_thread(_read_text, upstream)
            body = rewrite_playlist(text, upstream.url, stream, f"{STREAM_PATH_PREFIX}{stream.id}")
            return Response(body, media_type=_PLAYLIST_TYPE, headers=_SAFE_HEADERS)
    except HTTPError as e:
        e.close()
        logger.warning("Stream %s upstream answered %s", stream.id, e.code)
        if 400 <= e.code < 500 and e.code not in (403, 410):
            return Response(status_code=e.code, headers=_response_headers(e.headers, ("Content-Range",)))
        return Response(status_code=502)
    except (OSError, ValueError, http.client.HTTPException) as e:
        logger.warning("Stream %s upstream failed: %s", stream.id, type(e).__name__)
        return Response(status_code=502)

    headers = _response_headers(upstream.headers, ("Content-Range", "Content-Length"))
    return StreamingResponse(_chunks(upstream), status_code=upstream.status, headers=headers)


async def probe_stream(stream: Stream) -> None:
    try:
        if stream.is_hls:
            upstream = await _open_upstream(stream, lambda: stream.media_url, None, True)
            await asyncio.to_thread(_read_text, upstream)
        else:
            upstream = await _open_upstream(stream, lambda: stream.media_url, "bytes=0-0", True)
            upstream.close()
    except HTTPError as e:
        e.close()
        raise ValueError(f"Upstream answered {e.code}") from e
    except (OSError, http.client.HTTPException) as e:
        raise ValueError(f"Upstream failed: {type(e).__name__}") from e


async def relay(stream: Stream, range_header: str | None) -> Response:
    return await _relay(stream, lambda: stream.media_url, range_header, playlist=stream.is_hls, refresh=True)


async def relay_segment(stream: Stream, index: int, range_header: str | None) -> Response:
    if not 0 <= index < len(stream.segments):
        return Response(status_code=404)
    return await _relay(stream, lambda: stream.segments[index], range_header, playlist=False, refresh=False)
