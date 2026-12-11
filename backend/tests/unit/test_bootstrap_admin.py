"""初始管理员命令的核心逻辑测试。"""

from __future__ import annotations

import asyncio

import pytest

from scripts.bootstrap_admin import parse_env_admin_ids, promote_user


class FakeUser:
    def __init__(self, user_id, username="user", is_admin=False, is_active=True):
        self.id = user_id
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active


class FakeSession:
    def __init__(self, users):
        self.users = {user.id: user for user in users}
        self.commits = 0

    async def get(self, model, pk):
        return self.users.get(pk)

    async def commit(self):
        self.commits += 1


def _run(coro):
    return asyncio.run(coro)


def test_promote_existing_user():
    user = FakeUser(7, "admin_candidate")
    session = FakeSession([user])
    status, result = _run(promote_user(session, 7))
    assert status == "promoted"
    assert result.is_admin is True
    assert session.commits == 1


def test_promote_is_idempotent():
    user = FakeUser(7, "already", is_admin=True)
    session = FakeSession([user])
    status, _ = _run(promote_user(session, 7))
    assert status == "already_admin"
    assert session.commits == 0


def test_promote_missing_user_fails_safely():
    status, user = _run(promote_user(FakeSession([]), 999))
    assert status == "not_found"
    assert user is None


def test_promote_inactive_user_is_rejected():
    session = FakeSession([FakeUser(7, "gone", is_active=False)])
    status, _ = _run(promote_user(session, 7))
    assert status == "inactive"
    assert session.commits == 0


@pytest.mark.parametrize("raw, expected", [
    (None, []),
    ("", []),
    ("7", [7]),
    ("7,8", [7, 8]),
    ("7,7", [7]),
    ("7abc", []),
    ("-1", []),
    ("0", []),
    ("7,,8", []),
])
def test_parse_env_admin_ids_is_strict(raw, expected):
    assert parse_env_admin_ids(raw) == expected
