"""AGT-01 / DEL-01 集成验证：真实隔离 MySQL，证明永久删除不再被卡死。

🔴 只允许在名字包含 `test` 的隔离数据库运行，且必须显式设置：
       ADMIN_DELETION_TEST=1 DB_DATABASE=ai_project_del_test pytest ...
   未设置时整模块跳过，绝不触碰真实业务库 ai_project。

覆盖
----
  E  真实删除集成：claim 出在途 processing → 门关闭 → 走拒绝路径结算
     → AccountDeletionService.permanent_delete_user **能完成**，不再 fail closed
  E0 反向对照：同样的在途 processing **不结算** → quiesce 必须 fail closed
     （证明 E 真的覆盖了缺陷，而不是本来就能过）
  C  真实 CAS：owner / version 已变 → 结算返回 False，行不被覆盖
  D  真实重复结算：第二次 CAS 不命中，行保持终态，不抛异常
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, text

from app.db.session import AsyncSessionLocal, engine
from app.models.agent_request import AgentRequest
from app.models.thread_execution import ThreadExecution
from app.models.user import User
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.repositories.user_repository import UserRepository
from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_SKIPPED_UNKNOWN, AccountDeletionService, DefaultExternalCleaner,
    ExternalCleanupError,
)
from app.services.admin_service import AdminOperationError, AdminService
from app.services.idempotency_service import ClaimStatus, IdempotencyService
from app.services.task_settlement import settle_task_state
from app.utils.idempotency import compute_question_hash

pytestmark = pytest.mark.integration

if os.getenv("ADMIN_DELETION_TEST") != "1":
    pytest.skip("未设置 ADMIN_DELETION_TEST=1", allow_module_level=True)


# ---------------------------------------------------------------------------
# 外部清理器：🔴 显式标识的 Fake，不访问真实 Milvus / 上传目录 / Redis
# ---------------------------------------------------------------------------

class _FakeCleaner(DefaultExternalCleaner):
    def __init__(self):
        self.calls: list = []

    async def delete_vectors(self, document_ids):
        self.calls.append(f"fake-vectors:{document_ids}")

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        """严格协议替身：逐篇 + owner 限定 + 残留复核（恒为 0）。"""
        cleaned = []
        for document_id in document_ids:
            self.calls.append(f"fake-vectors:{[int(document_id)]}")
            self.calls.append(f"fake-owner:{int(user_id)}")
            cleaned.append(int(document_id))
        return {"cleaned": cleaned, "residual": 0}

    async def delete_files(self, user_id, storage_paths):
        self.calls.append(f"fake-files:{user_id}")

    async def delete_redis_keys(self, user_id):
        self.calls.append(f"fake-redis:{user_id}")
        return REDIS_SKIPPED_UNKNOWN  # 测试环境 Redis 未启用：UNKNOWN


def _make_deletion_service(session):
    user_repo = UserRepository(session)
    deletion_repo = UserDeletionRepository(session)
    from app.repositories.account_data_repository import AccountDataRepository
    data_repo = AccountDataRepository(session)
    cleaner = _FakeCleaner()
    deletion_service = AccountDeletionService(user_repo, deletion_repo, data_repo, cleaner)
    return AdminService(user_repo, deletion_service=deletion_service,
                        deletion_repo=deletion_repo), cleaner


async def _assert_isolated_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


async def _create_user(session, username, *, is_admin=False, is_active=True) -> User:
    user = User(username=username, password_hash="integration-not-a-real-hash",
                is_admin=is_admin, is_active=is_active)
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _cleanup(prefix: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("DELETE FROM user_deletions WHERE username LIKE :p"), {"p": f"{prefix}%"})
        await session.execute(
            text("DELETE FROM agent_requests WHERE thread_id LIKE :p"), {"p": f"u%:{prefix}%"})
        await session.execute(
            text("DELETE FROM thread_execution WHERE thread_id LIKE :p"), {"p": f"u%:{prefix}%"})
        await session.execute(delete(User).where(User.username.like(f"{prefix}%")))
        await session.commit()


async def _reset_admin_flags() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("UPDATE users SET is_admin = 0"))
        await session.commit()


async def _ensure_checkpoint_tables() -> None:
    from app.db.checkpointer import setup_checkpoint_tables
    await setup_checkpoint_tables()


async def _states(user_id: int, request_id: str, thread_id: str):
    async with AsyncSessionLocal() as s:
        req = (await s.execute(
            text("SELECT status, owner_id, version, error FROM agent_requests "
                 "WHERE user_id=:u AND request_id=:r"),
            {"u": user_id, "r": request_id},
        )).fetchone()
        thr = (await s.execute(
            text("SELECT status, active_request_id, owner_id, version "
                 "FROM thread_execution WHERE user_id=:u AND thread_id=:t"),
            {"u": user_id, "t": thread_id},
        )).fetchone()
        return req, thr


async def _classify(user_id: int) -> dict:
    from app.repositories.account_data_repository import AccountDataRepository
    async with AsyncSessionLocal() as s:
        return await AccountDataRepository(s).classify_inflight_requests(user_id)


def _run(coro):
    return asyncio.run(coro)


def _prefix() -> str:
    return f"agt01_{uuid.uuid4().hex[:8]}_"


# ---------------------------------------------------------------------------
# E：真实删除集成 —— 修复后删除必须能完成
# ---------------------------------------------------------------------------

def test_E_permanent_delete_not_blocked_after_fenced_settlement():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        victim = None
        try:
            await _assert_isolated_db()
            await _reset_admin_flags()
            await _ensure_checkpoint_tables()

            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            request_id = str(uuid.uuid4())
            thread_id = f"u{victim.id}:{prefix}t"

            # ① 真实 claim：agent_requests / thread_execution 都进 processing
            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                claim = await svc.claim(
                    user_id=victim.id, request_id=request_id,
                    thread_id=thread_id,
                    question_hash=compute_question_hash("在途问题"),
                )
            assert claim.status == ClaimStatus.CLAIMED, claim
            req, thr = await _states(victim.id, request_id, thread_id)
            assert req[0] == "processing" and thr[0] == "processing"

            # ② 模拟账号删除已开始：注册 fence + 关闭写入许可
            deletion_fence.register(victim.id, "owner-token-test", takeover=True)
            write_gate.close(victim.id)
            assert write_gate.is_closed(victim.id)

            # ③ 触发 Agent 请求的拒绝路径（真实 IdempotencyService + 真实 MySQL）
            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                ok = await settle_task_state(
                    svc=svc, method="fail", claim=claim,
                    user_id=victim.id, thread_id=thread_id, request_id=request_id,
                    context="integration_E",
                    error="deletion_fenced_before_start",
                )
            assert ok is True, "结算必须真正命中 CAS"

            # ④ 记录进入正式终态，不再是 processing
            req, thr = await _states(victim.id, request_id, thread_id)
            assert req[0] == "failed", f"agent_requests 应为 failed，实际 {req[0]}"
            assert thr[0] == "idle", f"thread_execution 应为 idle，实际 {thr[0]}"
            assert thr[1] is None and thr[2] is None, "会话占用必须释放"

            # ⑤ quiesce 的三态分类不再有 executing / unknown
            states = await _classify(victim.id)
            assert states == {"executing": 0, "unknown": 0}, states

            # ⑥ 真实 AccountDeletionService 删除必须能完成
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed", f"删除必须完成，实际 {task.status}/{task.stage}"
            assert task.stage == "done"

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
        finally:
            if victim is not None:
                deletion_fence.unregister(victim.id)
            write_gate.reset_for_test()
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# E0：反向对照 —— 不结算时删除必须 fail closed（证明 E 真的覆盖了缺陷）
# ---------------------------------------------------------------------------

def test_E0_control_unsettled_processing_blocks_deletion():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        victim = None
        try:
            await _assert_isolated_db()
            await _reset_admin_flags()
            await _ensure_checkpoint_tables()

            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            request_id = str(uuid.uuid4())
            thread_id = f"u{victim.id}:{prefix}t"

            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                claim = await svc.claim(
                    user_id=victim.id, request_id=request_id,
                    thread_id=thread_id,
                    question_hash=compute_question_hash("在途问题"),
                )
            assert claim.status == ClaimStatus.CLAIMED

            # 🔴 关键：把租约改成已过期，模拟「旧实现留下的孤儿 processing」
            async with AsyncSessionLocal() as s:
                await s.execute(text(
                    "UPDATE agent_requests SET lease_expires_at = NOW() - INTERVAL 10 SECOND "
                    "WHERE user_id=:u AND request_id=:r"),
                    {"u": victim.id, "r": request_id})
                await s.commit()

            states = await _classify(victim.id)
            assert states["unknown"] == 1, f"必须被判为 unknown，实际 {states}"

            # 删除必须 fail closed，而不是继续清理。
            # AdminService.permanent_delete_user 会把 ExternalCleanupError
            # 包成 AdminOperationError(500, ...) 再抛。
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as exc:
                    await service.permanent_delete_user(actor, victim.id)
            assert "运行状态未知的在途任务" in str(exc.value)

            # 用户行必须还在（fail closed，不得物理删除）
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is not None
        finally:
            write_gate.reset_for_test()
            if victim is not None:
                deletion_fence.unregister(victim.id)
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# C：真实 CAS 冲突
# ---------------------------------------------------------------------------

def test_C_real_cas_conflict_does_not_overwrite():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as s:
                victim = await _create_user(s, prefix + "victim")

            request_id = str(uuid.uuid4())
            thread_id = f"u{victim.id}:{prefix}t"

            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                claim = await svc.claim(
                    user_id=victim.id, request_id=request_id,
                    thread_id=thread_id,
                    question_hash=compute_question_hash("冲突"),
                )
            assert claim.status == ClaimStatus.CLAIMED

            # 另一个执行者接管：换 owner_id + version（模拟 lease 被别人夺走）
            async with AsyncSessionLocal() as s:
                await s.execute(text(
                    "UPDATE agent_requests SET owner_id='other-owner', version=version+1 "
                    "WHERE user_id=:u AND request_id=:r"),
                    {"u": victim.id, "r": request_id})
                await s.execute(text(
                    "UPDATE thread_execution SET owner_id='other-owner', version=version+1 "
                    "WHERE user_id=:u AND thread_id=:t"),
                    {"u": victim.id, "t": thread_id})
                await s.commit()

            write_gate.close(victim.id)

            # 用**过期的** claim 结算 → CAS 必须不命中
            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                ok = await settle_task_state(
                    svc=svc, method="fail", claim=claim,
                    user_id=victim.id, thread_id=thread_id, request_id=request_id,
                    context="integration_C", error="deletion_fenced_before_start",
                )
            assert ok is False, "owner/version 已变时 CAS 必须失败"

            req, thr = await _states(victim.id, request_id, thread_id)
            assert req[0] == "processing", "不得覆盖其他执行者的状态"
            assert req[1] == "other-owner", "owner_id 不得被改回"
            assert thr[1] == request_id, "会话占用不得被释放"
        finally:
            write_gate.reset_for_test()
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# D：真实重复结算
# ---------------------------------------------------------------------------

def test_D_real_repeat_settlement_is_idempotent():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as s:
                victim = await _create_user(s, prefix + "victim")

            request_id = str(uuid.uuid4())
            thread_id = f"u{victim.id}:{prefix}t"

            async with AsyncSessionLocal() as s:
                svc = IdempotencyService(s)
                claim = await svc.claim(
                    user_id=victim.id, request_id=request_id,
                    thread_id=thread_id,
                    question_hash=compute_question_hash("重复"),
                )
            assert claim.status == ClaimStatus.CLAIMED

            write_gate.close(victim.id)

            async with AsyncSessionLocal() as s:
                first = await settle_task_state(
                    svc=IdempotencyService(s), method="fail", claim=claim,
                    user_id=victim.id, thread_id=thread_id, request_id=request_id,
                    context="integration_D_1", error="deletion_fenced_before_start",
                )
            assert first is True

            req_after_first, thr_after_first = await _states(
                victim.id, request_id, thread_id)

            async with AsyncSessionLocal() as s:
                second = await settle_task_state(
                    svc=IdempotencyService(s), method="fail", claim=claim,
                    user_id=victim.id, thread_id=thread_id, request_id=request_id,
                    context="integration_D_2", error="deletion_fenced_before_start",
                )
            # status 已不是 processing → CAS 不命中，不抛异常
            assert second is False

            req_after_second, thr_after_second = await _states(
                victim.id, request_id, thread_id)
            assert req_after_second[0] == "failed"
            assert thr_after_second[0] == "idle"
            # 第二次不得产生任何状态污染
            assert req_after_second[1] == req_after_first[1]
            assert req_after_second[2] == req_after_first[2]
            assert thr_after_second[3] == thr_after_first[3]
        finally:
            write_gate.reset_for_test()
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())
