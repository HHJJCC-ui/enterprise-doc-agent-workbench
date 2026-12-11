"""管理员中心路由的 HTTP 契约与错误映射。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from app.api.dependencies import get_admin_service, get_current_user
from app.main import app
from app.services.admin_service import AdminOperationError


def _user(user_id=1, *, is_admin=True, is_active=True):
    return SimpleNamespace(
        id=user_id, username=f"user{user_id}",
        is_admin=is_admin, is_active=is_active,
        created_at=datetime(2026, 12, 8, 10, 0, 0),
    )


class FakeService:
    def __init__(self):
        self.users = [_user(1), _user(2, is_admin=False), _user(3, is_active=False)]
        self.error = None

    async def list_users(self, page, page_size):
        return self.users, len(self.users), {
            "total": 3, "active": 2, "admins": 1, "inactive": 1,
        }

    async def set_admin(self, actor, target_id, is_admin):
        if self.error:
            raise self.error
        target = next((u for u in self.users if u.id == target_id), None)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        target.is_admin = is_admin
        return target

    async def delete_user(self, actor, target_id):
        if self.error:
            raise self.error
        target = next((u for u in self.users if u.id == target_id), None)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        target.is_active = False
        return target

    async def restore_user(self, actor, target_id):
        if self.error:
            raise self.error
        target = next((u for u in self.users if u.id == target_id), None)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        if target.is_active:
            raise AdminOperationError(409, "用户已处于正常状态，无需恢复")
        target.is_active = True
        return target

    async def deletion_preview(self, target_id):
        target = next((u for u in self.users if u.id == target_id), None)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        return {
            "user_id": target.id, "username": target.username,
            "is_active": target.is_active, "is_admin": target.is_admin,
            "counts": {
                "documents": 1, "conversations": 1, "agent_requests": 0,
                "thread_execution": 0, "checkpoints": 2,
                "vectors": None, "files": 1, "redis_keys": 0,
            },
            "has_pending_task": False,
        }

    async def permanent_delete_user(self, actor, target_id):
        if self.error:
            raise self.error
        target = next((u for u in self.users if u.id == target_id), None)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        return SimpleNamespace(
            id=99, user_id=target.id, username=target.username,
            status="completed", stage="done", attempts=1,
        )


@pytest.fixture(autouse=True)
def _clean():
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()


async def _request(method, path, body=None, user=None, service=None):
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    if service is not None:
        app.dependency_overrides[get_admin_service] = lambda: service
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        if body is not None:
            response = await client.request(method, path, json=body)
        else:
            response = await client.request(method, path)
        return response.status_code, (response.json() if response.content else None)


def _run(coro):
    return asyncio.run(coro)


def test_admin_users_requires_login():
    code, _ = _run(_request("GET", "/api/v1/admin/users"))
    assert code == 401


def test_normal_user_gets_403():
    code, body = _run(_request("GET", "/api/v1/admin/users", user=_user(2, is_admin=False)))
    assert code == 403
    assert body["detail"] == "需要管理员权限"


def test_admin_can_list_users_without_password_hash():
    code, body = _run(_request("GET", "/api/v1/admin/users",
                               user=_user(), service=FakeService()))
    assert code == 200
    assert body["total"] == 3
    assert body["summary"]["admins"] == 1
    assert "password_hash" not in str(body)


def test_grant_admin_success():
    service = FakeService()
    code, body = _run(_request("PATCH", "/api/v1/admin/users/2/admin",
                               {"is_admin": True}, user=_user(), service=service))
    assert code == 200
    assert body["is_admin"] is True


def test_missing_user_maps_404():
    code, body = _run(_request("PATCH", "/api/v1/admin/users/999/admin",
                               {"is_admin": True}, user=_user(), service=FakeService()))
    assert code == 404
    assert body["detail"] == "用户不存在"


@pytest.mark.parametrize("status_code, detail", [
    (409, "系统必须至少保留一个有效管理员"),
    (400, "不能撤销自己的管理员权限"),
])
def test_business_error_maps_to_http(status_code, detail):
    service = FakeService()
    service.error = AdminOperationError(status_code, detail)
    code, body = _run(_request("PATCH", "/api/v1/admin/users/2/admin",
                               {"is_admin": False}, user=_user(), service=service))
    assert code == status_code
    assert body["detail"] == detail


def test_delete_user_success():
    service = FakeService()
    code, body = _run(_request("DELETE", "/api/v1/admin/users/2",
                               user=_user(), service=service))
    assert code == 200
    assert body["is_active"] is False


def test_delete_already_inactive_maps_409():
    service = FakeService()
    service.error = AdminOperationError(409, "用户已停用")
    code, body = _run(_request("DELETE", "/api/v1/admin/users/3",
                               user=_user(), service=service))
    assert code == 409
    assert body["detail"] == "用户已停用"


def test_restore_route_success():
    code, body = _run(_request("POST", "/api/v1/admin/users/3/restore",
                               user=_user(), service=FakeService()))
    assert code == 200
    assert body["is_active"] is True
    assert body["is_admin"] is True  # 恢复不修改原有管理员权限


def test_restore_route_requires_admin():
    code, _ = _run(_request("POST", "/api/v1/admin/users/3/restore",
                            user=_user(2, is_admin=False)))
    assert code == 403


def test_restore_route_reactive_user_409():
    service = FakeService()
    service.error = AdminOperationError(409, "用户已处于正常状态，无需恢复")
    code, body = _run(_request("POST", "/api/v1/admin/users/2/restore",
                               user=_user(), service=service))
    assert code == 409
    assert body["detail"] == "用户已处于正常状态，无需恢复"


def test_deletion_preview_route_returns_counts():
    code, body = _run(_request("GET", "/api/v1/admin/users/2/deletion-preview",
                               user=_user(), service=FakeService()))
    assert code == 200
    assert body["counts"]["documents"] == 1
    assert body["counts"]["vectors"] is None


def test_deletion_preview_missing_user_404():
    code, _ = _run(_request("GET", "/api/v1/admin/users/999/deletion-preview",
                            user=_user(), service=FakeService()))
    assert code == 404


def test_permanent_delete_route_success():
    code, body = _run(_request("DELETE", "/api/v1/admin/users/2/permanent",
                               user=_user(), service=FakeService()))
    assert code == 200
    assert body["status"] == "completed"
    assert body["user_id"] == 2
    assert "password_hash" not in str(body)


def test_permanent_delete_route_requires_admin():
    code, _ = _run(_request("DELETE", "/api/v1/admin/users/2/permanent",
                            user=_user(2, is_admin=False)))
    assert code == 403


def test_permanent_delete_route_maps_500():
    service = FakeService()
    service.error = AdminOperationError(500, "外部资源清理未完成；已记录失败状态，可重试")
    code, body = _run(_request("DELETE", "/api/v1/admin/users/2/permanent",
                               user=_user(), service=service))
    assert code == 500
    assert "可重试" in body["detail"]
