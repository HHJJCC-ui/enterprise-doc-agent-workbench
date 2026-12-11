"""第五阶段 HIGH-2：user_deletions 缺表/连接不可用的统一 503。"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_service import AdminOperationError, AdminService
from app.services.deletion_schema import DeletionSchemaNotReady, ensure_schema_ready


class _User:
    def __init__(self, uid, *, admin=False, active=True):
        self.id = uid
        self.username = f"u{uid}"
        self.is_admin = admin
        self.is_active = active


class _Repo:
    def __init__(self, users, db):
        self.users = {u.id: u for u in users}
        self.db = db

    async def lock_all_users(self):
        pass

    async def get_for_update(self, uid):
        return self.users.get(uid)

    async def get(self, uid):
        return self.users.get(uid)

    async def update(self, obj, **fields):
        for k, v in fields.items():
            setattr(obj, k, v)
        return obj

    async def count_active_admins(self):
        return sum(1 for u in self.users.values() if u.is_admin and u.is_active)

    async def commit(self):
        pass

    async def rollback(self):
        pass


class _DeletionRepo:
    def __init__(self, exc=None):
        self.exc = exc

    async def has_active(self, uid):
        if self.exc is not None:
            raise self.exc
        return False

    async def has_active_for_update(self, uid):
        # 🔴 DEL-04：锁内判定必须走锁定读；缺表 / 连接异常语义保持一致。
        if self.exc is not None:
            raise self.exc
        return False


class _DB:
    def __init__(self, exc=None):
        self.exc = exc

    async def execute(self, *args, **kwargs):
        if self.exc is not None:
            raise self.exc
        return None


def _missing_table():
    return ProgrammingError(
        "SELECT 1 FROM user_deletions LIMIT 1", {},
        Exception(1146, "Table 'ai_project.user_deletions' doesn't exist"),
    )


def _conn_lost():
    return OperationalError("SELECT 1", {}, Exception(2013, "Lost connection to MySQL server"))


def _other_db_error():
    return ProgrammingError("SELECT 1", {}, Exception(1064, "You have an error in your SQL syntax"))


def _service(db_exc=None, has_active_exc=None):
    actor = _User(1, admin=True)
    target = _User(2)
    repo = _Repo([actor, target], _DB(db_exc))
    deletion_repo = _DeletionRepo(has_active_exc)
    svc = AdminService(repo, deletion_service=None, deletion_repo=deletion_repo)
    return svc, actor, target, repo, deletion_repo


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("exc", [_missing_table(), _conn_lost()])
def test_admin_actions_return_503_on_missing_table_or_connection(exc):
    async def scenario():
        svc, actor, target, repo, _ = _service(db_exc=exc)
        calls = (
            lambda: svc.set_admin(actor, target.id, True),
            lambda: svc.delete_user(actor, target.id),
            lambda: svc.restore_user(actor, target.id),
        )
        for make in calls:
            with pytest.raises(AdminOperationError) as e:
                await make()
            assert e.value.status_code == 503
            assert "迁移" in e.value.detail or "暂不可用" in e.value.detail

    _run(scenario())


def test_other_db_error_is_not_misclassified():
    async def scenario():
        svc, actor, target, _, _ = _service(db_exc=_other_db_error())
        with pytest.raises(ProgrammingError):
            await svc.set_admin(actor, target.id, True)

    _run(scenario())


def test_has_active_missing_table_maps_503():
    async def scenario():
        svc, actor, target, _, _ = _service(db_exc=None, has_active_exc=_missing_table())
        with pytest.raises(AdminOperationError) as e:
            await svc.set_admin(actor, target.id, True)
        assert e.value.status_code == 503

    _run(scenario())


def test_schema_ready_allows_normal_business():
    async def scenario():
        svc, actor, target, repo, _ = _service(db_exc=None)
        user = await svc.set_admin(actor, target.id, True)
        assert user.is_admin is True

    _run(scenario())


def test_preview_returns_503_when_table_missing():
    async def scenario():
        actor = _User(1, admin=True)
        repo = _Repo([actor], _DB(_missing_table()))
        svc = AccountDeletionService(repo, _DeletionRepo(), object())
        with pytest.raises(AdminOperationError) as e:
            await svc.preview(2)
        assert e.value.status_code == 503

    _run(scenario())


def test_permanent_delete_start_returns_503_when_table_missing():
    async def scenario():
        actor = _User(1, admin=True)
        repo = _Repo([actor, _User(2)], _DB(_missing_table()))
        svc = AccountDeletionService(repo, _DeletionRepo(), object())
        with pytest.raises(AdminOperationError) as e:
            await svc.start(actor, 2)
        assert e.value.status_code == 503

    _run(scenario())


def test_ensure_schema_ready_is_noop_for_fake_db():
    async def scenario():
        await ensure_schema_ready(None)  # 单元测试 Fake 不连真实库
        assert True

    _run(scenario())
