"""MCP Client + HTTP 传输：真实本地 HTTP 服务集成测试。

🔴 这不是 Mock：
     用标准库 `ThreadingHTTPServer` 起一个**真的监听 127.0.0.1 端口**的服务，
     客户端用 httpx 发**真的 HTTP 请求**。没有打桩、没有替换 transport。

覆盖：initialize、session id 透传、tools/list、tools/call、
      SSE 响应解析、HTTP 5xx、超时、关闭。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.client import McpClient, McpClientState, ToolExecutionStatus
from app.mcp.errors import McpAuthError, McpConnectionError, McpTimeoutError
from app.mcp.ssrf import ALLOWED_PRIVATE_TARGETS_ENV

TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    }
]


class _McpHandler(BaseHTTPRequestHandler):
    """最小的 Streamable HTTP 端点。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音：测试输出不要被访问日志淹没
        return

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 的约定命名
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send(400, b'{"detail":"bad json"}', "application/json")
            return

        self.server.seen_sessions.append(self.headers.get("Mcp-Session-Id"))
        mode = self.server.mode

        # 通知：202 无响应体
        if message.get("method") == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if mode == "slow":
            time.sleep(3)

        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/internal")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if mode == "auth":
            self._send(401, b'{"detail":"unauthorized"}', "application/json")
            return

        if mode == "error":
            self._send(500, b'{"detail":"boom"}', "application/json")
            return

        result = self._result_for(message)

        if mode == "sse-open":
            # 真实场景：SSE 在给出响应后**保持连接**，用于后续服务端通知。
            # 客户端必须在读到匹配 id 时立刻返回并主动关闭，而不是等流结束。
            payload = (
                "event: message\n"
                "data: " + json.dumps({
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {},
                }) + "\n\n"
                "event: message\n"
                "data: " + json.dumps({
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": self._result_for(message),
                }) + "\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n")
            self.wfile.flush()
            time.sleep(2.0)          # 服务端不关流
            self.wfile.write(b"0\r\n\r\n")
            return

        if mode == "sse":
            # 先推一条无关通知，再推真正的响应 —— 客户端必须按 id 挑对
            body = (
                "event: message\n"
                'data: {"jsonrpc":"2.0","method":"notifications/message","params":{}}\n'
                "\n"
                "event: message\n"
                f"data: {json.dumps({'jsonrpc': '2.0', 'id': message.get('id'), 'result': result})}\n"
                "\n"
            ).encode("utf-8")
            self._send(200, body, "text/event-stream")
            return

        payload = {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
        self._send(200, json.dumps(payload).encode("utf-8"), "application/json")

    def _result_for(self, message: dict) -> dict:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            return {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-http-server", "version": "0.1.0"},
            }
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return {
                "content": [{
                    "type": "text",
                    "text": f"called {params.get('name')} over http",
                }],
                "isError": False,
            }
        return {}

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Streamable HTTP 的会话 id
        self.send_header("Mcp-Session-Id", "sess-test-001")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _McpHandler)
    server.daemon_threads = True
    server.mode = "json"
    server.seen_sessions = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _allow_loopback_for_test_server(http_server, monkeypatch):
    """本文件的 Server 真的监听 127.0.0.1，使用精确白名单放行该端口。"""
    port = http_server.server_address[1]
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, f"http://127.0.0.1:{port}")


