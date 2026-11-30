import asyncio

import pytest

from bridge import server, ws_handlers

WS_URL = "ws://127.0.0.1:9876/ws/tracking"
COMMAND = "generate_motion_script"


@pytest.fixture
def stub_tracker(monkeypatch):
    async def initialize():
        return {"success": True}

    monkeypatch.setattr(server.tracker, "initialize", initialize)


@pytest.fixture
def fake_generator(monkeypatch):
    calls = []

    async def fake(video_path, time_range=None, invert=False):
        calls.append((video_path, time_range, invert))
        yield {"type": "progress", "percent": 50, "stage": "tracking"}
        yield {"type": "result", "success": True, "actions": [{"at": 0, "pos": 0}], "stats": {}}

    monkeypatch.setattr(ws_handlers, "generate_motion_script_with_progress", fake)
    return calls


def test_progress_and_result_reach_client(client, stub_tracker, fake_generator, monkeypatch):
    monkeypatch.setattr(ws_handlers, "_is_allowed_path", lambda path: True)
    with client.websocket_connect(WS_URL) as ws:
        ws.send_json({
            "command": COMMAND,
            "_requestId": 7,
            "videoPath": "/videos/a.mp4",
            "timeRange": {"start": 1000, "end": 5000},
            "invert": 1,
        })
        progress = ws.receive_json()
        result = ws.receive_json()

    assert progress == {"type": "progress", "percent": 50, "stage": "tracking", "command": COMMAND, "_requestId": 7}
    assert result["type"] == "result"
    assert result["success"] is True
    assert result["actions"] == [{"at": 0, "pos": 0}]
    assert result["command"] == COMMAND
    assert result["_requestId"] == 7
    assert fake_generator == [("/videos/a.mp4", {"start": 1000, "end": 5000}, True)]


def test_disallowed_path_is_denied(client, stub_tracker, fake_generator, monkeypatch):
    monkeypatch.setattr(ws_handlers, "_is_allowed_path", lambda path: False)
    with client.websocket_connect(WS_URL) as ws:
        ws.send_json({"command": COMMAND, "_requestId": 2, "videoPath": "/etc/passwd"})
        resp = ws.receive_json()

    assert resp == {"type": "result", "command": COMMAND, "success": False, "error": "Access denied", "_requestId": 2}
    assert fake_generator == []


def test_cancel_stops_the_running_job(client, stub_tracker, monkeypatch):
    monkeypatch.setattr(ws_handlers, "_is_allowed_path", lambda path: True)
    seen = []

    async def hanging(video_path, time_range=None, invert=False):
        try:
            yield {"type": "progress", "percent": 1, "stage": "reading motion"}
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise

    monkeypatch.setattr(ws_handlers, "generate_motion_script_with_progress", hanging)
    with client.websocket_connect(WS_URL) as ws:
        ws.send_json({"command": COMMAND, "_requestId": 1, "videoPath": "/videos/a.mp4"})
        ws.receive_json()
        ws.send_json({"command": "cancel_motion_script", "_requestId": 3})
        resp = ws.receive_json()

    assert resp == {"success": True, "command": "cancel_motion_script", "_requestId": 3}
    assert seen == ["cancelled"]


def test_capabilities_include_motion_script(client):
    assert "motion_script" in client.get("/capabilities").json()["capabilities"]
