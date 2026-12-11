"""MCP Client + STDIO 传输：真实子进程集成测试。

🔴 这不是 Mock：
     `tests/support/fake_mcp_server.py` 是**真的子进程**，真的从 stdin 读、
     真的往 stdout 写、真的会被 kill。客户端面对的管道行为与真实 MCP Server 一致。

覆盖：初始化握手、工具发现（含非法工具拒绝）、安全策略拦截、执行、超时、
      服务端报错、子进程崩溃、资源释放、stderr 排空防死锁。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from app.extensions.enums import McpTransportType, ToolPermission
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.client import McpClient, McpClientState, ToolExecutionStatus
from app.mcp.errors import McpConnectionError, McpRemoteError, McpTimeoutError
from app.mcp.stdio_transport import StdioTransport

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


def _config(mode: str = "ok", **overrides) -> McpServerConfig:
    base = dict(
        name="fake",
        transport=McpTransportType.STDIO,
        command=sys.executable,
        args=(str(FAKE_SERVER), "--mode", mode),
    )
    base.update(overrides)
    return McpServerConfig(**base)


def _trusted_policy(tool: str = "read_file") -> McpTrustPolicy:
    return McpTrustPolicy(
        trusted=True,
        allowed_tools=(tool,),
        locally_verified_readonly_tools=(tool,),
    )


# --------------------------------------------------------------------------
# 初始化
# --------------------------------------------------------------------------

def test_initialize_reaches_ready():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            assert client.state is McpClientState.READY
            assert client.protocol_version == "2024-11-05"
            assert client.server_info["name"] == "fake-mcp-server"
            assert "tools" in client.capabilities
        finally:
            await client.close()

    asyncio.run(scenario())


def test_crash_on_start_raises_connection_error():
    """子进程一启动就退出：必须是连接错误，而不是永远挂住。"""
    async def scenario():
        client = McpClient(_config("crash"))
        with pytest.raises(McpConnectionError):
            await client.start()
        assert client.state is McpClientState.ERROR
        await client.close()

    asyncio.run(scenario())


def test_list_tools_before_start_raises():
    async def scenario():
        client = McpClient(_config())
        with pytest.raises(McpConnectionError):
            await client.list_tools()
        await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 工具发现
# --------------------------------------------------------------------------

def test_list_tools_returns_validated_descriptors():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            discovery = await client.list_tools()
            names = [tool.tool_name for tool in discovery.tools]
            assert names == ["read_file", "write_file"]
            assert discovery.rejected == ()
            # 身份由 models 统一拼，客户端不重复实现
            assert discovery.tools[0].qualified_name == "fake::read_file"
            # MCP 的 inputSchema 已被映射成 input_schema
            assert discovery.tools[0].input_schema["type"] == "object"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_list_tools_rejects_invalid_tool_but_keeps_others():
    """服务端返回一个名字含 :: 的工具：必须被拒，但不能拖垮整次发现。"""
    async def scenario():
        client = McpClient(_config("bad-tool"))
        await client.start()
        try:
            discovery = await client.list_tools()
            assert [t.tool_name for t in discovery.tools] == ["read_file", "write_file"]
            assert discovery.rejected_count >= 1
            assert "tool_name_reserved_separator" in [i.code for i in discovery.rejected]
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 安全策略：call_tool 是唯一入口
# --------------------------------------------------------------------------

def test_call_tool_without_policy_requires_confirmation():
    """不传策略 = 默认策略（三张名单全空）= 必须确认，绝不自动执行。"""
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/tmp/a"})
            assert outcome.status is ToolExecutionStatus.CONFIRMATION_REQUIRED
            assert outcome.needs_confirmation is True
            assert outcome.text == ""          # 没有执行，所以没有输出
            assert outcome.permission is ToolPermission.CONFIRM
        finally:
            await client.close()

    asyncio.run(scenario())


def test_call_tool_allowed_executes():
    async def scenario():
        client = McpClient(_config(), policy=_trusted_policy())
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/tmp/a"})
            assert outcome.status is ToolExecutionStatus.EXECUTED
            assert outcome.ok is True
            assert "called read_file" in outcome.text
            assert "/tmp/a" in outcome.text
        finally:
            await client.close()

    asyncio.run(scenario())


def test_call_tool_confirmed_executes_when_policy_requires_confirmation():
    """策略要求确认时，显式 confirmed=True 才放行。"""
    async def scenario():
        client = McpClient(_config())   # 默认策略 -> CONFIRM
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/x"}, confirmed=True)
            assert outcome.status is ToolExecutionStatus.EXECUTED
        finally:
            await client.close()

    asyncio.run(scenario())


def test_call_tool_blocked_by_local_blocklist():
    """即使已信任 + 在允许名单，命中禁止名单也一票否决。"""
    async def scenario():
        policy = McpTrustPolicy(
            trusted=True,
            allowed_tools=("read_file",),
            locally_verified_readonly_tools=("read_file",),
            blocked_tools=("read_file",),
        )
        client = McpClient(_config(), policy=policy)
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/x"}, confirmed=True)
            assert outcome.status is ToolExecutionStatus.BLOCKED
            assert outcome.text == ""
            assert outcome.rule == "locally_blocked"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_call_tool_unknown_tool_fails_without_network():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("no_such_tool", {})
            assert outcome.status is ToolExecutionStatus.FAILED
            assert "未发现" in outcome.error
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 异常路径
# --------------------------------------------------------------------------

def test_server_error_returns_failed():
    async def scenario():
        client = McpClient(_config("tool-error"), policy=_trusted_policy())
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/x"})
            assert outcome.status is ToolExecutionStatus.FAILED
            assert "磁盘只读" in outcome.text
        finally:
            await client.close()

    asyncio.run(scenario())


def test_timeout_raises_on_list_tools():
    async def scenario():
        client = McpClient(_config("slow"), timeout=1.0)
        await client.start()
        try:
            with pytest.raises(McpTimeoutError):
                await client.list_tools()
            # 超时之后连接仍可用（pending 已清理）
            assert client.state is McpClientState.READY
        finally:
            await client.close()

    asyncio.run(scenario())


def test_jsonrpc_error_propagates():
    async def scenario():
        client = McpClient(_config("error"))
        await client.start()
        try:
            with pytest.raises(McpRemoteError) as excinfo:
                await client.list_tools()
            assert excinfo.value.code == -32603
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 资源释放
# --------------------------------------------------------------------------

def test_close_terminates_subprocess():
    """close() 之后子进程必须真的退出，不能留孤儿进程。"""
    async def scenario():
        transport = StdioTransport(sys.executable, (str(FAKE_SERVER), "--mode", "ok"))
        client = McpClient(_config(), transport=transport)
        await client.start()
        assert transport.pid is not None
        await client.close()
        assert transport.returncode is not None
        assert client.state is McpClientState.CLOSED

    asyncio.run(scenario())


def test_double_close_is_safe():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        await client.close()
        await client.close()          # 第二次不能抛
        assert client.state is McpClientState.CLOSED

    asyncio.run(scenario())


def test_noisy_stderr_does_not_deadlock():
    """子进程先往 stderr 灌 8KB 再处理请求。

    如果不排空 stderr，子进程会阻塞在写管道上，initialize 永远不返回。
    这个用例就是防"忘了 drain stderr"的回归。
    """
    async def scenario():
        client = McpClient(_config("noisy-stderr"), timeout=15.0)
        await client.start()
        try:
            assert client.state is McpClientState.READY
            discovery = await client.list_tools()
            assert len(discovery.tools) == 2
        finally:
            await client.close()

    asyncio.run(scenario())
