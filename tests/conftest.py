import asyncio

import pytest
from fastapi.testclient import TestClient

from bridge import grants, server, settings, streaming


@pytest.fixture(autouse=True)
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings, "get_settings_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def fresh_grants(monkeypatch):
    monkeypatch.setattr(grants, "_readable", set())
    monkeypatch.setattr(grants, "_writable", set())


@pytest.fixture(autouse=True)
def fresh_streams(monkeypatch):
    monkeypatch.setattr(streaming, "_streams", {})
    monkeypatch.setattr(streaming, "_pending", {})
    monkeypatch.setattr(streaming, "_resolve_slots", asyncio.Semaphore(streaming._MAX_RESOLVES))


@pytest.fixture
def client():
    return TestClient(server.app, base_url="http://127.0.0.1:9876")
