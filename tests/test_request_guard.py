import pytest
from starlette.websockets import WebSocketDisconnect

from bridge import request_guard, server
from bridge.streaming import STREAM_START_PATH

EDITOR_ORIGIN = "https://scriptcompiler.com"
FUNSCRIPTED_ORIGINS = ["https://funscripted.com", "https://www.funscripted.com"]
OTHER_ORIGIN = "https://evil.example.com"
WS_URL = "ws://127.0.0.1:9876/ws/tracking"


@pytest.fixture
def stub_tracker(monkeypatch):
    async def initialize():
        return {"success": True}

    monkeypatch.setattr(server.tracker, "initialize", initialize)


@pytest.fixture
def default_hosts(monkeypatch):
    monkeypatch.setattr(request_guard, "_allowed_hosts", {"127.0.0.1", "localhost"})


def test_request_without_origin_passes(client):
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("origin", [
    EDITOR_ORIGIN,
    "https://app.scriptcompiler.com",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
])
def test_editor_origins_pass(client, origin):
    assert client.get("/health", headers={"Origin": origin}).status_code == 200


@pytest.mark.parametrize("origin", [
    OTHER_ORIGIN,
    "https://scriptcompiler.com.evil.example.com",
    "https://evilscriptcompiler.com",
    "http://scriptcompiler.com",
    "null",
])
def test_other_origins_are_blocked(client, origin):
    assert client.get("/health", headers={"Origin": origin}).status_code == 403


def test_blocked_origin_cannot_trigger_actions(client, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "scan_and_cache", lambda: calls.append(True) or [])
    response = client.post(
        "/videos/refresh",
        headers={"Origin": OTHER_ORIGIN, "Content-Type": "text/plain"},
    )
    assert response.status_code == 403
    assert calls == []


@pytest.mark.parametrize("host", ["127.0.0.1:9876", "localhost:9876", "LOCALHOST", "127.0.0.1"])
def test_loopback_hosts_pass(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example.com:9876", "evil.example.com", "192.168.1.20:9876"])
def test_other_hosts_are_blocked(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 403


def test_bind_host_is_allowed(client, default_hosts):
    request_guard.allow_bind_host("192.168.1.20")
    assert client.get("/health", headers={"Host": "192.168.1.20:9876"}).status_code == 200
    assert client.get("/health", headers={"Host": "evil.example.com"}).status_code == 403


def test_wildcard_bind_allows_any_host(client, default_hosts):
    request_guard.allow_bind_host("0.0.0.0")
    assert client.get("/health", headers={"Host": "192.168.1.20:9876"}).status_code == 200


def test_websocket_from_other_origin_is_rejected(client, stub_tracker):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(WS_URL, headers={"Origin": OTHER_ORIGIN}):
            pass


def test_websocket_from_editor_works(client, stub_tracker):
    with client.websocket_connect(WS_URL, headers={"Origin": EDITOR_ORIGIN}) as ws:
        ws.send_json({"command": "ping", "_requestId": 1})
        assert ws.receive_json() == {"success": True, "pong": True, "command": "ping", "_requestId": 1}


@pytest.mark.parametrize("origin", FUNSCRIPTED_ORIGINS)
@pytest.mark.parametrize("path", ["/health", "/capabilities"])
def test_funscripted_origins_reach_health_and_capabilities(client, origin, path):
    assert client.get(path, headers={"Origin": origin}).status_code == 200


@pytest.mark.parametrize("origin", FUNSCRIPTED_ORIGINS)
def test_funscripted_origins_reach_stream_start(client, origin):
    response = client.post(STREAM_START_PATH, json={"url": "https://evil.example/x"}, headers={"Origin": origin})
    assert response.status_code == 400
    assert response.json()["code"] == "UNSUPPORTED_SITE"


@pytest.mark.parametrize("origin", FUNSCRIPTED_ORIGINS)
@pytest.mark.parametrize("method,path", [
    ("GET", "/settings"),
    ("GET", "/files/read?path=x"),
    ("POST", "/shutdown"),
    ("GET", "/videos/list"),
])
def test_funscripted_origins_blocked_elsewhere(client, origin, method, path):
    assert client.request(method, path, headers={"Origin": origin}).status_code == 403


@pytest.mark.parametrize("origin", FUNSCRIPTED_ORIGINS)
def test_websocket_from_funscripted_is_rejected(client, stub_tracker, origin):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(WS_URL, headers={"Origin": origin}):
            pass
    assert closed.value.code == 1008


@pytest.mark.parametrize("method,path", [
    ("GET", "/health"),
    ("GET", "/capabilities"),
    ("POST", STREAM_START_PATH),
    ("GET", "/settings"),
])
def test_funscripted_lookalike_is_blocked(client, method, path):
    response = client.request(method, path, headers={"Origin": "https://funscripted.com.evil.example"})
    assert response.status_code == 403


def test_editor_origin_still_reaches_settings(client):
    assert client.get("/settings", headers={"Origin": EDITOR_ORIGIN}).status_code == 200


def test_private_network_preflight(client):
    response = client.options(STREAM_START_PATH, headers={
        "Origin": "https://funscripted.com",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Private-Network": "true",
    })
    assert response.status_code == 200
    assert response.headers["access-control-allow-private-network"] == "true"
    assert response.headers["access-control-allow-origin"] == "https://funscripted.com"
