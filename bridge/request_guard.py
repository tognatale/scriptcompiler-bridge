import logging
import re

from starlette.responses import JSONResponse
from starlette.websockets import WebSocketClose

from .config import CORS_ALLOW_ORIGIN_REGEX, FUNSCRIPTED_ORIGIN_REGEX
from .streaming import STREAM_PATH_PREFIX, STREAM_START_PATH

logger = logging.getLogger(__name__)

_ORIGIN_RE = re.compile(CORS_ALLOW_ORIGIN_REGEX)
_STREAM_ONLY_RE = re.compile(FUNSCRIPTED_ORIGIN_REGEX)
_STREAM_ONLY_PATHS = ("/health", "/capabilities")
_PNA_REQUEST = "access-control-request-private-network"
_ANY_HOST = {"0.0.0.0", "::"}
_allowed_hosts = {"127.0.0.1", "localhost"}


def allow_bind_host(host):
    _allowed_hosts.add(host.strip().lower())


def is_allowed_origin(origin):
    return _ORIGIN_RE.fullmatch(origin) is not None


def is_stream_only_origin(origin):
    return _STREAM_ONLY_RE.fullmatch(origin) is not None


def _is_stream_route(scope):
    path = scope["path"]
    return scope["type"] == "http" and (
        path in _STREAM_ONLY_PATHS or path.startswith((STREAM_START_PATH, STREAM_PATH_PREFIX))
    )


def _allow_private_network(send):
    async def wrapped(message):
        if message["type"] == "http.response.start":
            headers = [*message.get("headers", []), (b"access-control-allow-private-network", b"true")]
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


def _host_name(host_header):
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.split(":", 1)[0]


def is_allowed_host(host_header):
    if _allowed_hosts & _ANY_HOST:
        return True
    return _host_name(host_header) in _allowed_hosts


class RequestGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host", "")
        origin = headers.get("origin")

        origin_ok = (
            origin is None
            or is_allowed_origin(origin)
            or (is_stream_only_origin(origin) and _is_stream_route(scope))
        )
        if is_allowed_host(host) and origin_ok:
            if origin is not None and _PNA_REQUEST in headers:
                scope = {**scope, "headers": [(k, v) for k, v in scope["headers"] if k.lower() != _PNA_REQUEST.encode()]}
                send = _allow_private_network(send)
            await self.app(scope, receive, send)
            return

        logger.warning("Blocked %s %s (host=%r, origin=%r)", scope["type"], scope["path"], host, origin)
        if scope["type"] == "websocket":
            await WebSocketClose(code=1008)(scope, receive, send)
        else:
            await JSONResponse({"error": "Forbidden"}, status_code=403)(scope, receive, send)
