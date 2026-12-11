"""MCP 管理接口的写操作（新增 / 连接 / 断开 / 删除）。

🔴 真实运行：
   - STDIO 用**真实子进程**（tests/support/fake_mcp_server.py）；
   - HTTP 用**真实监听 127.0.0.1 的 ThreadingHTTPServer**；
   - 配置文件落在 pytest tmp_path，不碰 backend/data。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.main import app
from app.mcp import registry as registry_module
from app.mcp.bootstrap import register_mcp_servers
from app.mcp.registry import McpRegistry
from app.mcp.ssrf import ALLOWED_PRIVATE_TARGETS_ENV
from app.mcp.stdio_policy import STDIO_ALLOWLIST_ENV

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


class _FakeUser:
    id = 7
    username = "admin"
    is_admin = True
    is_active = True


class _McpHandler(BaseHTTPRequestHandler):
    """最小 Streamable HTTP 端点，额外记录收到的请求头。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: ANN002 - 静音访问日志
        return

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        message = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.seen.append({
            "method": message.get("method"),
            "authorization": self.headers.get("Authorization"),
            "protocol": self.headers.get("Mcp-Protocol-Version"),
            "session": self.headers.get("Mcp-Session-Id"),
        })

        if message.get("method") == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if message.get("method") == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "admin-test", "version": "1.0"},
            }
        elif message.get("method") == "tools/list":
            result = {"tools": [{
                "name": "ping",
                "description": "回显",
                "inputSchema": {"type": "object"},
            }]}
        else:
            result = {"content": [{"type": "text", "text": "pong"}], "isError": False}

        body = json.dumps(
            {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Mcp-Session-Id", "sess-admin-1")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _McpHandler)
    server.daemon_threads = True
    server.seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def admin_env(tmp_path, monkeypatch, http_server):
    """隔离配置存储、打开内网地址（被测 Server 就在 127.0.0.1）。"""
    monkeypatch.setenv("MCP_SERVERS_FILE", str(tmp_path / "mcp_servers.json"))
    port = http_server.server_address[1]
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, f"http://127.0.0.1:{port}")
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV, f'"{sys.executable}" "{FAKE_SERVER}"')
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    return tmp_path / "mcp_servers.json"


async def _request(method: str, path: str, body: dict | None = None):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, path, json=body)
        payload = response.json() if response.content else None
        return response.status_code, payload


def _run(scenario):
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    try:
        return asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()


def _stdio_payload(name: str = "local-fs", enabled: bool = True) -> dict:
    return {
        "name": name,
        "transport": "stdio",
        "description": "测试用本地 MCP",
        "enabled": enabled,
        "command": sys.executable,
        "args": [str(FAKE_SERVER), "--mode", "ok"],
    }


def _http_payload(server, name: str = "remote", **extra) -> dict:
    port = server.server_address[1]
    payload = {
        "name": name,
        "transport": "http",
        "url": f"http://127.0.0.1:{port}/mcp",
    }
    payload.update(extra)
    return payload


# --------------------------------------------------------------------------
# 新增 + 连接 + 工具 + 删除（完整生命周期）
# --------------------------------------------------------------------------

