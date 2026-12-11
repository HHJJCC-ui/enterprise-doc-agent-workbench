"""RAG-01：文档删除的 MySQL 集成验证（隔离测试库）。

🔴 只允许在名字包含 `test` 的隔离数据库运行，且必须显式设置：
       RAG01_DELETION_TEST=1 DB_DATABASE=ai_project_del_test pytest ...
   未设置时整模块跳过，绝不触碰真实业务库 ai_project。
   测试库需先执行迁移：DB_DATABASE=ai_project_del_test alembic upgrade head

本模块验证**真实 Repository / 真实事务 / 真实条件更新（rowcount）**：
  - 迁移列存在；
  - CAS 语义（version / status / delete_token / user_id）；
  - 标记事务提交失败时向量删除次数为 0；
  - 向量删除失败后恢复依据保留，恢复流程能在真实库上继续；
  - 并发删除只有一个执行者完成清理；
  - 跨用户删除被拒绝且不产生任何副作用。

🔴 外部向量库使用显式标识的 FakeVectorStore，绝不触碰真实 Milvus。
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
from app.repositories.document_repository import DocumentRepository
from app.services import deletion_fence, document_deletion as dd, document_lock, write_gate
from app.services.document_deletion import DocumentDeletionError
from app.services.document_service import DocumentService

pytestmark = pytest.mark.integration

if os.getenv("RAG01_DELETION_TEST") != "1":
    pytest.skip("未设置 RAG01_DELETION_TEST=1", allow_module_level=True)


# ---------------------------------------------------------------------------
# 显式标识的 Fake VectorStore
# ---------------------------------------------------------------------------

class IntegrationFakeVectorStore:
    """🔴 这是 Fake：不访问真实 Milvus Lite .db，只记录调用与归属。"""

    def __init__(self) -> None:
        self.store: dict[tuple[int, int], int] = {}
        self.delete_calls: list[tuple[int, int]] = []
        self.count_calls: list[tuple[int, int]] = []
        self.delete_errors: list[BaseException] = []

    def seed(self, document_id: int, user_id: int, count: int) -> None:
        self.store[(document_id, user_id)] = count

    def delete_document_vectors(self, document_id, *, user_id, collection_name=None):
        self.delete_calls.append((document_id, user_id))
        if self.delete_errors:
            raise self.delete_errors.pop(0)
        return self.store.pop((document_id, user_id), 0)

    def count_document_vectors(self, document_id, *, user_id, collection_name=None):
        self.count_calls.append((document_id, user_id))
        return self.store.get((document_id, user_id), 0)


def _install_fake_vectors(monkeypatch, fake: IntegrationFakeVectorStore) -> None:
    monkeypatch.setattr(dd, "delete_document_vectors", fake.delete_document_vectors)
    monkeypatch.setattr(dd, "count_document_vectors", fake.count_document_vectors)


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_visibility.reset_for_test()
    document_lock.reset_for_test()
    write_gate.reset_for_test()
    yield
    deletion_visibility.reset_for_test()
    document_lock.reset_for_test()
    write_gate.reset_for_test()


# ---------------------------------------------------------------------------
# 环境与数据工具
# ---------------------------------------------------------------------------

async def _assert_isolated_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


def _prefix() -> str:
    return f"rag01_{uuid.uuid4().hex[:8]}_"


async def _create_user(session, username: str) -> User:
    user = User(
        username=username,
        password_hash="integration-not-a-real-hash",
        is_admin=False,
        is_active=True,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _create_document(session, user_id: int, title: str = "doc") -> int:
    doc = Document(user_id=user_id, title=title, content="正文内容", status="ready")
    session.add(doc)
    await session.commit()
    await session.refresh(doc)
    return int(doc.id)


async def _cleanup(prefix: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("DELETE FROM documents WHERE user_id IN "
                 "(SELECT id FROM users WHERE username LIKE :p)"),
            {"p": f"{prefix}%"},
        )
        await session.execute(
            text("DELETE FROM users WHERE username LIKE :p"), {"p": f"{prefix}%"}
        )
        await session.commit()


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. 迁移列
# ---------------------------------------------------------------------------

def test_migration_columns_exist():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                rows = (await session.execute(text(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'documents'"
                ))).scalars().all()
            assert {"version", "delete_token", "delete_attempts"} <= set(rows)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 真实条件更新语义
# ---------------------------------------------------------------------------

def test_real_cas_semantics():
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                other = await _create_user(session, prefix + "other")
                doc_id = await _create_document(session, user.id)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)

                state = await repo.get_deletion_state(doc_id, user.id)
                assert state["status"] == "ready"
                assert state["version"] == 1

                # 归属不匹配 → False（不暴露差异）
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=other.id,
                    expected_version=1, token="t",
                ) is False
                # 版本不匹配 → False
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=user.id,
                    expected_version=99, token="t",
                ) is False
                # 正常标记
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=user.id,
                    expected_version=1, token="tok-a",
                ) is True
                await session.commit()

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                state = await repo.get_deletion_state(doc_id, user.id)
                assert state["status"] == STATUS_DELETING
                assert state["version"] == 2
                assert state["delete_token"] == "tok-a"

                # 已是 deleting → mark 拒绝
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=user.id,
                    expected_version=2, token="tok-b",
                ) is False
                # 令牌不匹配 → 最终删行拒绝
                assert await repo.cas_final_delete(
                    document_id=doc_id, user_id=user.id,
                    token="tok-b", expected_version=2,
                ) is False
                # 版本不匹配 → 最终删行拒绝
                assert await repo.cas_final_delete(
                    document_id=doc_id, user_id=user.id,
                    token="tok-a", expected_version=1,
                ) is False
                # 全部匹配 → 允许
                assert await repo.cas_final_delete(
                    document_id=doc_id, user_id=user.id,
                    token="tok-a", expected_version=2,
                ) is True
                await session.commit()

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.get_deletion_state(doc_id, user.id) is None
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 3. 正常删除（真实 Service 链 + Fake VectorStore）
# ---------------------------------------------------------------------------

def test_real_delete_removes_vectors_then_row(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)

            fake = IntegrationFakeVectorStore()
            fake.seed(doc_id, user.id, 5)
            _install_fake_vectors(monkeypatch, fake)

            async with AsyncSessionLocal() as session:
                service = DocumentService(DocumentRepository(session))
                assert await service.delete(doc_id, user_id=user.id) is True

            assert fake.delete_calls == [(doc_id, user.id)]
            assert fake.store == {}
            assert deletion_visibility.is_blocked(doc_id)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.get_deletion_state(doc_id, user.id) is None
                # 重复删除：稳定返回 False，不再产生向量删除
                service = DocumentService(repo)
                assert await service.delete(doc_id, user_id=user.id) is False
            assert fake.delete_calls == [(doc_id, user.id)]
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 4. 标记事务提交失败 → 向量删除次数为 0
# ---------------------------------------------------------------------------

def test_mark_commit_failure_means_zero_vector_deletes(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)

            fake = IntegrationFakeVectorStore()
            fake.seed(doc_id, user.id, 5)
            _install_fake_vectors(monkeypatch, fake)

            original_commit = DocumentRepository.commit
            calls = {"n": 0}

            async def failing_commit(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    # 模拟提交失败：事务内容未提交
                    await self.rollback()
                    raise RuntimeError("commit_failed")
                return await original_commit(self)

            monkeypatch.setattr(DocumentRepository, "commit", failing_commit)

            async with AsyncSessionLocal() as session:
                service = DocumentService(DocumentRepository(session))
                with pytest.raises(DocumentDeletionError):
                    await service.delete(doc_id, user_id=user.id)

            assert fake.delete_calls == []
            assert fake.count_calls == []
            assert not deletion_visibility.is_blocked(doc_id)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                state = await repo.get_deletion_state(doc_id, user.id)
                assert state is not None
                assert state["status"] == "ready"
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 5. 向量删除失败 → 恢复依据保留 → 真实库上恢复
# ---------------------------------------------------------------------------

def test_vector_failure_keeps_anchor_and_recovery_completes(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)

            fake = IntegrationFakeVectorStore()
            fake.seed(doc_id, user.id, 5)
            fake.delete_errors = [RuntimeError("milvus unavailable")]
            _install_fake_vectors(monkeypatch, fake)

            async with AsyncSessionLocal() as session:
                service = DocumentService(DocumentRepository(session))
                with pytest.raises(DocumentDeletionError):
                    await service.delete(doc_id, user_id=user.id)

            # 恢复依据保留、仍然不可检索、绝没有回到 ready
            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                state = await repo.get_deletion_state(doc_id, user.id)
                assert state["status"] == STATUS_DELETING
                assert state["status_detail"] == "vectors:RuntimeError"
            assert deletion_visibility.is_blocked(doc_id)

            # 恢复流程在真实库上继续完成
            summary = await dd.recover_pending_document_deletions()
            assert summary["found"] >= 1
            assert summary["failed"] == 0

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.get_deletion_state(doc_id, user.id) is None
            assert fake.store == {}
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 6. 并发删除（真实库 + 真实会话）
# ---------------------------------------------------------------------------

def test_concurrent_deletes_on_real_db_clean_once(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)

            fake = IntegrationFakeVectorStore()
            fake.seed(doc_id, user.id, 4)
            _install_fake_vectors(monkeypatch, fake)

            async def one():
                async with AsyncSessionLocal() as session:
                    service = DocumentService(DocumentRepository(session))
                    return await service.delete(doc_id, user_id=user.id)

            results = await asyncio.gather(one(), one())
            assert sorted(results) == [False, True]
            assert fake.delete_calls == [(doc_id, user.id)]

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.get_deletion_state(doc_id, user.id) is None
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 7. 跨用户隔离
# ---------------------------------------------------------------------------

def test_cross_user_delete_is_rejected_without_side_effects(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                owner = await _create_user(session, prefix + "owner")
                stranger = await _create_user(session, prefix + "stranger")
                doc_id = await _create_document(session, owner.id)

            fake = IntegrationFakeVectorStore()
            fake.seed(doc_id, owner.id, 4)
            _install_fake_vectors(monkeypatch, fake)

            async with AsyncSessionLocal() as session:
                service = DocumentService(DocumentRepository(session))
                assert await service.delete(doc_id, user_id=stranger.id) is False

            assert fake.delete_calls == []
            assert not deletion_visibility.is_blocked(doc_id)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                state = await repo.get_deletion_state(doc_id, owner.id)
                assert state["status"] == "ready"
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 8. 重新索引 / 更新不得把删除中的文档改回 ready
# ---------------------------------------------------------------------------

def test_update_and_reindex_refuse_deleting_document(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)

            fake = IntegrationFakeVectorStore()
            _install_fake_vectors(monkeypatch, fake)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=user.id,
                    expected_version=1, token="tok",
                ) is True
                await session.commit()

            from app.schemas.documents import DocumentUpdate
            from app.services.ingest_service import (
                DocumentDeletingError,
                IngestService,
            )

            async with AsyncSessionLocal() as session:
                service = DocumentService(DocumentRepository(session))
                assert await service.update(
                    doc_id, DocumentUpdate(title="x", content="y"), user_id=user.id
                ) is None

            async with AsyncSessionLocal() as session:
                ingest = IngestService(DocumentRepository(session))
                with pytest.raises(DocumentDeletingError):
                    await ingest.ingest_text(doc_id, user_id=user.id)

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                state = await repo.get_deletion_state(doc_id, user.id)
                assert state["status"] == STATUS_DELETING
                assert state["version"] == 2
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 9. 启动隔离同步
# ---------------------------------------------------------------------------

def test_sync_visibility_from_real_db(monkeypatch):
    async def scenario():
        await engine.dispose()
        prefix = _prefix()
        try:
            await _assert_isolated_db()
            async with AsyncSessionLocal() as session:
                user = await _create_user(session, prefix + "owner")
                doc_id = await _create_document(session, user.id)
                normal_id = await _create_document(session, user.id, title="normal")

            async with AsyncSessionLocal() as session:
                repo = DocumentRepository(session)
                assert await repo.cas_mark_deleting(
                    document_id=doc_id, user_id=user.id,
                    expected_version=1, token="tok",
                ) is True
                await session.commit()

            count = await dd.sync_visibility_from_db()
            assert count >= 1
            assert deletion_visibility.is_blocked(doc_id)
            assert not deletion_visibility.is_blocked(normal_id)
        finally:
            await _cleanup(prefix)
            await engine.dispose()

    _run(scenario())
