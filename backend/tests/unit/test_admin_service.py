"""管理员中心业务逻辑：权限授予/撤销、逻辑删除、最后一个管理员保护。

这里用内存 fake repository 验证业务分支；MySQL 行锁并发行为由
`tests/integration/test_admin_concurrency.py` 在隔离测试库验证。
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.admin_service import AdminOperationError, AdminService


class FakeUser:
    def __init__(self, user_id, username, is_admin=False, is_active=True):
        self.id = user_id
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active


class FakeRepo:
    def __init__(self, users):
        self.users = {user.id: user for user in users}
        self.commits = 0
        self.rollbacks = 0
        self.lock_calls = 0

    async def lock_all_users(self):
        self.lock_calls += 1

    async def get_for_update(self, user_id):
        return self.users.get(user_id)

    async def update(self, obj, **fields):
        for key, value in fields.items():
            setattr(obj, key, value)
        return obj

    async def count_active_admins(self):
        return sum(1 for user in self.users.values() if user.is_admin and user.is_active)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def list_page(self, offset, limit):
        users = list(self.users.values())
        return users[offset: offset + limit], len(users)

    async def admin_summary(self):
        return {
            "total": len(self.users),
            "active": sum(1 for user in self.users.values() if user.is_active),
            "admins": sum(1 for user in self.users.values() if user.is_admin and user.is_active),
            "inactive": sum(1 for user in self.users.values() if not user.is_active),
        }


class FakeDeletionRepo:
    """CRITICAL-2：AdminService 依赖删除任务仓库做互斥检查；
    本文件聚焦权限/停用分支，统一注入“无未完成任务”的 fake。"""

    async def has_active(self, user_id):
        return False

    async def has_active_for_update(self, user_id):
        # 🔴 DEL-04：锁内判定必须走锁定读。
        return False


def _service(users):
    repo = FakeRepo(users)
    return AdminService(repo, deletion_repo=FakeDeletionRepo()), repo


def _run(coro):
    return asyncio.run(coro)


def test_grant_admin_to_normal_user():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "user")
    service, repo = _service([actor, target])

    result = _run(service.set_admin(actor, 2, True))
    assert result.is_admin is True
    assert repo.lock_calls == 1
    assert repo.commits == 1
    assert repo.rollbacks == 0


def test_revoke_admin_when_another_admin_remains():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "other", is_admin=True)
    service, repo = _service([actor, target])

    result = _run(service.set_admin(actor, 2, False))
    assert result.is_admin is False
    assert repo.commits == 1


def test_cannot_revoke_last_admin():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "other", is_admin=True)
    service, repo = _service([actor, target])
    async def only_one_admin():
        return 1
    repo.count_active_admins = only_one_admin

    with pytest.raises(AdminOperationError) as exc:
        _run(service.set_admin(actor, 2, False))
    assert exc.value.status_code == 409
    assert repo.rollbacks == 1


def test_cannot_revoke_self():
    actor = FakeUser(1, "admin", is_admin=True)
    other = FakeUser(2, "other", is_admin=True)
    service, _ = _service([actor, other])

    with pytest.raises(AdminOperationError) as exc:
        _run(service.set_admin(actor, 1, False))
    assert exc.value.status_code == 400


def test_grant_to_inactive_user_is_rejected():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "gone", is_active=False)
    service, _ = _service([actor, target])

    with pytest.raises(AdminOperationError) as exc:
        _run(service.set_admin(actor, 2, True))
    assert exc.value.status_code == 409


def test_delete_normal_user_keeps_row():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "user")
    service, repo = _service([actor, target])

    result = _run(service.delete_user(actor, 2))
    assert result.is_active is False
    assert 2 in repo.users  # 逻辑删除，不物理删除
    assert repo.commits == 1


def test_cannot_delete_self():
    actor = FakeUser(1, "admin", is_admin=True)
    service, _ = _service([actor])

    with pytest.raises(AdminOperationError) as exc:
        _run(service.delete_user(actor, 1))
    assert exc.value.status_code == 400


def test_cannot_delete_last_admin():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "other", is_admin=True)
    service, repo = _service([actor, target])
    async def only_one_admin():
        return 1
    repo.count_active_admins = only_one_admin

    with pytest.raises(AdminOperationError) as exc:
        _run(service.delete_user(actor, 2))
    assert exc.value.status_code == 409


def test_delete_other_admin_when_one_remains():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "other", is_admin=True)
    service, repo = _service([actor, target])

    result = _run(service.delete_user(actor, 2))
    assert result.is_active is False
    assert sum(1 for user in repo.users.values() if user.is_admin and user.is_active) == 1


def test_repeated_delete_returns_business_error():
    actor = FakeUser(1, "admin", is_admin=True)
    target = FakeUser(2, "gone", is_active=False)
    service, _ = _service([actor, target])

    with pytest.raises(AdminOperationError) as exc:
        _run(service.delete_user(actor, 2))
    assert exc.value.status_code == 409


def test_missing_user_returns_404():
    actor = FakeUser(1, "admin", is_admin=True)
    service, _ = _service([actor])

    with pytest.raises(AdminOperationError) as exc:
        _run(service.set_admin(actor, 999, True))
    assert exc.value.status_code == 404


def test_list_users_and_summary():
    actor = FakeUser(1, "admin", is_admin=True)
    normal = FakeUser(2, "user")
    gone = FakeUser(3, "gone", is_active=False)
    service, _ = _service([actor, normal, gone])

    users, total, summary = _run(service.list_users(1, 20))
    assert total == 3
    assert {user.username for user in users} == {"admin", "user", "gone"}
    assert summary == {"total": 3, "active": 2, "admins": 1, "inactive": 1}
