"""账号永久删除与向量一致性 —— 隔离 MySQL 集成验证。

🔴 只允许在名字包含 `test` 的隔离数据库运行，且必须显式设置：
       DEL_CONSISTENCY_TEST=1 DB_DATABASE=ai_project_del_test pytest ...
   未设置时整模块跳过，绝不触碰真实业务库 ai_project。

本模块验证**真实 MySQL 条件更新与事务边界**：
  - 文档批量标记 deleting 的 CAS 语义（幂等 / version 递增 / 只改非 deleting 行）；
  - 隔离状态提交成功之后才出现任何外部副作用（事件序列断言）；
  - 向量失败 / 残留非零时不得物理删除恢复依据；
  - 失败后任务保留，重试可继续完成；
  - 跨用户数据不受影响。

🔴 外部向量库使用显式标识的 Fake，绝不触碰真实 Milvus。
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text

from app.db.session import AsyncSessionLocal, engine
from app.models.document import STATUS_DELETING, Document
from app.models.user import User
from app.rag import deletion_visibility
from app.repositories.account_data_repository import AccountDataRepository
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.repositories.user_repository import UserRepository
from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
)
from app.services.admin_service import AdminOperationError, AdminService

pytestmark = pytest.mark.integration

if os.getenv("DEL_CONSISTENCY_TEST") != "1":
    pytest.skip("未设置 DEL_CONSISTENCY_TEST=1", allow_module_level=True)


# ---------------------------------------------------------------------------
# 显式标识的 Fake 外部清理器
# ---------------------------------------------------------------------------

class IntegrationStrictFakeCleaner:
    """🔴 这是 Fake：实现严格逐篇向量清理协议，不访问真实 Milvus Lite。"""

    def __init__(self, events: list | None = None):
        self.events = events if events is not None else []
        self.vector_calls: list[tuple[int, int]] = []
        self.residual: dict[int, int] = {}
        self.fail_on_document: dict[int, BaseException] = {}
        # 可选探针：在**第一次外部调用发生时**读取数据库真实状态。
        self.probe = None
        self.probe_results: list = []

    async def delete_evidence_snapshots(self, user_id):
        self.events.append(("evidence", user_id))
        if self.probe is not None:
            self.probe_results.append(await self.probe(user_id))
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        for document_id in document_ids:
            doc_id = int(document_id)
            self.vector_calls.append((doc_id, int(user_id)))
            self.events.append(("delete_vectors", doc_id, int(user_id)))
            if doc_id in self.fail_on_document:
                raise self.fail_on_document.pop(doc_id)
        residual = sum(int(self.residual.get(int(d), 0)) for d in document_ids)
        return {"cleaned": [int(d) for d in document_ids], "residual": residual}

    async def delete_files(self, user_id, storage_paths):
        self.events.append(("files", user_id))

    async def delete_redis_keys(self, user_id):
        self.events.append(("redis", user_id))
        return REDIS_CLEANED

    async def delete_checkpoints(self, thread_ids):
        self.events.append(("checkpoint", list(thread_ids)))

    async def count_vectors(self, ids):
        return 0

    async def count_redis_keys(self, uid):
        return 0

    async def count_files(self, uid):
        return 0


# ---------------------------------------------------------------------------
# 环境与数据工具
# ---------------------------------------------------------------------------

async def _assert_isolated_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


async def _ensure_checkpoint_tables() -> None:
    from app.db.checkpointer import setup_checkpoint_tables
    await setup_checkpoint_tables()


def _prefix() -> str:
    return f"delc_{uuid.uuid4().hex[:8]}_"


async def _create_user(session, username: str, *, is_admin=False, is_active=True) -> User:
    user = User(
        username=username,
        password_hash="integration-not-a-real-hash",
        is_admin=is_admin,
        is_active=is_active,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _create_document(session, user_id: int, title: str) -> int:
    doc = Document(user_id=user_id, title=title, content="正文", status="ready")
    session.add(doc)
    await session.commit()
    await session.refresh(doc)
    return int(doc.id)


async def _cleanup(prefix: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("DELETE FROM user_deletions WHERE username LIKE :p"),
            {"p": f"{prefix}%"},
        )
        await session.execute(
            text("DELETE FROM documents WHERE user_id IN "
                 "(SELECT id FROM users WHERE username LIKE :p)"),
            {"p": f"{prefix}%"},
        )
        await session.execute(
            text("DELETE FROM users WHERE username LIKE :p"), {"p": f"{prefix}%"}
        )
        await session.commit()


def _build(session, cleaner):
    user_repo = UserRepository(session)
    deletion_repo = UserDeletionRepository(session)
    data_repo = AccountDataRepository(session)
    deletion = AccountDeletionService(user_repo, deletion_repo, data_repo, cleaner)
    return AdminService(user_repo, deletion_service=deletion,
                        deletion_repo=deletion_repo)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    deletion_visibility.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    deletion_visibility.reset_for_test()


# ---------------------------------------------------------------------------
# 1. 真实 CAS：文档批量标记 deleting
# ---------------------------------------------------------------------------

def test_mark_documents_deleting_real_cas():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as s:
                user = await _create_user(s, prefix + "owner")
                d1 = await _create_document(s, user.id, "a")
                d2 = await _create_document(s, user.id, "b")

            async with AsyncSessionLocal() as s:
                repo = AccountDataRepository(s)
                ids = await repo.mark_documents_deleting(user.id)
                assert sorted(ids) == sorted([d1, d2])
                await s.commit()

            async with AsyncSessionLocal() as s:
                rows = (await s.execute(text(
                    "SELECT id, status, version, delete_token FROM documents "
                    "WHERE user_id = :u ORDER BY id"), {"u": user.id})).all()
                assert all(r[1] == STATUS_DELETING for r in rows)
                assert all(int(r[2]) == 2 for r in rows)   # version 已递增
                assert all(r[3] is None for r in rows)    # 不写文档级 fencing 令牌

            # 重复执行幂等：不再改变 version
            async with AsyncSessionLocal() as s:
                repo = AccountDataRepository(s)
                again = await repo.mark_documents_deleting(user.id)
                assert sorted(again) == sorted([d1, d2])
                await s.commit()

            async with AsyncSessionLocal() as s:
                rows = (await s.execute(text(
                    "SELECT version FROM documents WHERE user_id = :u"),
                    {"u": user.id})).all()
                assert all(int(r[0]) == 2 for r in rows)

            async with AsyncSessionLocal() as s:
                repo = AccountDataRepository(s)
                assert await repo.get_document_status(d1, user.id) == STATUS_DELETING
                assert await repo.get_document_status(999999, user.id) is None
                assert sorted(await repo.list_deleting_document_ids(user.id)) == sorted([d1, d2])
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 正常账号删除：隔离状态先提交，外部副作用在后
# ---------------------------------------------------------------------------

def test_isolation_committed_before_any_external_side_effect():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                d1 = await _create_document(s, victim.id, "a")
                d2 = await _create_document(s, victim.id, "b")

            events: list = []
            cleaner = IntegrationStrictFakeCleaner(events)

            async def probe(user_id: int):
                """第一次外部调用发生时，用**独立连接**读取数据库真实状态。"""
                async with AsyncSessionLocal() as ps:
                    rows = (await ps.execute(text(
                        "SELECT id, status FROM documents WHERE user_id = :u "
                        "ORDER BY id"), {"u": user_id})).all()
                    task_row = (await ps.execute(text(
                        "SELECT status, stage FROM user_deletions "
                        "WHERE user_id = :u ORDER BY id DESC LIMIT 1"),
                        {"u": user_id})).fetchone()
                return [(int(r[0]), r[1]) for r in rows], task_row

            cleaner.probe = probe

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"

            # 🔴 核心不变量：第一次外部副作用发生时，数据库里文档已经全部是
            #    deleting，且删除任务状态已经持久化提交。
            assert cleaner.probe_results, "探针必须在外部清理开始时被调用"
            doc_states, task_state = cleaner.probe_results[0]
            assert sorted(doc_states) == sorted([(d1, STATUS_DELETING), (d2, STATUS_DELETING)])
            assert task_state[0] == "in_progress"

            kinds = [e[0] for e in events]
            assert kinds.index("evidence") < kinds.index("delete_vectors")
            assert sorted(cleaner.vector_calls) == sorted([(d1, victim.id), (d2, victim.id)])

            # 最终：用户行与文档行都已删除
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
                left = (await s.execute(text(
                    "SELECT COUNT(*) FROM documents WHERE user_id = :u"),
                    {"u": victim.id})).scalar()
                assert int(left) == 0
                # 审计 / 恢复记录保留
                kept = (await s.execute(text(
                    "SELECT status, stage FROM user_deletions WHERE user_id = :u"),
                    {"u": victim.id})).fetchone()
                assert kept[0] == "completed"
                assert kept[1] == "done"
            # 文档在内存隔离注册表中（主键不复用，兜住迟到写入）
            assert deletion_visibility.is_blocked(d1)
            assert deletion_visibility.is_blocked(d2)
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 3. 向量失败：恢复依据保留，重试可完成
# ---------------------------------------------------------------------------

def test_vector_failure_keeps_rows_then_retry_completes():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                d1 = await _create_document(s, victim.id, "a")
                d2 = await _create_document(s, victim.id, "b")

            cleaner = IntegrationStrictFakeCleaner()
            cleaner.fail_on_document = {d2: RuntimeError("milvus unavailable")}
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                with pytest.raises(AdminOperationError) as exc:
                    await service.permanent_delete_user(actor, victim.id)
                assert exc.value.status_code == 500

            # 账号不能恢复活跃；文档保持 deleting；行未被物理删除
            async with AsyncSessionLocal() as s:
                stored = await s.get(User, victim.id)
                assert stored is not None and stored.is_active is False
                rows = (await s.execute(text(
                    "SELECT id, status FROM documents WHERE user_id = :u"),
                    {"u": victim.id})).all()
                assert {int(r[0]) for r in rows} == {d1, d2}
                assert all(r[1] == STATUS_DELETING for r in rows)
                task_row = (await s.execute(text(
                    "SELECT status, last_error, owner_token FROM user_deletions "
                    "WHERE user_id = :u ORDER BY id DESC LIMIT 1"),
                    {"u": victim.id})).fetchone()
                assert task_row[0] == "failed"
                assert "milvus" in (task_row[1] or "")
                assert task_row[2] is None

            # 文档不可检索
            assert deletion_visibility.is_blocked(d1)
            assert deletion_visibility.is_blocked(d2)

            # 重试：只补做未完成的文档
            cleaner2 = IntegrationStrictFakeCleaner()
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner2)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert cleaner2.vector_calls == [(d2, victim.id)]

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 4. 残留非零：不得进入最终物理删除
# ---------------------------------------------------------------------------

def test_residual_vectors_block_final_delete():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                d1 = await _create_document(s, victim.id, "a")

            cleaner = IntegrationStrictFakeCleaner()
            cleaner.residual = {d1: 4}
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                with pytest.raises(AdminOperationError):
                    await service.permanent_delete_user(actor, victim.id)

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is not None
                rows = (await s.execute(text(
                    "SELECT status FROM documents WHERE user_id = :u"),
                    {"u": victim.id})).all()
                assert rows and all(r[0] == STATUS_DELETING for r in rows)
            assert deletion_visibility.is_blocked(d1)
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 5. 进程中断恢复
# ---------------------------------------------------------------------------

def test_recovery_resumes_task_left_in_progress():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                d1 = await _create_document(s, victim.id, "a")
                # 模拟「隔离提交之后进程退出」：文档已 deleting、任务仍在
                await s.execute(text(
                    "UPDATE documents SET status = 'deleting', version = version + 1 "
                    "WHERE id = :d"), {"d": d1})
                await s.execute(text(
                    "UPDATE users SET is_active = 0 WHERE id = :u"), {"u": victim.id})
                await s.commit()

            cleaner = IntegrationStrictFakeCleaner()
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert cleaner.vector_calls == [(d1, victim.id)]

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 6. 跨用户隔离
# ---------------------------------------------------------------------------

def test_other_users_documents_untouched():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                other = await _create_user(s, prefix + "other")
                d1 = await _create_document(s, victim.id, "a")
                d_other = await _create_document(s, other.id, "b")

            cleaner = IntegrationStrictFakeCleaner()
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            # 只删目标用户的文档向量
            assert cleaner.vector_calls == [(d1, victim.id)]

            async with AsyncSessionLocal() as s:
                assert await s.get(User, other.id) is not None
                row = (await s.execute(text(
                    "SELECT status FROM documents WHERE id = :d"), {"d": d_other})).fetchone()
                assert row[0] == "ready"
            assert not deletion_visibility.is_blocked(d_other)
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 7. 与 RAG-01 的联动：隔离后的文档拒绝更新与重新索引
# ---------------------------------------------------------------------------

def test_isolated_documents_reject_update_and_reindex():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                d1 = await _create_document(s, victim.id, "a")

            cleaner = IntegrationStrictFakeCleaner()
            cleaner.residual = {d1: 1}   # 让流程停在向量阶段，保留隔离状态
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = _build(s, cleaner)
                with pytest.raises(AdminOperationError):
                    await service.permanent_delete_user(actor, victim.id)

            from app.repositories.document_repository import DocumentRepository
            from app.schemas.documents import DocumentUpdate
            from app.services.document_service import DocumentService
            from app.services.ingest_service import DocumentDeletingError, IngestService

            async with AsyncSessionLocal() as s:
                repo = DocumentRepository(s)
                assert await DocumentService(repo).update(
                    d1, DocumentUpdate(title="x", content="y"), user_id=victim.id
                ) is None

            async with AsyncSessionLocal() as s:
                repo = DocumentRepository(s)
                with pytest.raises(DocumentDeletingError):
                    await IngestService(repo).ingest_text(d1, user_id=victim.id)

            async with AsyncSessionLocal() as s:
                row = (await s.execute(text(
                    "SELECT status FROM documents WHERE id = :d"), {"d": d1})).fetchone()
                assert row[0] == STATUS_DELETING
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())
