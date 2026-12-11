"""DNS pinning 的真实连接测试（本地 HTTP Server + 受控 DNS）。

🔴 不访问公网/内网真实地址：
   - Server 只监听 127.0.0.1 的临时端口；
   - 只替换 `app.mcp.ssrf.socket.getaddrinfo` 的返回值；
   - 其余 hostname 交回真实解析函数。
"""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.mcp import ssrf
from app.mcp.client import McpClient
from app.mcp.errors import McpConnectionError
from app.mcp.ssrf import ALLOWED_PRIVATE_TARGETS_ENV

REAL_GETADDRINFO = socket.getaddrinfo


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: ANN002 - 静音
        return

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.server.seen_hosts.append(self.headers.get("Host"))
        length = int(self.headers.get("Content-Length") or 0)
        message = json.loads(self.rfile.read(length).decode("utf-8"))
        method = message.get("method")

        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pin-test", "version": "1.0"},
            }
        elif method == "tools/list":
            result = {"tools": [{
                "name": "ping",
                "description": "回显",
                "inputSchema": {"type": "object"},
            }]}
        else:
            result = {}

        body = json.dumps(
            {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Mcp-Session-Id", "pin-session")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.seen_hosts = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ALLOWED_PRIVATE_TARGETS_ENV, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")


def _config(hostname: str, port: int) -> McpServerConfig:
    return McpServerConfig(
        name="pin-test",
        transport=McpTransportType.HTTP,
        url=f"http://{hostname}:{port}/mcp",
    )


def test_pinned_ip_is_used_but_host_header_keeps_original_domain(local_server, monkeypatch):
    """精确白名单下，域名解析到 127.0.0.1；连接必须使用该 IP，Host 仍为域名。"""
    port = local_server.server_address[1]
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, f"http://pinned.test:{port}")

    def fake_getaddrinfo(host, requested_port, **kwargs):
        if host == "pinned.test":
            return [(2, 1, 6, "", ("127.0.0.1", requested_port))]
        return REAL_GETADDRINFO(host, requested_port, **kwargs)

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake_getaddrinfo)

    async def scenario():
        client = McpClient(_config("pinned.test", port))
        await client.start()
        try:
            discovery = await client.list_tools()
            assert [tool.tool_name for tool in discovery.tools] == ["ping"]
            # TLS 配置保持默认校验（没有被 verify=False 绕过）
            pool = client._transport._client._transport._pool
            assert pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
        finally:
            await client.close()

    asyncio.run(scenario())
    assert local_server.seen_hosts
    assert local_server.seen_hosts[0].startswith("pinned.test")


def test_dns_rebinding_cannot_reach_local_server(local_server, monkeypatch):
    """第一次解析返回公网地址通过检查，第二次返回内网地址时连接必须被拒绝。"""
    port = local_server.server_address[1]
    calls = {"count": 0}

    def rebinding_getaddrinfo(host, requested_port, **kwargs):
        if host == "rebind.test":
            calls["count"] += 1
            ip = "93.184.216.34" if calls["count"] == 1 else "127.0.0.1"
            return [(2, 1, 6, "", (ip, requested_port))]
        return REAL_GETADDRINFO(host, requested_port, **kwargs)

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", rebinding_getaddrinfo)

    async def scenario():
        client = McpClient(_config("rebind.test", port))
        # 第一次检查通过，但真正建连时复查发现地址已变成内网地址 -> 初始化失败
        with pytest.raises(McpConnectionError):
            await client.start()
        await client.close()  # 可重复调用

    asyncio.run(scenario())
    assert calls["count"] >= 2
    assert local_server.seen_hosts == []  # 没有任何请求到达本地服务
