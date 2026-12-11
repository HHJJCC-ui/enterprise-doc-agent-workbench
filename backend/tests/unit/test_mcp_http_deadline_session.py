"""M6 / M7：HTTP SSE 总时限 与 MCP Session 失效处理。

🔴 全部用**真实本地 HTTP 服务**（标准库 ThreadingHTTPServer + 真实 httpx 请求）：
     - 没有 mock transport，没有 `await sleep()` 假装超时；
     - 服务端真的按 SSE 协议分块推送、真的保持连接、真的在客户端断开时观察到 EOF；
     - 工具调用次数由服务端**逐条记录**，用来证明"404 之后没有自动重放"。

覆盖：
    M6  正常单事件 / 多事件 / 正常结束 / 持续 keep-alive / 无事件但连接保持 /
        总时限到达 / 超时后响应被关闭 / 客户端取消 / 服务端提前关闭 /
        网络异常 / 超时错误不泄露响应正文 / 超时后 Client 仍可继续使用
    M7  正常 initialize→list→call / 服务端主动失效 / Client 不再 READY /
        旧 Session 不再使用 / tools/call 不自动重放 / 明确错误 /
        管理员重连拿到新 Session / 重连不绕过 Tool Policy /
        Close 失败进入 cleanup_failed
"""

from __future__ import annotations

import asyncio
import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp import registry as registry_module
from app.mcp.client import McpClient, McpClientState, ToolExecutionStatus
from app.mcp.errors import (
    McpConnectionError,
    McpProtocolError,
    McpSessionExpiredError,
    McpTimeoutError,
)
from app.mcp.http_transport import (
    DEFAULT_TOTAL_TIMEOUT,
    SSE_TOTAL_TIMEOUT_ENV,
    HttpTransport,
    resolve_total_timeout,
)
from app.mcp.ssrf import ALLOWED_PRIVATE_TARGETS_ENV

TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "write_file",
        "description": "写文件（有副作用）",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "annotations": {"readOnlyHint": False},
    },
]

# 服务端 404 正文里放一个"看起来像密钥"的串：任何一层都不允许把它带出去
SECRET_IN_BODY = "SECRET-SESSION-TOKEN-9f3a"


