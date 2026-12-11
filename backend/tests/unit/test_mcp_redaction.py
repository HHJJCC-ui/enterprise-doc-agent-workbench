"""敏感输入脱敏：FastAPI 422 不回显 env/token 等值。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.main import app
from app.mcp.config_store import MCP_SERVERS_FILE_ENV

FAKE_SECRET = "fake-inline-token-DO-NOT-ECHO"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(MCP_SERVERS_FILE_ENV, str(tmp_path / "mcp.json"))
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()


async def _post(payload: dict):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/v1/mcp/servers", json=payload)
        return response.status_code, response.json() if response.content else None


def test_422_does_not_echo_inline_env_secret():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=7, username="admin", is_admin=True, is_active=True)
    code, body = asyncio.run(_post({
        "name": "with-env",
        "transport": "stdio",
        "command": "python",
        "args": [],
        "env": {"GITHUB_TOKEN": FAKE_SECRET},
    }))
    assert code == 422
    dumped = str(body)
    assert FAKE_SECRET not in dumped
    assert "env" in dumped
