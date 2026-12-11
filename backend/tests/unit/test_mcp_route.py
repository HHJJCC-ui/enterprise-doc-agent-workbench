"""MCP 管理接口测试。

🔴 用**真实 MCP 子进程**（tests/support/fake_mcp_server.py），
   走真实的 registry.get() → client.start() → tools/list。
   不 mock 协议、不 mock 连接，只把 registry 单例换成测试用的实例。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.main import app
from app.mcp import registry as registry_module
from app.mcp.registry import McpRegistry

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


class _FakeUser:
    id = 7
    username = "admin"
    is_admin = True
    is_active = True


def _config(mode: str = "ok", name: str = "fs") -> McpServerConfig:
    return McpServerConfig(
        name=name,
        transport=McpTransportType.STDIO,
        command=sys.executable,
        args=(str(FAKE_SERVER), "--mode", mode),
        description="测试用 MCP Server",
        env={"SECRET_TOKEN": "ghp_LEAK_ME"},
    )


async def _get(path: str) -> tuple[int, dict]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(path)
        return response.status_code, response.json()


async def _post(path: str) -> tuple[int, dict]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(path)
        return response.status_code, response.json()


def _run(scenario):
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    try:
        return asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------
# 无配置
# --------------------------------------------------------------------------

def test_empty_registry_returns_empty_list(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 200
    assert body["items"] == []
    assert body["summary"] == {"total": 0, "connected": 0, "tool_count": 0}


# --------------------------------------------------------------------------
# 已配置未连接
# --------------------------------------------------------------------------

def test_configured_but_not_connected(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            code, body = await _get("/api/v1/mcp/servers")
            # 🔴 列表接口不能顺手连接：连了就等于"打开页面就起子进程"
            connected_behind_the_scenes = reg.client("fs") is not None
            return code, body, connected_behind_the_scenes
        finally:
            await reg.close_all()

    code, body, connected = _run(scenario)
    assert code == 200
    assert connected is False
    item = body["items"][0]
    assert item["status"] == "disconnected"      # 已配置 ≠ 已连接
    assert item["tool_count"] is None
    assert item["name"] == "fs"


# --------------------------------------------------------------------------
# 连接成功
# --------------------------------------------------------------------------

def test_test_endpoint_connects_and_lists(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            test_code, test_body = await _post("/api/v1/mcp/servers/fs/test")
            list_code, list_body = await _get("/api/v1/mcp/servers")
            return test_code, test_body, list_code, list_body
        finally:
            await reg.close_all()

    test_code, test_body, list_code, list_body = _run(scenario)
    assert test_code == 200
    assert test_body["status"] == "connected"
    assert test_body["latency_ms"] is not None
    assert test_body["message"] == "连接成功"
    assert test_body["checked_at"]

    item = list_body["items"][0]
    assert item["status"] == "connected"
    assert item["tool_count"] == 2          # fake server 提供 2 个工具
    assert list_body["summary"]["connected"] == 1


def test_tools_endpoint_returns_real_tools(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), McpTrustPolicy())   # 默认策略：全部需确认
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers/fs/tools")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 200
    names = [item["name"] for item in body["items"]]
    assert names == ["read_file", "write_file"]
    first = body["items"][0]
    assert first["id"] == "fs::read_file"
    assert first["server_name"] == "fs"
    assert first["input_schema"]["type"] == "object"
    # 默认策略（未信任）→ 必须确认，不能是 allowed
    assert first["permission"] == "confirm"
    assert first["requires_confirmation"] is True


def test_tools_endpoint_404_for_unknown_server(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers/ghost/tools")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 404
    assert "不存在" in body["detail"]


# --------------------------------------------------------------------------
# 连接失败
# --------------------------------------------------------------------------

def test_connect_failure_shows_error_state(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(mode="crash"), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            test_code, test_body = await _post("/api/v1/mcp/servers/fs/test")
            list_code, list_body = await _get("/api/v1/mcp/servers")
            return test_code, test_body, list_code, list_body
        finally:
            await reg.close_all()

    test_code, test_body, _, list_body = _run(scenario)
    assert test_code == 200
    assert test_body["status"] == "error"
    assert test_body["latency_ms"] is None
    assert test_body["message"]

    item = list_body["items"][0]
    assert item["status"] == "error"        # 与"未连接"区分开
    assert item["error"]


def test_tools_endpoint_503_when_connect_fails(monkeypatch):
    """连不上必须是 503，不能返回空列表 —— 否则前端会显示"没有工具"。"""
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(mode="crash"), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers/fs/tools")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 503
    assert body["detail"]


# --------------------------------------------------------------------------
# 安全
# --------------------------------------------------------------------------

def test_response_never_leaks_secrets_or_internal_fields(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 200
    dumped = json.dumps(body, ensure_ascii=False)

    assert "ghp_LEAK_ME" not in dumped        # env 的值
    assert "SECRET_TOKEN" not in dumped       # env 的键
    for key in ("env", "args", "trusted", "allowed_tools",
                "locally_verified_readonly_tools", "blocked_tools", "timeout_seconds"):
        assert key not in body["items"][0]
    # 绝对路径不外泄：command 只留文件名
    assert "ai-project" not in dumped


def test_command_is_reduced_to_basename(monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _get("/api/v1/mcp/servers")
        finally:
            await reg.close_all()

    _, body = _run(scenario)
    command = body["items"][0]["command"]
    assert command and "/" not in command and "\\" not in command


def test_requires_authentication():
    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/v1/mcp/servers")

    response = asyncio.run(scenario())
    assert response.status_code == 401