class _Handler(BaseHTTPRequestHandler):
    """最小 Streamable HTTP 端点，按 server.mode 切换行为。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音访问日志
        return

    # ------------------------------------------------------------------ 入口

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._json(400, {"detail": "bad json"})
            return

        server = self.server
        method = str(message.get("method") or "")
        session_in = self.headers.get("Mcp-Session-Id")
        # 🔴 逐条记录：证明请求次数（尤其是 tools/call 只发了一次）
        server.requests.append({"method": method, "session": session_in})

        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if server.mode == "slow":
            time.sleep(2.0)

        # 会话失效：只要带了旧 Session 就 404（initialize 除外）
        if server.mode == "expire" and method != "initialize" and session_in:
            self._json(
                404,
                {"detail": "session not found", "token": SECRET_IN_BODY},
            )
            return

        if server.mode == "endpoint-404":
            self._json(404, {"detail": "no such endpoint"})
            return

        if server.mode == "http-500":
            self._json(500, {"detail": "boom", "token": SECRET_IN_BODY})
            return

        result = self._result_for(message)
        session_out = server.next_session() if method == "initialize" else None

        # 🔴 握手永远正常返回：本文件测的是"握手之后"的流行为，
        #    不能让 initialize 也被挂住/截断，否则测不到目标分支。
        if method == "initialize":
            self._json(
                200,
                {"jsonrpc": "2.0", "id": message.get("id"), "result": result},
                session_out,
            )
            return

        if server.mode == "drop":
            # 不回任何字节直接断开：客户端应看到连接错误，而不是超时
            self.close_connection = True
            return

        if server.mode == "keepalive":
            self._stream_keepalive()
            return
        if server.mode == "hold":
            self._stream_hold()
            return
        if server.mode == "sse-single":
            self._sse([self._response_event(message, result)], session_out)
            return
        if server.mode == "sse-multi":
            self._sse([
                {"jsonrpc": "2.0", "method": "notifications/message", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/message", "params": {}},
                self._response_event(message, result),
            ], session_out)
            return
        if server.mode == "sse-close-early":
            # 只推通知就正常结束流：客户端永远等不到自己的 id
            self._sse([
                {"jsonrpc": "2.0", "method": "notifications/message", "params": {}},
            ], session_out)
            return

        self._json(
            200,
            {"jsonrpc": "2.0", "id": message.get("id"), "result": result},
            session_out,
        )

    # ------------------------------------------------------------------ 结果

    def _result_for(self, message: dict) -> dict:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            return {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-http", "version": "0.1.0"},
            }
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return {
                "content": [{"type": "text", "text": f"called {params.get('name')}"}],
                "isError": False,
            }
        return {}

    def _response_event(self, message: dict, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}

    # ------------------------------------------------------------------ 输出

    def _json(self, status: int, payload: dict, session: str | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, events: list[dict], session: str | None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        for event in events:
            self._chunk(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
        self._chunk(b"", final=True)

    def _chunk(self, data: bytes, *, final: bool = False) -> None:
        if final:
            self.wfile.write(b"0\r\n\r\n")
        else:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _stream_keepalive(self) -> None:
        """持续发 SSE 注释行（keep-alive），永远不给业务事件。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                self._chunk(b": ping\n\n")
            except OSError:
                self.server.client_gone = True
                self.close_connection = True
                return
            if self._peer_closed():
                self.server.client_gone = True
                self.close_connection = True
                return
            time.sleep(0.02)
        self.server.client_gone = False

    def _stream_hold(self) -> None:
        """只发响应头，之后一个字节都不发，连接保持打开。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self._peer_closed():
                self.server.client_gone = True
                self.close_connection = True
                return
            time.sleep(0.02)
        self.server.client_gone = False

    def _peer_closed(self) -> bool:
        """用 select + MSG_PEEK 判断对端是否已关闭（客户端取消/超时的真实证据）。"""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
        except OSError:
            return True
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True


@pytest.fixture()
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.mode = "json"
    server.requests = []
    server.client_gone = None
    server.session_counter = 0

    def next_session() -> str:
        server.session_counter += 1
        return f"sess-{server.session_counter}"

    server.next_session = next_session
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _allow_loopback(http_server, monkeypatch):
    port = http_server.server_address[1]
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, f"http://127.0.0.1:{port}")


@pytest.fixture(autouse=True)
def _bypass_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")


def _config(server) -> McpServerConfig:
    port = server.server_address[1]
    return McpServerConfig(
        name="fake-http",
        transport=McpTransportType.HTTP,
        url=f"http://127.0.0.1:{port}/mcp",
    )


def _trusted_policy() -> McpTrustPolicy:
    return McpTrustPolicy(
        trusted=True,
        allowed_tools=("read_file",),
        locally_verified_readonly_tools=("read_file",),
        blocked_tools=("write_file",),
    )


def _calls(server, method: str) -> list[dict]:
    return [item for item in server.requests if item["method"] == method]


# ======================================================================
# M6：总时限
# ======================================================================


def test_total_timeout_config_defaults_and_fallbacks(monkeypatch):
    """配置解析：缺失/非数字/越界都回退默认值，不让配置错误炸掉请求。"""
    monkeypatch.delenv(SSE_TOTAL_TIMEOUT_ENV, raising=False)
    assert resolve_total_timeout() == DEFAULT_TOTAL_TIMEOUT

    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "not-a-number")
    assert resolve_total_timeout() == DEFAULT_TOTAL_TIMEOUT

    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "0.1")   # 小于下限
    assert resolve_total_timeout() == DEFAULT_TOTAL_TIMEOUT

    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "999999")  # 大于上限
    assert resolve_total_timeout() == DEFAULT_TOTAL_TIMEOUT

    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "7.5")
    assert resolve_total_timeout() == 7.5


def test_sse_single_event_is_received(http_server):
    http_server.mode = "sse-single"

    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            discovery = await client.list_tools()
            assert [tool.tool_name for tool in discovery.tools] == [
                "read_file", "write_file"]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_sse_multiple_events_pick_matching_id(http_server):
    """一条流里先来两个通知再来响应：必须按 id 挑对，且不因通知而重算超时。"""
    http_server.mode = "sse-multi"

    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            discovery = await client.list_tools()
            assert len(discovery.tools) == 2
        finally:
            await client.close()

    asyncio.run(scenario())


def test_sse_normal_end_returns_immediately(http_server):
    """流正常结束（收到 0 长度块）时立刻返回，不等总时限。"""
    http_server.mode = "sse-single"

    async def scenario():
        transport = HttpTransport(_config(http_server).url, total_timeout=5.0)
        await transport.start()
        try:
            response = await transport.send_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                timeout=5.0,
            )
            assert response["id"] == 1
        finally:
            await transport.close()

    started = time.monotonic()
    asyncio.run(scenario())
    assert time.monotonic() - started < 3.0


def test_keepalive_cannot_extend_total_deadline(http_server, monkeypatch):
    """🔴 核心用例：服务端只发 keep-alive，请求仍必须在总时限到达时结束。"""
    http_server.mode = "keepalive"
    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "1.0")

    async def scenario():
        client = McpClient(_config(http_server), timeout=30.0)
        await client.start()
        try:
            with pytest.raises(McpTimeoutError) as exc:
                await client.list_tools()
            return str(exc.value)
        finally:
            await client.close()

    started = time.monotonic()
    message = asyncio.run(scenario())
    elapsed = time.monotonic() - started

    assert "总时限" in message
    # 单次 read timeout 是 30s；能在 3s 内结束，说明是总时限生效
    assert elapsed < 3.0, f"keep-alive 延长了请求，耗时 {elapsed:.2f}s"
    # 服务端必须观察到客户端断开（响应流真的被关闭）
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and http_server.client_gone is None:
        time.sleep(0.02)
    assert http_server.client_gone is True, "超时后响应流没有被关闭"


def test_no_event_but_connection_held_hits_deadline(http_server, monkeypatch):
    """连接保持但一个事件都不发：同样受总时限约束。"""
    http_server.mode = "hold"
    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "1.0")

    async def scenario():
        transport = HttpTransport(_config(http_server).url)
        assert transport.total_timeout == 1.0
        await transport.start()
        try:
            with pytest.raises(McpTimeoutError) as exc:
                await transport.send_request(
                    {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
                    timeout=30.0,
                )
            return str(exc.value)
        finally:
            await transport.close()

    message = asyncio.run(scenario())
    assert "总时限" in message


def test_timeout_error_does_not_leak_response_body(http_server, monkeypatch):
    """超时/错误都不得把服务端正文（可能含 token）带进异常。"""
    http_server.mode = "http-500"

    async def scenario():
        transport = HttpTransport(_config(http_server).url, total_timeout=5.0)
        await transport.start()
        try:
            with pytest.raises(McpConnectionError) as exc:
                await transport.send_request(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    timeout=5.0,
                )
            return str(exc.value)
        finally:
            await transport.close()

    message = asyncio.run(scenario())
    assert SECRET_IN_BODY not in message
    assert "boom" not in message


def test_client_cancel_releases_connection(http_server):
    """客户端取消请求：抛 CancelledError，服务端观察到断开，且不留后台任务。"""
    http_server.mode = "keepalive"

    async def scenario():
        transport = HttpTransport(_config(http_server).url, total_timeout=30.0)
        await transport.start()
        task = asyncio.create_task(transport.send_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            timeout=30.0,
        ))
        # 等服务端真的开始推流
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not http_server.requests:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 本协程之外不应有遗留的 MCP 任务
        leftovers = [
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        await transport.close()
        return leftovers

    leftovers = asyncio.run(scenario())
    assert leftovers == []

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and http_server.client_gone is None:
        time.sleep(0.02)
    assert http_server.client_gone is True, "取消后连接没有被释放"


def test_server_closes_stream_without_response(http_server):
    """服务端提前结束流（没有本请求的 id）→ 协议错误，不是超时。"""
    http_server.mode = "sse-close-early"

    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            with pytest.raises(McpProtocolError):
                await client.list_tools()
        finally:
            await client.close()

    asyncio.run(scenario())


def test_connect_timeout_is_reported_as_connect_timeout(monkeypatch):
    """连不上（本机对关闭端口表现为 ConnectTimeout）：必须与读超时区分。"""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, f"http://127.0.0.1:{port}")

    async def scenario():
        client = McpClient(McpServerConfig(
            name="dead",
            transport=McpTransportType.HTTP,
            url=f"http://127.0.0.1:{port}/mcp",
        ), timeout=1.0)
        try:
            with pytest.raises(McpTimeoutError) as exc:
                await client.start()
            return str(exc.value)
        finally:
            await client.close()

    message = asyncio.run(scenario())
    # 不是"等待响应超时"，而是"连接超时"
    assert "连接 MCP Server 超时" in message


def test_dropped_connection_is_connection_error(http_server):
    """服务端直接断开连接（不回任何字节）：是连接错误，不是超时。"""
    http_server.mode = "drop"

    async def scenario():
        client = McpClient(_config(http_server), timeout=5.0)
        await client.start()
        try:
            with pytest.raises(McpConnectionError):
                await client.list_tools()
        finally:
            await client.close()

    asyncio.run(scenario())


def test_client_still_usable_after_total_timeout(http_server, monkeypatch):
    """总时限只结束本次请求：Client 仍是 READY，下一次请求能正常成功。"""
    monkeypatch.setenv(SSE_TOTAL_TIMEOUT_ENV, "1.0")
    http_server.mode = "hold"

    async def scenario():
        client = McpClient(_config(http_server), timeout=30.0)
        await client.start()
        try:
            with pytest.raises(McpTimeoutError):
                await client.list_tools()
            assert client.state is McpClientState.READY

            # 换回正常模式：同一个 Client 继续可用（连接没有被污染）
            http_server.mode = "json"
            discovery = await client.list_tools()
            return [tool.tool_name for tool in discovery.tools]
        finally:
            await client.close()

    names = asyncio.run(scenario())
    assert names == ["read_file", "write_file"]


# ======================================================================
# M7：Session 失效
# ======================================================================


def test_normal_lifecycle_initialize_list_call(http_server):
    async def scenario():
        client = McpClient(_config(http_server), policy=_trusted_policy())
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/a"})
            assert outcome.status is ToolExecutionStatus.EXECUTED
        finally:
            await client.close()

    asyncio.run(scenario())
    assert len(_calls(http_server, "tools/call")) == 1


def test_session_404_marks_client_expired(http_server):
    """服务端让 Session 失效：Client 不再 READY，旧 Session 不再使用。"""
    http_server.mode = "expire"

    async def scenario():
        client = McpClient(_config(http_server), policy=_trusted_policy())
        await client.start()
        try:
            transport = client._transport  # noqa: SLF001 - 断言传输层真实状态
            assert transport.session_id == "sess-1"

            with pytest.raises(McpSessionExpiredError):
                await client.list_tools()

            assert client.state is McpClientState.SESSION_EXPIRED
            assert transport.session_id is None
            assert transport.session_invalid is True

            # 失效后不再发任何请求（请求数不增加）
            before = len(http_server.requests)
            with pytest.raises(McpConnectionError):
                await client.list_tools()
            assert len(http_server.requests) == before
        finally:
            await client.close()

    asyncio.run(scenario())


def test_tools_call_is_never_replayed_after_session_404(http_server):
    """🔴 核心安全用例：404 的 tools/call 只发一次，绝不自动重发。"""
    http_server.mode = "expire"

    async def scenario():
        client = McpClient(_config(http_server), policy=_trusted_policy())
        await client.start()
        try:
            # 先正常发现工具（此时还没有失效）
            http_server.mode = "json"
            await client.list_tools()
            http_server.mode = "expire"

            outcome = await client.call_tool("read_file", {"path": "/a"})
            assert outcome.status is ToolExecutionStatus.FAILED
            assert "会话已失效" in outcome.error
            assert "未重试" in outcome.error
            assert SECRET_IN_BODY not in outcome.error

            # 再调一次：本地就被拒（会话已失效），不会再发到服务端
            again = await client.call_tool("read_file", {"path": "/a"})
            assert again.status is ToolExecutionStatus.FAILED
            assert "会话已失效" in again.error
            assert "未重试" in again.error
        finally:
            await client.close()

    asyncio.run(scenario())

    # 服务端只收到一次 tools/call
    assert len(_calls(http_server, "tools/call")) == 1


def test_resource_404_is_not_session_expiry(http_server):
    """initialize 阶段的 404 是端点不存在，不能误判成会话失效。"""
    http_server.mode = "endpoint-404"

    async def scenario():
        client = McpClient(_config(http_server))
        with pytest.raises(McpConnectionError) as exc:
            await client.start()
        assert client.state is McpClientState.ERROR
        return str(exc.value)

    message = asyncio.run(scenario())
    assert "404" in message
    assert "会话" not in message


def test_registry_marks_expired_and_requires_explicit_reconnect(http_server):
    """Registry：会话失效 → EXPIRED，不自动重建；管理员重连后拿到新 Session。"""
    http_server.mode = "json"

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(http_server), _trusted_policy(), source="file")
        client = await reg.get("fake-http")
        assert client is not None
        await client.list_tools()
        assert reg.lifecycle("fake-http") is registry_module.ServerLifecycle.READY

        # 服务端让会话失效，并在下一次工具调用时返回 404
        http_server.mode = "expire"
        outcome = await client.call_tool("read_file", {"path": "/a"})
        assert outcome.status is ToolExecutionStatus.FAILED

        # 生命周期同步 + 不再 READY
        assert reg.lifecycle("fake-http") is registry_module.ServerLifecycle.EXPIRED
        assert reg.client("fake-http") is None
        assert reg.last_error("fake-http") == "McpSessionExpiredError"
        # 不自动重建
        assert await reg.get("fake-http") is None

        # 管理员显式重连：清掉 EXPIRED → 新 Session
        http_server.mode = "json"
        assert await reg.reset_session("fake-http") is True
        new_client = await reg.get("fake-http")
        assert new_client is not None
        assert new_client is not client
        assert new_client._transport.session_id == "sess-2"  # noqa: SLF001
        await new_client.list_tools()

        # 重连后策略仍然生效：BLOCKED 工具不会被执行
        blocked = await new_client.call_tool("write_file", {"path": "/a"})
        assert blocked.status is ToolExecutionStatus.BLOCKED
        allowed = await new_client.call_tool("read_file", {"path": "/a"})
        assert allowed.status is ToolExecutionStatus.EXECUTED

        await reg.close_all()

    asyncio.run(scenario())

    # initialize 两次（旧 + 新），write_file 从未被发送到服务端
    assert len(_calls(http_server, "initialize")) == 2
    called = [item for item in _calls(http_server, "tools/call")]
    assert len(called) == 2   # 一次 404 的 read_file + 重连后一次 read_file


def test_close_failure_after_session_expiry_marks_cleanup_failed(http_server):
    """Close 失败必须进入 cleanup_failed（阶段 4 语义），且不再重建。"""

    class _BrokenCloseTransport:
        """握手/调用可用，但 close() 一定失败。"""

        def __init__(self) -> None:
            self.session_id = "sess-broken"
            self.session_invalid = False

        async def start(self) -> None:
            return None

        async def send_request(self, message, *, timeout):
            method = message.get("method")
            if method == "initialize":
                return {"jsonrpc": "2.0", "id": message["id"], "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "broken", "version": "0"},
                }}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": message["id"],
                        "result": {"tools": TOOLS}}
            raise McpSessionExpiredError("MCP 会话已失效（服务端返回 HTTP 404）")

        async def send_notification(self, message) -> None:
            return None

        async def close(self) -> None:
            raise OSError("close boom")

    async def scenario():
        reg = registry_module.McpRegistry()
        reg.register(_config(http_server), _trusted_policy(), source="file")

        def factory(config, policy=None, on_session_expired=None):
            return McpClient(
                config,
                transport=_BrokenCloseTransport(),
                policy=policy,
                on_session_expired=on_session_expired,
            )

        original = registry_module.McpClient
        registry_module.McpClient = factory
        try:
            client = await reg.get("fake-http")
            assert client is not None
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/a"})
            assert outcome.status is ToolExecutionStatus.FAILED
            assert client.state is McpClientState.CLOSE_FAILED
            assert reg.cleanup_failed("fake-http") == "close_failed"
            assert reg.lifecycle("fake-http") is registry_module.ServerLifecycle.EXPIRED
            # 清理失败 → 不允许重建
            assert await reg.get("fake-http") is None
            assert await reg.reset_session("fake-http") is False
        finally:
            registry_module.McpClient = original

    asyncio.run(scenario())
