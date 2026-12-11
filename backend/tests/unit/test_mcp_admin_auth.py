"""数据库管理员权限边界测试。

🔴 权限来自 fake User 的 is_admin / is_active 字段；
   旧的 MCP_ADMIN_USER_IDS 环境变量已不再参与判断。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.api.dependencies import get_current_user, require_admin
from app.main import app
from app.mcp.bootstrap import SKILL_ROOT_ENV
from app.mcp.config_store import MCP_SERVERS_FILE_ENV
from app.mcp.stdio_policy import STDIO_ALLOWLIST_ENV

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"
SKILL_TEXT = "---\nname: auth-skill\ndescription: 权限测试技能\n---\n正文\n"

MANAGEMENT_CALLS = [
    ("GET", "/api/v1/mcp/servers", None),
    ("POST", "/api/v1/mcp/servers", {
        "name": "auth-created", "transport": "stdio",
        "command": sys.executable,
        "args": [str(FAKE_SERVER), "--mode", "ok"],
    }),
    ("GET", "/api/v1/mcp/servers/ghost", None),
    ("POST", "/api/v1/mcp/servers/ghost/connect", None),
    ("POST", "/api/v1/mcp/servers/ghost/disconnect", None),
    ("POST", "/api/v1/mcp/servers/ghost/test", None),
    ("GET", "/api/v1/mcp/servers/ghost/tools", None),
    ("DELETE", "/api/v1/mcp/servers/ghost", None),
    ("DELETE", "/api/v1/skills/auth-skill", None),
]


def _user(user_id=7, *, is_admin=False, is_active=True):
    return SimpleNamespace(
        id=user_id, username=f"user{user_id}",
        is_admin=is_admin, is_active=is_active,
    )


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(MCP_SERVERS_FILE_ENV, str(tmp_path / "mcp_servers.json"))
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setenv(SKILL_ROOT_ENV, str(root))
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV, f'"{sys.executable}" "{FAKE_SERVER}"')
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    app.dependency_overrides.clear()
    yield root
    app.dependency_overrides.clear()


async def _request(method: str, path: str, body=None, files=None):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        if files is not None:
            response = await client.request(method, path, files=files)
        elif body is not None:
            response = await client.request(method, path, json=body)
        else:
            response = await client.request(method, path)
        return response.status_code, (response.json() if response.content else None)


def _run(user, scenario):
    app.dependency_overrides.clear()
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda u=user: u
    try:
        return asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()


def _upload_skill():
    return _request("POST", "/api/v1/skills", files={
        "file": ("SKILL.md", SKILL_TEXT.encode("utf-8"), "text/markdown")
    })


def test_unauthenticated_request_is_401():
    code, body = _run(None, lambda: _request("GET", "/api/v1/mcp/servers"))
    assert code == 401
    assert "未认证" in (body or {}).get("detail", "")


@pytest.mark.parametrize("method, path, body", MANAGEMENT_CALLS)
def test_normal_user_cannot_call_management_endpoints(method, path, body):
    code, payload = _run(_user(8), lambda m=method, p=path, b=body: _request(m, p, b))
    assert code == 403, (method, path, payload)
    assert payload["detail"] == "需要管理员权限"


def test_inactive_admin_is_rejected():
    code, _ = _run(_user(7, is_admin=True, is_active=False),
                   lambda: _request("GET", "/api/v1/mcp/servers"))
    assert code == 401


def test_old_env_whitelist_no_longer_grants_access(monkeypatch):
    monkeypatch.setenv("MCP_ADMIN_USER_IDS", "7")
    code, _ = _run(_user(7, is_admin=False),
                   lambda: _request("GET", "/api/v1/mcp/servers"))
    assert code == 403


def test_database_admin_works_without_env(monkeypatch):
    monkeypatch.delenv("MCP_ADMIN_USER_IDS", raising=False)
    code, _ = _run(_user(7, is_admin=True),
                   lambda: _request("GET", "/api/v1/mcp/servers"))
    assert code == 200


def test_admin_can_call_management_endpoints():
    code, body = _run(_user(7, is_admin=True),
                      lambda: _request("GET", "/api/v1/mcp/servers"))
    assert code == 200 and body["items"] == []

    code, created = _run(_user(7, is_admin=True),
                         lambda: _request("POST", "/api/v1/mcp/servers", MANAGEMENT_CALLS[1][2]))
    assert code == 201 and created["name"] == "auth-created"

    code, _ = _run(_user(7, is_admin=True),
                   lambda: _request("DELETE", "/api/v1/mcp/servers/auth-created"))
    assert code == 204


def test_normal_user_cannot_upload_or_delete_skill():
    code, _ = _run(_user(8), _upload_skill)
    assert code == 403
    code, _ = _run(_user(8), lambda: _request("DELETE", "/api/v1/skills/auth-skill"))
    assert code == 403


def test_admin_can_upload_and_delete_skill(_isolated):
    code, created = _run(_user(7, is_admin=True), _upload_skill)
    assert code == 201
    assert created["name"] == "auth-skill"
    assert (_isolated / "auth-skill" / "SKILL.md").is_file()

    code, _ = _run(_user(7, is_admin=True),
                   lambda: _request("DELETE", "/api/v1/skills/auth-skill"))
    assert code == 204


def test_normal_skill_read_and_loader_are_not_restricted(_isolated):
    code, _ = _run(_user(7, is_admin=True), _upload_skill)
    assert code == 201

    code, listed = _run(_user(8), lambda: _request("GET", "/api/v1/skills"))
    assert code == 200
    assert [item["name"] for item in listed["items"]] == ["auth-skill"]

    from app.mcp.bootstrap import get_skill_loader

    loaded = get_skill_loader().load_one("auth-skill")
    assert loaded.valid and loaded.value.metadata.name == "auth-skill"


def test_permissions_endpoint_reflects_database_flag():
    normal_code, normal = _run(_user(8), lambda: _request("GET", "/api/v1/mcp/permissions"))
    assert normal_code == 200 and normal["can_manage"] is False

    admin_code, admin = _run(_user(7, is_admin=True),
                             lambda: _request("GET", "/api/v1/mcp/permissions"))
    assert admin_code == 200 and admin["can_manage"] is True
    assert set(admin) == {"can_manage"}


def _all_api_routes():
    routes = []
    for item in app.routes:
        routes.append(item)
        original = getattr(item, "original_router", None)
        if original is not None:
            routes.extend(getattr(original, "routes", []))
    return routes


def test_agent_chat_routes_do_not_depend_on_admin():
    for path in ("/chat/agent", "/chat/stream"):
        route = next(r for r in _all_api_routes() if getattr(r, "path", None) == path)
        dependencies = [dep.call for dep in route.dependant.dependencies]
        assert require_admin not in dependencies
