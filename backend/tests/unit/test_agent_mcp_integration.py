"""阶段五：MCP 工具接入 Agent 的集成测试。

🔴 用真实子进程（tests/support/fake_mcp_server.py），不 mock MCP 协议。
覆盖：工具包装、安全策略三态、默认拒绝、执行失败、连接复用、并发、资源释放。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

from app.agent.mcp_tools import (
    MAX_TOOL_NAME_LENGTH,
    build_mcp_tools,
    build_mcp_tools_from_registry,
    langchain_tool_name,
)
from app.agent.turn_context import prepare_turn
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.client import McpClient
from app.mcp.registry import McpRegistry

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


def _config(mode: str = "ok", name: str = "fs") -> McpServerConfig:
    return McpServerConfig(
        name=name,
        transport=McpTransportType.STDIO,
        command=sys.executable,
        args=(str(FAKE_SERVER), "--mode", mode),
    )


def _trusted(tool: str = "read_file") -> McpTrustPolicy:
    return McpTrustPolicy(
        trusted=True,
        allowed_tools=(tool,),
        locally_verified_readonly_tools=(tool,),
    )


async def _client_with_tools(policy=None, mode="ok"):
    client = McpClient(_config(mode), policy=policy)
    await client.start()
    discovery = await client.list_tools()
    return client, discovery


# --------------------------------------------------------------------------
# 工具名：必须合法、唯一
# --------------------------------------------------------------------------

def test_tool_name_is_openai_compatible():
    name = langchain_tool_name("fs", "read_file")
    assert name == "mcp__fs__read_file"
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)


def test_tool_name_sanitizes_illegal_chars():
    name = langchain_tool_name("服务.甲", "读取:文件")
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert name.startswith("mcp__")


def test_tool_name_truncates_with_hash():
    name = langchain_tool_name("s" * 40, "t" * 60)
    assert len(name) <= MAX_TOOL_NAME_LENGTH
    # 两个不同的超长名不能截成同一个
    other = langchain_tool_name("s" * 40, "t" * 61)
    assert name != other


def test_same_tool_name_across_servers_stays_distinct():
    assert langchain_tool_name("a", "search") != langchain_tool_name("b", "search")


# --------------------------------------------------------------------------
# 包装成 LangChain 工具
# --------------------------------------------------------------------------

def test_build_tools_from_real_server():
    async def scenario():
        client, discovery = await _client_with_tools()
        try:
            tools = build_mcp_tools([(client, discovery)])
            names = sorted(t.name for t in tools)
            assert names == ["mcp__fs__read_file", "mcp__fs__write_file"]
            # 参数 schema 直接沿用 MCP 的 JSON Schema
            schema = tools[0].args_schema
            assert schema["type"] == "object"
            assert "path" in schema["properties"]
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 三种安全状态
# --------------------------------------------------------------------------

def test_default_policy_requires_confirmation_and_does_not_execute():
    """没有策略 = 默认全拒绝 = 只返回待确认，**不发 tools/call**。"""
    async def scenario():
        client, discovery = await _client_with_tools()   # 不传 policy
        try:
            tools = build_mcp_tools([(client, discovery)])
            payload = json.loads(await tools[0].ainvoke({"path": "/tmp/a"}))
            assert payload["ok"] is False
            assert payload["status"] == "confirmation_required"
            assert payload["error_kind"] == "confirmation_required"
            # 关键：没有 content 字段说明根本没执行
            assert "content" not in payload
        finally:
            await client.close()

    asyncio.run(scenario())


def test_allowed_policy_executes():
    async def scenario():
        client, discovery = await _client_with_tools(policy=_trusted())
        try:
            tools = build_mcp_tools([(client, discovery)])
            payload = json.loads(await tools[0].ainvoke({"path": "/tmp/a"}))
            assert payload["ok"] is True
            assert payload["status"] == "success"
            assert "called read_file" in payload["content"]
            # 🔴 MCP 结果不能进知识库引用
            assert payload["results"] == []
            assert payload["count"] == 1
        finally:
            await client.close()

    asyncio.run(scenario())


def test_blocked_policy_denies():
    async def scenario():
        policy = McpTrustPolicy(
            trusted=True,
            allowed_tools=("read_file",),
            locally_verified_readonly_tools=("read_file",),
            blocked_tools=("read_file",),
        )
        client, discovery = await _client_with_tools(policy=policy)
        try:
            tools = build_mcp_tools([(client, discovery)])
            payload = json.loads(await tools[0].ainvoke({"path": "/tmp/a"}))
            assert payload["ok"] is False
            assert payload["error_kind"] == "tool_denied"
            assert "content" not in payload
        finally:
            await client.close()

    asyncio.run(scenario())


def test_tool_execution_failure_is_business_result():
    """工具自己报错时，返回 tool_error，而不是 system_error（否则整轮会被终止）。"""
    async def scenario():
        client, discovery = await _client_with_tools(policy=_trusted(), mode="tool-error")
        try:
            tools = build_mcp_tools([(client, discovery)])
            payload = json.loads(await tools[0].ainvoke({"path": "/tmp/a"}))
            assert payload["ok"] is False
            assert payload["error_kind"] == "tool_error"
            assert "磁盘只读" in payload["error"]
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 注册表：复用、并发、降级、释放
# --------------------------------------------------------------------------

def test_registry_reuses_single_client():
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), _trusted())
        try:
            first = await reg.get("fs")
            second = await reg.get("fs")
            assert first is not None
            assert first is second
        finally:
            await reg.close_all()

    asyncio.run(scenario())


def test_registry_concurrent_get_returns_same_client():
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), _trusted())
        try:
            clients = await asyncio.gather(*(reg.get("fs") for _ in range(4)))
            assert all(c is not None for c in clients)
            assert len({id(c) for c in clients}) == 1
        finally:
            await reg.close_all()

    asyncio.run(scenario())


def test_registry_degrades_when_server_fails():
    """连不上返回 None，不抛异常 —— MCP 挂了不能让问答 500。"""
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(mode="crash"))
        try:
            assert await reg.get("fs") is None
            assert await reg.discover_all() == []
        finally:
            await reg.close_all()

    asyncio.run(scenario())


def test_registry_unknown_server_returns_none():
    async def scenario():
        reg = McpRegistry()
        assert await reg.get("ghost") is None
        await reg.close_all()

    asyncio.run(scenario())


def test_registry_close_all_releases_subprocess():
    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), _trusted())
        client = await reg.get("fs")
        assert client is not None
        transport = client._transport           # 仅用于断言资源已释放
        await reg.close_all()
        assert reg.closed is True
        assert transport is not None and transport.returncode is not None

    asyncio.run(scenario())


def test_build_tools_from_empty_registry():
    async def scenario():
        reg = McpRegistry()
        try:
            assert await build_mcp_tools_from_registry(reg) == []
        finally:
            await reg.close_all()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# prepare_turn：失败降级
# --------------------------------------------------------------------------

def test_prepare_turn_survives_broken_server(monkeypatch):
    """Server 连不上时 prepare_turn 仍返回 (block, [])，不抛。"""
    from app.mcp import registry as registry_module

    async def scenario():
        reg = McpRegistry()
        reg.register(_config(mode="crash"))
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            block, tools = await prepare_turn(None)
            assert block == ""
            assert tools == []
        finally:
            await reg.close_all()

    asyncio.run(scenario())


def test_prepare_turn_returns_tools_when_server_works(monkeypatch):
    from app.mcp import registry as registry_module

    async def scenario():
        reg = McpRegistry()
        reg.register(_config(), _trusted())
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            block, tools = await prepare_turn(None)
            assert block == ""
            assert [t.name for t in tools] == ["mcp__fs__read_file", "mcp__fs__write_file"]
        finally:
            await reg.close_all()

    asyncio.run(scenario())
