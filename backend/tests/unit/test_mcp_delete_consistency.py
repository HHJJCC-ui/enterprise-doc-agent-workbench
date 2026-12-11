"""MCP 删除一致性：持久化失败不丢内存配置，持久化成功后重启不恢复。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.main import app
from app.mcp import registry as registry_module
from app.mcp.bootstrap import register_mcp_servers
from app.mcp.client import McpClientState
from app.mcp.config_store import ConfigStoreError, McpConfigStore
from app.mcp.registry import ServerLifecycle
from app.mcp.stdio_policy import STDIO_ALLOWLIST_ENV

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"
_USER = SimpleNamespace(id=7, username="admin", is_admin=True, is_active=True)


class FakeClient:
    def __init__(self, config, policy=None):
        self.config = config
        self.policy = policy
        self.state = McpClientState.READY
        self._in_flight = 0
        self._closing = False
        self.close_calls = 0
        self.close_error: Exception | None = None

    @property
    def in_flight(self):
        return self._in_flight

    async def begin_close(self) -> bool:
        if self._closing or self.state is not McpClientState.READY or self._in_flight:
            return False
        self._closing = True
        return True

    async def cancel_close(self) -> None:
        if self._closing and self._in_flight == 0:
            self._closing = False

    async def close(self) -> bool:
        self.close_calls += 1
        if self.close_error is not None:
            self.state = McpClientState.CLOSE_FAILED
            raise self.close_error
        self.state = McpClientState.CLOSED
        self._closing = False
        return True


@pytest.fixture()
def admin_env(tmp_path, monkeypatch):
    path = tmp_path / "mcp_servers.json"
    monkeypatch.setenv("MCP_SERVERS_FILE", str(path))
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV, f'"{sys.executable}" "{FAKE_SERVER}"'
    )
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    reg = registry_module.McpRegistry()
    monkeypatch.setattr(registry_module, "registry", reg)
    app.dependency_overrides[get_current_user] = lambda: _USER
    try:
        yield SimpleNamespace(path=path, registry=reg)
    finally:
        app.dependency_overrides.clear()


async def _request(method: str, path: str, body: dict | None = None):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, path, json=body)
        return response.status_code, (response.json() if response.content else None)


def _payload(name: str = "local-fs"):
    return {
        "name": name,
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(FAKE_SERVER), "--mode", "ok"],
        "description": "测试",
        "enabled": True,
    }


def _run(scenario):
    return asyncio.run(scenario())


def test_persistence_failure_keeps_registry_and_file(admin_env, monkeypatch):
    path, reg = admin_env.path, admin_env.registry

    async def scenario():
        code, _ = await _request("POST", "/api/v1/mcp/servers", _payload())
        assert code == 201
        items, _ = McpConfigStore(path).load_raw()
        assert [item["name"] for item in items] == ["local-fs"]

        def fail_write(self, items):
            raise ConfigStoreError("写入被测试拦截")

        monkeypatch.setattr(McpConfigStore, "_write", fail_write)
        code, body = await _request("DELETE", "/api/v1/mcp/servers/local-fs")
        return code, body

    code, body = _run(scenario)
    assert code == 500
    assert "写入" in body["detail"]
    assert reg.config("local-fs") is not None
    assert reg.lifecycle("local-fs") is ServerLifecycle.DISCONNECTED
    items, _ = McpConfigStore(path).load_raw()
    assert [item["name"] for item in items] == ["local-fs"]


def test_successful_delete_never_restores_after_restart(admin_env):
    path, reg = admin_env.path, admin_env.registry

    async def scenario():
        code, _ = await _request("POST", "/api/v1/mcp/servers", _payload())
        assert code == 201
        code, _ = await _request("DELETE", "/api/v1/mcp/servers/local-fs")
        assert code == 204
        return code

    _run(scenario)
    assert reg.config("local-fs") is None
    items, _ = McpConfigStore(path).load_raw()
    assert items == []

    fresh = registry_module.McpRegistry()
    register_mcp_servers(fresh)
    assert "local-fs" not in fresh.names()


def test_close_failure_after_persisted_delete_is_reported(admin_env):
    path, reg = admin_env.path, admin_env.registry

    async def scenario():
        code, _ = await _request("POST", "/api/v1/mcp/servers", _payload())
        assert code == 201
        config = reg.config("local-fs")
        assert config is not None
        client = FakeClient(config)
        client.close_error = RuntimeError("close boom")
        reg._clients["local-fs"] = client
        reg._states["local-fs"] = ServerLifecycle.READY

        code, body = await _request("DELETE", "/api/v1/mcp/servers/local-fs")
        return code, body, client

    code, body, client = _run(scenario)
    assert code == 500
    assert "清理失败" in body["detail"]
    assert reg.config("local-fs") is None
    assert reg.cleanup_failed("local-fs")
    assert client.state is McpClientState.CLOSE_FAILED
    items, _ = McpConfigStore(path).load_raw()
    assert items == []


def test_atomic_replace_failure_keeps_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "mcp_servers.json"
    store = McpConfigStore(path)
    asyncio.run(store.add({
        "name": "keep",
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
    }))
    before = path.read_text(encoding="utf-8")

    real_replace = __import__("os").replace

    def fail_replace(src, dst):
        raise OSError("replace blocked")

    monkeypatch.setattr("app.mcp.config_store.os.replace", fail_replace)
    with pytest.raises(ConfigStoreError):
        asyncio.run(store.remove("keep"))
    assert path.read_text(encoding="utf-8") == before


def test_env_server_is_not_removed_by_file_delete(admin_env, monkeypatch):
    reg = admin_env.registry
    reg.register(McpServerConfig(
        name="env-only",
        transport=McpTransportType.HTTP,
        url="https://mcp.example.com/mcp",
    ), source="env")

    async def scenario():
        return await _request("DELETE", "/api/v1/mcp/servers/env-only")

    code, body = _run(scenario)
    assert code == 403
    assert "MCP_SERVERS_JSON" in body["detail"]
    assert reg.config("env-only") is not None
