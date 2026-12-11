"""MCP ConfigStore 状态分类、损坏 fail-closed、锁超时与 API 映射。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.main import app
from app.mcp import registry as registry_module
from app.mcp.config_store import (
    ConfigFileState,
    ConfigLockTimeoutError,
    ConfigStateError,
    ConfigStoreError,
    McpConfigStore,
)
from app.mcp.registry import ServerLifecycle
from app.mcp.stdio_policy import STDIO_ALLOWLIST_ENV

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"
_USER = SimpleNamespace(id=7, username="admin", is_admin=True, is_active=True)


def _raw(name: str = "alpha") -> dict:
    return {
        "name": name,
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
    }


def _stdio_payload(name: str = "local-fs"):
    return {
        "name": name,
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(FAKE_SERVER), "--mode", "ok"],
        "description": "测试",
        "enabled": True,
    }


@pytest.fixture()
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "mcp_servers.json"
    monkeypatch.setenv("MCP_SERVERS_FILE", str(path))
    monkeypatch.setenv(STDIO_ALLOWLIST_ENV, f'"{sys.executable}" "{FAKE_SERVER}"')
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


def test_missing_file_is_normal_empty(tmp_path):
    store = McpConfigStore(tmp_path / "mcp.json")
    items, errors = store.load_raw()
    assert items == [] and errors == []
    assert store.state() is ConfigFileState.NOT_FOUND
    configs, config_errors = store.load_configs()
    assert configs == [] and config_errors == []


@pytest.mark.parametrize("text,expected", [
    ("", ConfigFileState.VALID_EMPTY),
    ("   \n\t ", ConfigFileState.VALID_EMPTY),
    ("[]", ConfigFileState.CORRUPT_JSON),
    ('{"servers": "not-list"}', ConfigFileState.CORRUPT_JSON),
    ("[", ConfigFileState.CORRUPT_JSON),
    ("{\"servers\":[]}", ConfigFileState.VALID_CONFIG),
])
def test_file_states_are_explicit(tmp_path, text, expected):
    path = tmp_path / "mcp.json"
    path.write_text(text, encoding="utf-8")
    store = McpConfigStore(path)
    assert store.state() is expected
    if expected in {ConfigFileState.VALID_EMPTY, ConfigFileState.VALID_CONFIG}:
        assert store.load_raw_checked() == []
    else:
        with pytest.raises(ConfigStateError) as exc:
            store.load_raw_checked()
        assert exc.value.kind is expected


def test_valid_config_state_and_items(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"version": 1, "servers": [_raw("alpha")]}), encoding="utf-8")
    store = McpConfigStore(path)
    assert store.state() is ConfigFileState.VALID_CONFIG
    assert store.exists("alpha") is True


def test_invalid_utf8_is_fail_closed_and_preserved(tmp_path):
    path = tmp_path / "mcp.json"
    raw = b'{"servers":[{"name":"a\xff"}]}'
    path.write_bytes(raw)
    store = McpConfigStore(path)
    with pytest.raises(ConfigStateError) as exc:
        store.load_raw_checked()
    assert exc.value.kind is ConfigFileState.INVALID_ENCODING
    assert path.read_bytes() == raw


def test_read_error_is_fail_closed(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": []}), encoding="utf-8")
    raw = path.read_bytes()
    store = McpConfigStore(path)

    def fail_read(self, *args, **kwargs):
        raise PermissionError("read blocked")

    monkeypatch.setattr(Path, "read_text", fail_read)
    with pytest.raises(ConfigStateError) as exc:
        store.load_raw_checked()
    assert exc.value.kind is ConfigFileState.READ_ERROR
    assert path.read_bytes() == raw


def test_fsync_failure_cleans_temp_and_preserves_file(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": [_raw("keep")]}), encoding="utf-8")
    before = path.read_bytes()
    store = McpConfigStore(path)

    real_fsync = os.fsync

    def fail_fsync(fd):
        raise OSError("fsync blocked")

    monkeypatch.setattr("app.mcp.config_store.os.fsync", fail_fsync)
    with pytest.raises(ConfigStateError) as exc:
        asyncio.run(store.remove("keep"))
    assert exc.value.kind is ConfigFileState.WRITE_ERROR
    assert path.read_bytes() == before
    assert not list(path.parent.glob("mcp.json.tmp.*"))


def test_lock_timeout_is_not_duplicate_conflict(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    store = McpConfigStore(path)

    def fail_acquire(self):
        raise ConfigLockTimeoutError()

    monkeypatch.setattr("app.mcp.config_store._FileLock.acquire", fail_acquire)
    with pytest.raises(ConfigLockTimeoutError):
        asyncio.run(store.add(_raw("alpha")))
    assert not path.exists()


def test_corrupt_file_apis_are_fail_closed(config_env):
    path = config_env.path
    raw = b"{ this is not json"
    path.write_bytes(raw)

    async def scenario():
        results = []
        results.append(await _request("GET", "/api/v1/mcp/servers"))
        results.append(await _request("GET", "/api/v1/mcp/servers/ghost"))
        results.append(await _request("POST", "/api/v1/mcp/servers", _stdio_payload("new")))
        results.append(await _request("DELETE", "/api/v1/mcp/servers/ghost"))
        results.append(await _request("POST", "/api/v1/mcp/servers/ghost/connect"))
        results.append(await _request("POST", "/api/v1/mcp/servers/ghost/test"))
        results.append(await _request("GET", "/api/v1/mcp/servers/ghost/tools"))
        return results

    results = asyncio.run(scenario())
    assert [code for code, _body in results] == [503] * 7
    assert all("配置文件不可用" in body["detail"] for _code, body in results)
    assert path.read_bytes() == raw


def test_disconnect_does_not_touch_store_and_unknown_is_404(config_env):
    async def scenario():
        return await _request("POST", "/api/v1/mcp/servers/ghost/disconnect")

    code, body = asyncio.run(scenario())
    assert code == 404
    assert config_env.path.exists() is False


def test_create_duplicate_still_409_and_state_errors_are_503(config_env):
    path = config_env.path
    store = McpConfigStore(path)
    asyncio.run(store.add(_raw("alpha")))

    async def scenario():
        return await _request("POST", "/api/v1/mcp/servers", _stdio_payload("alpha"))

    code, body = asyncio.run(scenario())
    assert code == 409
    assert "已存在" in body["detail"]

    def fail_acquire(self):
        raise ConfigLockTimeoutError("等待配置文件锁被测试拦截")

    # 下一个创建请求是锁问题，不是名称冲突
    from app.mcp.config_store import _FileLock
    import app.mcp.config_store as config_store_module
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(_FileLock, "acquire", fail_acquire)
        code, body = asyncio.run(_request("POST", "/api/v1/mcp/servers", _stdio_payload("beta")))
    finally:
        monkeypatch.undo()
    assert code == 503
    assert "锁" in body["detail"]


def test_delete_lock_timeout_rolls_back_registry(config_env):
    path = config_env.path
    reg = config_env.registry

    async def setup():
        code, _ = await _request("POST", "/api/v1/mcp/servers", _stdio_payload("local-fs"))
        assert code == 201

    asyncio.run(setup())
    assert reg.lifecycle("local-fs") is ServerLifecycle.DISCONNECTED
    before = path.read_bytes()

    def fail_acquire(self):
        raise ConfigLockTimeoutError("等待配置文件锁被测试拦截")

    from app.mcp.config_store import _FileLock
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(_FileLock, "acquire", fail_acquire)
        code, body = asyncio.run(_request("DELETE", "/api/v1/mcp/servers/local-fs"))
    finally:
        monkeypatch.undo()

    assert code == 503
    assert "锁" in body["detail"]
    assert reg.config("local-fs") is not None
    assert reg.lifecycle("local-fs") is ServerLifecycle.DISCONNECTED
    assert path.read_bytes() == before


def test_corrupt_file_is_not_overwritten_by_create_or_delete(config_env):
    path = config_env.path
    raw = b"{ definitely corrupt"
    path.write_bytes(raw)

    async def scenario():
        await _request("POST", "/api/v1/mcp/servers", _stdio_payload("new"))
        await _request("DELETE", "/api/v1/mcp/servers/new")

    asyncio.run(scenario())
    assert path.read_bytes() == raw