@pytest.fixture(autouse=True)
def _bypass_proxy(monkeypatch):
    """本机代理会拦截 127.0.0.1 的请求（项目踩过的坑），测试里显式绕开。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")


def _config(server) -> McpServerConfig:
    port = server.server_address[1]
    return McpServerConfig(
        name="fake-http",
        transport=McpTransportType.HTTP,
        url=f"http://127.0.0.1:{port}/mcp",
    )


def test_initialize_and_list_tools_over_http(http_server):
    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            assert client.state is McpClientState.READY
            assert client.server_info["name"] == "fake-http-server"

            discovery = await client.list_tools()
            assert [t.tool_name for t in discovery.tools] == ["read_file"]
            assert discovery.tools[0].qualified_name == "fake-http::read_file"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_session_id_is_captured_and_reused(http_server):
    """服务端下发的 Mcp-Session-Id 必须带回后续请求，否则会被当成新会话。"""
    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            await client.list_tools()
        finally:
            await client.close()

    asyncio.run(scenario())

    sessions = http_server.seen_sessions
    assert sessions[0] is None                 # initialize 之前没有会话
    assert "sess-test-001" in sessions[1:]     # 之后的请求都带上了


def test_call_tool_over_http(http_server):
    async def scenario():
        policy = McpTrustPolicy(
            trusted=True,
            allowed_tools=("read_file",),
            locally_verified_readonly_tools=("read_file",),
        )
        client = McpClient(_config(http_server), policy=policy)
        await client.start()
        try:
            await client.list_tools()
            outcome = await client.call_tool("read_file", {"path": "/a"})
            assert outcome.status is ToolExecutionStatus.EXECUTED
            assert "over http" in outcome.text
        finally:
            await client.close()

    asyncio.run(scenario())


def test_sse_response_is_parsed_by_id(http_server):
    """SSE 里第一条是通知、第二条才是响应 —— 必须按 id 挑对。"""
    http_server.mode = "sse"

    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            discovery = await client.list_tools()
            assert [t.tool_name for t in discovery.tools] == ["read_file"]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_sse_returns_as_soon_as_response_arrives(http_server):
    """SSE 流保持打开时，客户端不能傻等到超时。"""
    http_server.mode = "sse-open"

    async def scenario():
        client = McpClient(_config(http_server))
        await client.start()
        try:
            discovery = await client.list_tools()
            return [t.tool_name for t in discovery.tools]
        finally:
            await client.close()

    started = time.monotonic()
    names = asyncio.run(scenario())
    elapsed = time.monotonic() - started

    assert names == ["read_file"]
    # 服务端还要再挂 2 秒；提前返回说明流式读取生效（留足余量避免抖动误判）
    assert elapsed < 1.5, f"SSE 没有提前返回，耗时 {elapsed:.2f}s"


def test_redirects_are_not_followed(http_server):
    """公网地址 302 到内网就绕过了 SSRF 检查 —— 必须拒绝跟随。"""
    http_server.mode = "redirect"

    async def scenario():
        client = McpClient(_config(http_server))
        try:
            with pytest.raises(McpConnectionError) as exc:
                await client.start()
            return str(exc.value)
        finally:
            await client.close()

    message = asyncio.run(scenario())
    assert "重定向" in message


def test_401_is_reported_as_auth_error(http_server):
    http_server.mode = "auth"

    async def scenario():
        client = McpClient(_config(http_server))
        try:
            with pytest.raises(McpAuthError) as exc:
                await client.start()
            return str(exc.value)
        finally:
            await client.close()

    message = asyncio.run(scenario())
    assert "认证" in message
    assert "unauthorized" not in message   # 不回显服务端正文


def test_http_500_raises_connection_error(http_server):
    http_server.mode = "error"

    async def scenario():
        client = McpClient(_config(http_server))
        with pytest.raises(McpConnectionError) as exc:
            await client.start()
        return str(exc.value)

    message = asyncio.run(scenario())
    # 服务端正文（{"detail":"boom"}）不得进入异常与用户可见信息
    assert "boom" not in message
    assert "脱敏" in message


def test_http_timeout_raises(http_server):
    http_server.mode = "slow"

    async def scenario():
        client = McpClient(_config(http_server), timeout=1.0)
        with pytest.raises(McpTimeoutError):
            await client.start()
        await client.close()

    asyncio.run(scenario())


def test_close_is_safe_without_start():
    async def scenario():
        client = McpClient(McpServerConfig(
            name="never-started",
            transport=McpTransportType.HTTP,
            url="http://127.0.0.1:1/mcp",
        ))
        await client.close()          # 从未启动也不能抛
        assert client.state is McpClientState.CLOSED

    asyncio.run(scenario())
