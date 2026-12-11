"""P2/P3 清账：本轮实际修复项的回归测试。

本轮修复（全部为「安全保护被绕过 / 跨用户探测」类）：
  - DEL-04（P2）：`_reject_if_deletion_pending` 用普通 SELECT 读快照，
    并发删除 start() 提交后仍看不到任务 → CRITICAL-2 被绕过。
  - AGT-03 / AUTH-06（P2）：`/chat/confirm` 无 thread_id 归属校验，
    可用他人 thread_id 探测「该会话是否有挂起确认」。
  - AUTH-05（P3）：注册接口的用户名枚举（时间差 + 无频率限制）。
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes.stream import chat_confirm
from app.core import login_rate_limit as lrl
from app.core.config import settings
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.services.admin_service import AdminService


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    lrl._MEMORY_COUNTS.clear()
    lrl._MEMORY_COOLDOWNS.clear()
    yield
    lrl._MEMORY_COUNTS.clear()
    lrl._MEMORY_COOLDOWNS.clear()


# ---------------------------------------------------------------------------
# DEL-04：锁内判定必须走锁定读
# ---------------------------------------------------------------------------

class _RecordingSession:
    def __init__(self, scalar=None):
        self.statements = []
        self._scalar = scalar

    async def execute(self, stmt):
        self.statements.append(stmt)

        class _Result:
            def __init__(self, value):
                self._value = value

            def scalar_one_or_none(self):
                return self._value

        return _Result(self._scalar)


def test_has_active_for_update_emits_for_update():
    async def scenario():
        session = _RecordingSession(scalar=1)
        repo = UserDeletionRepository(session)
        assert await repo.has_active_for_update(7) is True
        sql = str(session.statements[-1]).upper()
        assert "FOR UPDATE" in sql
    _run(scenario())


def test_has_active_for_update_returns_false_without_task():
    async def scenario():
        session = _RecordingSession(scalar=None)
        repo = UserDeletionRepository(session)
        assert await repo.has_active_for_update(7) is False
    _run(scenario())


def test_legacy_has_active_does_not_lock():
    """保留旧方法（只读路径用），但它不带 FOR UPDATE —— 锁内不得再调用它。"""
    async def scenario():
        session = _RecordingSession(scalar=1)
        repo = UserDeletionRepository(session)
        assert await repo.has_active(7) is True
        assert "FOR UPDATE" not in str(session.statements[-1]).upper()
    _run(scenario())


def test_reject_if_deletion_pending_uses_locking_read():
    """AdminService 必须调用 has_active_for_update，而不是快照读的 has_active。"""
    calls = {"locking": 0, "plain": 0}

    class _Repo:
        async def has_active(self, uid):
            calls["plain"] += 1
            return False

        async def has_active_for_update(self, uid):
            calls["locking"] += 1
            return True

    class _UserRepo:
        db = None

    service = AdminService(_UserRepo(), deletion_repo=_Repo())

    async def scenario():
        with pytest.raises(Exception) as exc:
            await service._reject_if_deletion_pending(7)
        assert exc.value.status_code == 409

    _run(scenario())
    assert calls["locking"] == 1
    assert calls["plain"] == 0


# ---------------------------------------------------------------------------
# AGT-03 / AUTH-06：/chat/confirm 必须校验 thread_id 归属
# ---------------------------------------------------------------------------

def test_chat_confirm_rejects_foreign_thread_id():
    async def scenario():
        user = SimpleNamespace(id=7, is_active=True)
        payload = SimpleNamespace(
            request_id="r1", thread_id="u99:someone-elses-thread",
            approved=True, arguments_hash=None,
        )
        with pytest.raises(HTTPException) as exc:
            await chat_confirm(payload, user, None)
        assert exc.value.status_code == 400
        assert "u7:" in exc.value.detail
    _run(scenario())


def test_chat_confirm_rejects_empty_thread_id():
    async def scenario():
        user = SimpleNamespace(id=7, is_active=True)
        for bad in ("", None, "not-a-thread", "u7", "U7:x"):
            payload = SimpleNamespace(
                request_id="r1", thread_id=bad, approved=False, arguments_hash=None,
            )
            with pytest.raises(HTTPException) as exc:
                await chat_confirm(payload, user, None)
            assert exc.value.status_code == 400, bad
    _run(scenario())


def test_chat_confirm_accepts_own_prefix_before_any_side_effect():
    """自有前缀必须通过归属校验（后续步骤才可能因缺依赖失败）。"""
    async def scenario():
        user = SimpleNamespace(id=7, is_active=True)
        payload = SimpleNamespace(
            request_id="r1", thread_id="u7:my-thread", approved=False,
            arguments_hash=None,
        )
        # 归属校验通过后才会走到 deletion_fence / svc；
        # 这里只断言**不是** 400 的归属拒绝。
        try:
            await chat_confirm(payload, user, None)
        except HTTPException as exc:
            assert exc.status_code != 400, "自有 thread_id 不得被归属校验拒绝"
        except Exception:
            pass  # 后续依赖缺失属预期
    _run(scenario())


# ---------------------------------------------------------------------------
# AUTH-05：注册枚举缓解
# ---------------------------------------------------------------------------

class _RegRepo:
    def __init__(self, existing: set[str]):
        self.existing = existing
        self.added = []
        self.commits = 0
        self.rollbacks = 0

    async def username_exists(self, username):
        return username in self.existing

    async def add(self, user):
        self.added.append(user)
        return user

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def test_register_hashes_before_existence_check():
    """先哈希再查重：重名与成功的耗时等价，消除时间差枚举通道。"""
    from app.services.auth_service import AuthService

    async def scenario():
        repo = _RegRepo({"taken"})
        service = AuthService(repo)
        payload = SimpleNamespace(username="taken", password="Some-Passw0rd!")

        start = time.perf_counter()
        result = await service.register(payload)
        duplicate_elapsed = time.perf_counter() - start
        assert result is None
        # 重名也必须付出 bcrypt 成本（远大于纯查库的 ~0ms）
        assert duplicate_elapsed > 0.01, f"重名返回过快（{duplicate_elapsed:.4f}s）"
    _run(scenario())


def test_register_rate_limited(monkeypatch):
    """注册同样受频率限制：账号维度 + IP 维度。"""
    from app.api.dependencies import get_auth_service
    from app.core.security import hash_password
    from app.main import app
    from app.services.auth_service import AuthService
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 2)

    class _Repo:
        async def get_by_username(self, username):
            return None

        async def username_exists(self, username):
            return True

        async def add(self, user):
            return user

        async def commit(self):
            return None

        async def rollback(self):
            return None

    app.dependency_overrides[get_auth_service] = lambda: AuthService(_Repo())

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as c:
            body = {"username": "taken", "password": "Some-Passw0rd!"}
            r1 = await c.post("/api/v1/auth/register", json=body)
            r2 = await c.post("/api/v1/auth/register", json=body)
            r3 = await c.post("/api/v1/auth/register", json=body)
        assert r1.status_code == 409
        assert r2.status_code == 409
        assert r3.status_code == 429
        assert r3.json()["detail"] == "操作过于频繁，请稍后再试"
        assert r3.headers.get("Retry-After")
    _run(scenario())
    app.dependency_overrides.pop(get_auth_service, None)
    assert hash_password is not None
