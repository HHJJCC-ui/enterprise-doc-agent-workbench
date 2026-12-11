"""注册默认权限、登录与 JWT 的 is_active 边界。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from app.api.dependencies import get_current_user
from app.core.security import create_access_token
from app.schemas.user import UserCreate, UserRead
from app.services.auth_service import AuthService


class FakeRepo:
    def __init__(self, users=None):
        self.users = list(users or [])
        self.added = []
        self.commits = 0

    async def username_exists(self, username):
        return any(user.username == username for user in self.users)

    async def add(self, user):
        self.added.append(user)
        self.users.append(user)
        return user

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def get_by_username(self, username):
        return next((user for user in self.users if user.username == username), None)

    async def get(self, user_id):
        return next((user for user in self.users if user.id == user_id), None)


def _run(coro):
    return asyncio.run(coro)


def test_registration_defaults_to_normal_active_user():
    repo = FakeRepo()
    service = AuthService(repo)
    user = _run(service.register(UserCreate(username="normal_user", password="Passw0rd!2026")))
    assert user.is_admin is False
    assert user.is_active is True
    assert repo.commits == 1


@pytest.mark.parametrize("extra", [{"is_admin": True}, {"is_active": False}])
def test_register_schema_rejects_privilege_fields(extra):
    with pytest.raises(ValidationError):
        UserCreate(username="normal_user", password="Passw0rd!2026", **extra)


def test_login_rejects_inactive_user():
    user = SimpleNamespace(
        id=1, username="gone", password_hash="unused",
        is_admin=False, is_active=False,
    )
    repo = FakeRepo([user])
    service = AuthService(repo)
    # 密码校验会失败，不如直接构造可验证的哈希；这里重点验证 active 分支
    from app.core.security import hash_password
    user.password_hash = hash_password("Passw0rd!2026")

    token = _run(service.login(SimpleNamespace(username="gone", password="Passw0rd!2026")))
    assert token is None


def test_login_allows_active_user():
    from app.core.security import hash_password

    user = SimpleNamespace(
        id=1, username="ok", password_hash=hash_password("Passw0rd!2026"),
        is_admin=False, is_active=True,
    )
    repo = FakeRepo([user])
    token = _run(AuthService(repo).login(
        SimpleNamespace(username="ok", password="Passw0rd!2026")))
    assert token is not None and token.access_token


def test_old_jwt_is_rejected_after_user_becomes_inactive():
    user = SimpleNamespace(id=7, username="gone", is_admin=True, is_active=False)
    repo = FakeRepo([user])
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=create_access_token(7))

    with pytest.raises(HTTPException) as exc:
        _run(get_current_user(credentials, repo))
    assert exc.value.status_code == 401


def test_active_user_jwt_still_works():
    user = SimpleNamespace(id=7, username="ok", is_admin=True, is_active=True)
    repo = FakeRepo([user])
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=create_access_token(7))

    result = _run(get_current_user(credentials, repo))
    assert result.id == 7


def test_user_read_exposes_admin_and_active_flags():
    read = UserRead.model_validate(SimpleNamespace(
        id=7, username="admin", is_admin=True, is_active=True,
        created_at="2026-12-08T00:00:00",
    ))
    assert read.is_admin is True
    assert read.is_active is True
    assert "password_hash" not in read.model_dump()