def test_stdio_create_connect_and_delete(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            code, created = await _request("POST", "/api/v1/mcp/servers", _stdio_payload())
            list_code, listed = await _request("GET", "/api/v1/mcp/servers")
            connect_code, connect = await _request(
                "POST", "/api/v1/mcp/servers/local-fs/connect")
            tools_code, tools = await _request(
                "GET", "/api/v1/mcp/servers/local-fs/tools")
            del_code, _ = await _request("DELETE", "/api/v1/mcp/servers/local-fs")
            after_code, after = await _request("GET", "/api/v1/mcp/servers")
            return (code, created, list_code, listed, connect_code, connect,
                    tools_code, tools, del_code, after_code, after)
        finally:
            await reg.close_all()

    (code, created, list_code, listed, connect_code, connect,
     tools_code, tools, del_code, after_code, after) = _run(scenario)

    # 新增只登记，不连接
    assert code == 201
    assert created["status"] == "disconnected"
    assert created["source"] == "file"
    assert created["tool_count"] is None
    assert "ai-project" not in json.dumps(created)   # command 已脱敏

    assert list_code == 200
    assert [item["name"] for item in listed["items"]] == ["local-fs"]

    # 真的连上了子进程
    assert connect_code == 200
    assert connect["status"] == "connected"
    assert connect["latency_ms"] is not None

    assert tools_code == 200
    assert [item["name"] for item in tools["items"]] == ["read_file", "write_file"]
    assert tools["items"][0]["permission"] == "confirm"

    # 删除后列表真变空，配置文件里也不再有它
    assert del_code == 204
    assert after_code == 200 and after["items"] == []
    assert "local-fs" not in admin_env.read_text(encoding="utf-8")


def test_duplicate_name_is_conflict(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            first, _ = await _request("POST", "/api/v1/mcp/servers", _stdio_payload())
            second, body = await _request("POST", "/api/v1/mcp/servers", _stdio_payload())
            return first, second, body
        finally:
            await reg.close_all()

    first, second, body = _run(scenario)
    assert first == 201
    assert second == 409
    assert "已存在" in body["detail"]


def test_invalid_name_and_url_are_422(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, bad_name = await _request("POST", "/api/v1/mcp/servers", {
                "name": "bad name!", "transport": "http",
                "url": "https://example.com/mcp",
            })
            _, bad_url = await _request("POST", "/api/v1/mcp/servers", {
                "name": "remote", "transport": "http", "url": "ftp://example.com/mcp",
            })
            _, missing_command = await _request("POST", "/api/v1/mcp/servers", {
                "name": "local", "transport": "stdio",
            })
            return bad_name, bad_url, missing_command
        finally:
            await reg.close_all()

    bad_name, bad_url, missing_command = _run(scenario)
    assert bad_name["detail"][0]["loc"] == ["name"]
    assert "url" in bad_url["detail"][0]["msg"] or "http" in bad_url["detail"][0]["msg"]
    assert missing_command["detail"][0]["loc"] == ["command"]


# --------------------------------------------------------------------------
# 安全：SSRF / STDIO 白名单 / 明文凭据
# --------------------------------------------------------------------------

def test_ssrf_blocks_loopback_when_switch_is_off(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, blocked = await _request("POST", "/api/v1/mcp/servers", {
                "name": "local-http", "transport": "http",
                "url": "http://127.0.0.1:8000/mcp",
            })
            return blocked
        finally:
            await reg.close_all()

    monkeypatch.delenv(ALLOWED_PRIVATE_TARGETS_ENV, raising=False)
    blocked = _run(scenario)
    assert blocked["detail"][0]["loc"] == ["url"]
    assert "不允许访问" in blocked["detail"][0]["msg"]


def test_stdio_requires_allowlist(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, body = await _request("POST", "/api/v1/mcp/servers", _stdio_payload())
            return body
        finally:
            await reg.close_all()

    monkeypatch.delenv(STDIO_ALLOWLIST_ENV, raising=False)
    body = _run(scenario)
    assert body["detail"][0]["loc"] == ["command"]
    assert STDIO_ALLOWLIST_ENV in body["detail"][0]["msg"]


def test_stdio_command_outside_allowlist_is_rejected(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, body = await _request("POST", "/api/v1/mcp/servers", {
                **_stdio_payload("evil"),
                "command": "cmd.exe",
                "args": ["/c", "calc.exe"],
            })
            return body
        finally:
            await reg.close_all()

    body = _run(scenario)
    assert "白名单" in body["detail"][0]["msg"]


def test_plaintext_token_is_rejected_without_echo(admin_env, monkeypatch):
    """把令牌直接写进 auth 必须 422，且响应里不能出现令牌原文。"""
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, body = await _request("POST", "/api/v1/mcp/servers", {
                "name": "remote", "transport": "http",
                "url": "https://mcp.example.com/mcp",
                "auth": {"type": "bearer", "token": "sk-live-DO-NOT-ECHO"},
            })
            return body
        finally:
            await reg.close_all()

    body = _run(scenario)
    assert body["detail"][0]["loc"] == ["auth"]
    assert "sk-live-DO-NOT-ECHO" not in json.dumps(body, ensure_ascii=False)


# --------------------------------------------------------------------------
# 远程 HTTP：真实请求头 / Bearer 认证
# --------------------------------------------------------------------------

def test_http_connect_sends_bearer_and_leaks_nothing(admin_env, http_server, monkeypatch):
    monkeypatch.setenv("MCP_TOKEN_ADMIN_TEST", "s3cret-token-value")

    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            code, created = await _request("POST", "/api/v1/mcp/servers", _http_payload(
                http_server,
                auth={"type": "bearer", "token_env": "MCP_TOKEN_ADMIN_TEST"},
                headers_env={"X-Request-Id": "MCP_TOKEN_ADMIN_TEST"},
            ))
            connect_code, connect = await _request(
                "POST", "/api/v1/mcp/servers/remote/connect")
            _, listed = await _request("GET", "/api/v1/mcp/servers")
            tools_code, tools = await _request(
                "GET", "/api/v1/mcp/servers/remote/tools")
            return code, created, connect_code, connect, listed, tools_code, tools
        finally:
            await reg.close_all()

    code, created, connect_code, connect, listed, tools_code, tools = _run(scenario)

    assert code == 201
    assert created["transport"] == "http"
    assert created["auth_type"] == "bearer"
    assert connect_code == 200 and connect["status"] == "connected"
    assert tools_code == 200 and tools["items"][0]["name"] == "ping"

    # 真实 Server 收到了 Bearer 令牌与自定义头
    init = [item for item in http_server.seen if item["method"] == "initialize"][0]
    assert init["authorization"] == "Bearer s3cret-token-value"
    # 协商后的协议版本被后续请求带上
    listed_calls = [item for item in http_server.seen if item["method"] == "tools/list"]
    assert listed_calls and listed_calls[0]["protocol"] == "2025-03-26"

    # 令牌值不能出现在任何管理接口响应里
    dumped = json.dumps([created, listed, tools], ensure_ascii=False)
    assert "s3cret-token-value" not in dumped
    assert "MCP_TOKEN_ADMIN_TEST" not in dumped


def test_missing_token_env_fails_connect_with_clear_error(admin_env, http_server, monkeypatch):
    monkeypatch.delenv("MCP_TOKEN_MISSING", raising=False)

    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            await _request("POST", "/api/v1/mcp/servers", _http_payload(
                http_server, auth={"type": "bearer", "token_env": "MCP_TOKEN_MISSING"}))
            return await _request("POST", "/api/v1/mcp/servers/remote/connect")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 200
    assert body["status"] == "error"
    # 只回显类型映射后的人话，不回显变量名或令牌
    assert "凭据" in body["message"]
    assert "MCP_TOKEN_MISSING" not in json.dumps(body, ensure_ascii=False)


def test_disabled_server_is_not_connected(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            _, created = await _request(
                "POST", "/api/v1/mcp/servers", _stdio_payload(enabled=False))
            _, connect = await _request("POST", "/api/v1/mcp/servers/local-fs/connect")
            tools_code, tools = await _request(
                "GET", "/api/v1/mcp/servers/local-fs/tools")
            return created, connect, tools_code, tools
        finally:
            await reg.close_all()

    created, connect, tools_code, tools = _run(scenario)
    assert created["enabled"] is False
    assert created["status"] == "disconnected"
    assert connect["status"] == "disconnected"
    assert "禁用" in connect["message"]
    assert tools_code == 409


# --------------------------------------------------------------------------
# 删除的边界
# --------------------------------------------------------------------------

def test_env_configured_server_cannot_be_deleted(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        reg.register(McpServerConfig(
            name="ops-fs", transport=McpTransportType.HTTP,
            url="https://ops.example.com/mcp",
        ), source="env")
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _request("DELETE", "/api/v1/mcp/servers/ops-fs")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 403
    assert "MCP_SERVERS_JSON" in body["detail"]


def test_delete_unknown_server_404(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            return await _request("DELETE", "/api/v1/mcp/servers/ghost")
        finally:
            await reg.close_all()

    code, body = _run(scenario)
    assert code == 404


def test_delete_refuses_while_request_in_flight(admin_env, monkeypatch):
    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            await _request("POST", "/api/v1/mcp/servers", _stdio_payload())
            await _request("POST", "/api/v1/mcp/servers/local-fs/connect")
            client = reg.client("local-fs")
            assert client is not None
            client._in_flight = 1  # 模拟正在执行的 tools/call
            busy_code, busy_body = await _request(
                "DELETE", "/api/v1/mcp/servers/local-fs")
            client._in_flight = 0
            ok_code, _ = await _request("DELETE", "/api/v1/mcp/servers/local-fs")
            return busy_code, busy_body, ok_code
        finally:
            await reg.close_all()

    busy_code, busy_body, ok_code = _run(scenario)
    assert busy_code == 409
    assert "未完成" in busy_body["detail"]
    assert ok_code == 204


# --------------------------------------------------------------------------
# 启动期合并：env 优先，文件配置默认不信任
# --------------------------------------------------------------------------

def test_bootstrap_merges_file_configs_and_env_wins(admin_env, monkeypatch):
    import asyncio as _asyncio

    from app.mcp.config_store import get_store

    _asyncio.run(get_store().add({
        "name": "file-only", "transport": "http",
        "url": "https://file.example.com/mcp",
    }))
    _asyncio.run(get_store().add({
        "name": "shared", "transport": "http",
        "url": "https://file.example.com/shared",
    }))
    monkeypatch.setenv("MCP_SERVERS_JSON", json.dumps([{
        "name": "shared", "transport": "http",
        "url": "https://env.example.com/shared",
    }]))

    reg = McpRegistry()
    register_mcp_servers(reg)

    assert set(reg.names()) == {"file-only", "shared"}
    assert reg.source("file-only") == "file"
    assert reg.source("shared") == "env"
    assert reg.config("shared").url == "https://env.example.com/shared"
    # 文件来源永远拿不到信任：默认策略是"全部需要确认"
    assert reg.policy("file-only").trusted is False


def test_invalid_config_is_visible_and_deletable(admin_env, monkeypatch):
    """文件里写坏的配置不能被静默丢掉：列表要显示「配置无效」，且能删除。"""
    import asyncio as _asyncio

    from app.mcp.config_store import get_store

    _asyncio.run(get_store().add({
        "name": "broken-remote",
        "transport": "http",
        # 缺 url -> 校验失败
        "description": "坏配置",
    }))

    async def scenario():
        reg = McpRegistry()
        monkeypatch.setattr(registry_module, "registry", reg)
        try:
            list_code, listed = await _request("GET", "/api/v1/mcp/servers")
            detail_code, detail = await _request("GET", "/api/v1/mcp/servers/broken-remote")
            connect_code, connect = await _request(
                "POST", "/api/v1/mcp/servers/broken-remote/connect")
            delete_code, _ = await _request(
                "DELETE", "/api/v1/mcp/servers/broken-remote")
            after_code, after = await _request("GET", "/api/v1/mcp/servers")
            return (list_code, listed, detail_code, detail,
                    connect_code, connect, delete_code, after_code, after)
        finally:
            await reg.close_all()

    (list_code, listed, detail_code, detail,
     connect_code, connect, delete_code, after_code, after) = _run(scenario)

    assert list_code == 200
    item = listed["items"][0]
    assert item["name"] == "broken-remote"
    assert item["status"] == "invalid"
    assert item["source"] == "file"
    assert item["enabled"] is False
    assert "配置无效" in item["error"]
    # 只给原因，不回显原始字段
    assert "command" not in item or item["command"] is None

    assert detail_code == 200 and detail["status"] == "invalid"

    assert connect_code == 409
    assert "配置无效" in connect["detail"]

    assert delete_code == 204
    assert after_code == 200 and after["items"] == []
