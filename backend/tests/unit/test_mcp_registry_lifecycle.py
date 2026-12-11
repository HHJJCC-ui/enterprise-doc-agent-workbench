"""MCP Registry 生命周期与 in_flight 原子准入的确定性并发测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp import registry as registry_module
from app.mcp.client import McpClient, McpClientState, ToolExecutionStatus
from app.mcp.errors import McpServerBusyError
from app.mcp.registry import ServerLifecycle


def _config(name: str = "svc") -> McpServerConfig:
    return McpServerConfig(
        name=name,
        transport=McpTransportType.HTTP,
        url="http://mcp.example.com/mcp",
        enabled=True,
    )


class StubClient:
    def __init__(self, config, policy=None, *, handshake_wait: bool = True):
        self.config = config
        self.policy = policy
        self.state = McpClientState.NEW
        self._in_flight = 0
        self._closing = False
        self.start_calls = 0
        self.close_calls = 0
        self.start_error: Exception | None = None
        self.close_error: Exception | None = None
        self.handshake_wait = handshake_wait
        self.started = asyncio.Event()
        self.release_handshake = asyncio.Event()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def closing(self) -> bool:
        return self._closing

    async def start(self) -> None:
        self.start_calls += 1
        self.state = McpClientState.INITIALIZING
        self.started.set()
        if self.handshake_wait:
            await self.release_handshake.wait()
        if self.start_error is not None:
            raise self.start_error
        self.state = McpClientState.READY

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


async def _wait_until(condition, *, what: str):
    for _ in range(10000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"条件未达成：{what}")


def _install_stub(monkeypatch, *, handshake_wait=True, close_error=None):
    created: list[StubClient] = []

    def factory(config, policy=None, on_session_expired=None):
        client = StubClient(config, policy, handshake_wait=handshake_wait)
        client.on_session_expired = on_session_expired
        client.close_error = close_error
        created.append(client)
        return client

    monkeypatch.setattr(registry_module, "McpClient", factory)
    return created


def test_connect_handshake_then_delete_does_not_leave_client(monkeypatch):
    created = _install_stub(monkeypatch)

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(), source="file")
        connect_task = asyncio.create_task(reg.get("svc"))
        await _wait_until(lambda: bool(created), what="Registry 创建 StubClient")
        await created[0].started.wait()
        await reg.begin_delete("svc")
        assert reg.lifecycle("svc") is ServerLifecycle.DELETING
        created[0].release_handshake.set()
        assert await connect_task is None
        assert await reg.complete_delete("svc") is True

        assert reg.config("svc") is None
        assert reg.client("svc") is None
        assert reg._clients == {}
        assert "svc" not in reg._locks
        assert created[0].close_calls >= 1
        assert created[0].state is McpClientState.CLOSED

    asyncio.run(scenario())


def test_delete_first_rejects_later_connect(monkeypatch):
    _install_stub(monkeypatch)

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(), source="file")
        await reg.begin_delete("svc")
        assert await reg.get("svc") is None
        assert await reg.complete_delete("svc") is True
        assert await reg.get("svc") is None
        assert reg.config("svc") is None

    asyncio.run(scenario())


def test_concurrent_connect_creates_single_client(monkeypatch):
    created = _install_stub(monkeypatch)

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(), source="file")
        first = asyncio.create_task(reg.get("svc"))
        await _wait_until(lambda: bool(created), what="Registry 创建 StubClient")
        await created[0].started.wait()
        second = asyncio.create_task(reg.get("svc"))
        created[0].release_handshake.set()
        clients = await asyncio.gather(first, second)
        assert clients[0] is clients[1]
        assert len(created) == 1
        assert created[0].start_calls == 1
        assert reg.client("svc") is clients[0]

        await reg.close_all()

    asyncio.run(scenario())


def test_close_failure_is_not_reported_as_cleaned(monkeypatch):
    created = _install_stub(monkeypatch, handshake_wait=False, close_error=RuntimeError("boom"))

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(), source="file")
        client = await reg.get("svc")
        assert client is created[0]
        assert await reg.complete_delete("svc") is False
        assert reg.config("svc") is None
        assert reg.cleanup_failed("svc")
        assert client.state is McpClientState.CLOSE_FAILED
        assert client in reg._zombie_clients

        await reg.close_all()

    asyncio.run(scenario())


class GateTransport:
    """可控 transport：握手立即成功，tools/call 在 Event 上暂停。"""

    def __init__(self, *, fail: bool = False):
        self.started = asyncio.Event()
        self.request_started = asyncio.Event()
        self.release_request = asyncio.Event()
        self.close_calls = 0
        self.fail = fail

    async def start(self) -> None:
        self.started.set()

    async def send_request(self, message, timeout=None):
        if message.get("method") == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "serverInfo": {"name": "stub", "version": "0"},
                },
            }
        if message.get("method") == "tools/call":
            self.request_started.set()
            await self.release_request.wait()
            if self.fail:
                raise RuntimeError("transport exploded")
            return {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
            }
        raise AssertionError(f"unexpected method {message.get('method')}")

    async def send_notification(self, message, timeout=None) -> None:
        return None

    async def close(self) -> None:
        self.close_calls += 1


@pytest.fixture(autouse=True)
def _allow_http_target(monkeypatch):
    """Stub transport 不走网络；只绕过 Client 连接时的 SSRF 重复检查。"""
    async def allow(url: str):
        return None
    monkeypatch.setattr("app.mcp.client.check_url_target", allow)


def _ready_client(transport: GateTransport) -> McpClient:
    config = _config("gate")
    client = McpClient(
        config,
        transport=transport,
        policy=McpTrustPolicy(
            trusted=True,
            allowed_tools=("ok",),
            locally_verified_readonly_tools=("ok",),
        ),
    )
    return client


def _descriptor():
    from app.extensions.models import McpToolDescriptor

    return McpToolDescriptor(
        server_name="gate",
        tool_name="ok",
        description="测试工具",
        input_schema={"type": "object"},
        annotations={"readOnlyHint": True},
    )


def test_tool_call_in_flight_lifecycle():
    transport = GateTransport()

    async def scenario():
        client = _ready_client(transport)
        await client.start()
        client._tools["ok"] = _descriptor()

        task = asyncio.create_task(client.call_tool("ok", {}, confirmed=True))
        await transport.request_started.wait()
        assert client.in_flight == 1

        # 准入和 in_flight 增加是原子的：Disconnect/Delete 不能进入关闭流程
        assert await client.begin_close() is False
        transport.release_request.set()
        outcome = await task
        assert outcome.status is ToolExecutionStatus.EXECUTED
        assert client.in_flight == 0

        await client.close()

    asyncio.run(scenario())


def test_tool_call_exception_releases_in_flight():
    transport = GateTransport(fail=True)

    async def scenario():
        client = _ready_client(transport)
        await client.start()
        client._tools["ok"] = _descriptor()
        task = asyncio.create_task(client.call_tool("ok", {}, confirmed=True))
        await transport.request_started.wait()
        transport.release_request.set()
        with pytest.raises(RuntimeError):
            await task
        assert client.in_flight == 0
        await client.close()

    asyncio.run(scenario())


def test_cancelled_tool_call_releases_in_flight():
    transport = GateTransport()

    async def scenario():
        client = _ready_client(transport)
        await client.start()
        client._tools["ok"] = _descriptor()
        task = asyncio.create_task(client.call_tool("ok", {}, confirmed=True))
        await transport.request_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.in_flight == 0
        transport.release_request.set()
        await client.close()

    asyncio.run(scenario())


def test_closing_client_rejects_new_tool_call_and_can_resume():
    transport = GateTransport()

    async def scenario():
        client = _ready_client(transport)
        await client.start()
        client._tools["ok"] = _descriptor()

        assert await client.begin_close() is True
        outcome = await client.call_tool("ok", {}, confirmed=True)
        assert outcome.status is ToolExecutionStatus.FAILED
        assert "正在关闭" in outcome.error
        assert transport.close_calls == 0

        await client.cancel_close()
        transport.release_request.set()
        outcome = await client.call_tool("ok", {}, confirmed=True)
        assert outcome.status is ToolExecutionStatus.EXECUTED
        await client.close()

    asyncio.run(scenario())


def test_delete_with_active_registry_tool_call_is_busy(monkeypatch):
    """真实 McpClient + GateTransport：Registry 删除准入不能砍掉活动请求。"""
    transport = GateTransport()
    real_client = _ready_client(transport)
    real_client._tools["ok"] = _descriptor()

    def factory(config, policy=None, on_session_expired=None):
        real_client.on_session_expired = on_session_expired
        return real_client

    monkeypatch.setattr(registry_module, "McpClient", factory)

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config("gate"), source="file")
        connected = await reg.get("gate")
        assert connected is real_client

        call_task = asyncio.create_task(real_client.call_tool("ok", {}, confirmed=True))
        await transport.request_started.wait()
        with pytest.raises(McpServerBusyError):
            await reg.begin_delete("gate")
        assert reg.lifecycle("gate") is not ServerLifecycle.DELETING
        assert transport.close_calls == 0

        transport.release_request.set()
        outcome = await call_task
        assert outcome.status is ToolExecutionStatus.EXECUTED
        assert real_client.in_flight == 0

        await reg.disconnect("gate")
        await reg.close_all()

    asyncio.run(scenario())
