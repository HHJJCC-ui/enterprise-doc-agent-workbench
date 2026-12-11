"""RAG-01：文档删除的数据库 / Milvus 一致性。

覆盖：正常删除、数据库失败（标记提交失败 / 最终清理失败 / 提交结果不确定）、
向量失败、进程中断恢复、并发删除、跨用户隔离。

🔴 全部使用 Fake VectorStore + 内存 Fake Repository（忠实实现条件更新语义），
   不连接真实 Milvus、不连接真实数据库、不触碰任何真实业务数据。
   被测对象是**真实 Service 调用链**：
   DocumentService.delete → DocumentDeletionService → Repository / VectorStore。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.models.document import STATUS_DELETING
from app.rag import deletion_visibility
from app.services import deletion_fence, document_deletion as dd, document_lock, write_gate
from app.services.document_deletion import (
    STAGE_MARK,
    STAGE_ROW,
    STAGE_VECTORS,
    DocumentDeletionError,
    DocumentDeletionService,
)
from app.services.document_service import DocumentService


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

def _row(
    document_id: int,
    user_id: int,
    *,
    status: str = "ready",
    version: int = 1,
    storage_path: str | None = None,
    delete_token: str | None = None,
    delete_attempts: int = 0,
    status_detail: str | None = None,
    title: str = "t",
    content: str = "c",
) -> dict:
    return {
        "id": document_id,
        "user_id": user_id,
        "status": status,
        "version": version,
        "storage_path": storage_path,
        "delete_token": delete_token,
        "delete_attempts": delete_attempts,
        "status_detail": status_detail,
        "title": title,
        "content": content,
    }


_STATE_KEYS = (
    "id", "user_id", "status", "version",
    "storage_path", "delete_token", "delete_attempts", "status_detail",
)


class FakeDocumentRepository:
    """内存版 documents 仓库：条件更新语义与真实 SQL 一致（rowcount 判定）。"""

    def __init__(self, rows: list[dict], events: list | None = None) -> None:
        self.committed = {r["id"]: dict(r) for r in rows}
        self.working = {k: dict(v) for k, v in self.committed.items()}
        self.events = events if events is not None else []
        self.commit_calls = 0
        self.rollback_calls = 0
        # 第 N 次 commit 直接失败（未提交）。
        self.fail_commits: set[int] = set()
        # 第 N 次 commit「结果不确定」：服务端已提交，但客户端收到异常。
        self.uncertain_commits: set[int] = set()
        self.final_delete_error: BaseException | None = None

    # ---- 事务 ----
    async def commit(self) -> None:
        self.commit_calls += 1
        n = self.commit_calls
        self.events.append(("commit", n))
        if n in self.fail_commits:
            raise RuntimeError("commit_failed")
        self.committed = {k: dict(v) for k, v in self.working.items()}
        if n in self.uncertain_commits:
            raise RuntimeError("commit_outcome_unknown")

    async def rollback(self) -> None:
        self.rollback_calls += 1
        self.events.append(("rollback", self.rollback_calls))
        self.working = {k: dict(v) for k, v in self.committed.items()}

    # ---- 读 ----
    async def get_deletion_state(self, document_id: int, user_id: int) -> dict | None:
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return None
        return {k: row[k] for k in _STATE_KEYS}

    async def get_for_user(self, document_id: int, user_id: int):
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return None
        return SimpleNamespace(**row)

    async def list_deleting_states(self, limit: int = 500) -> list[dict]:
        return [
            {k: row[k] for k in _STATE_KEYS}
            for row in self.working.values()
            if row["status"] == STATUS_DELETING
        ][:limit]

    # ---- 条件更新 ----
    async def cas_mark_deleting(
        self, *, document_id: int, user_id: int, expected_version: int, token: str
    ) -> bool:
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return False
        if row["version"] != int(expected_version):
            return False
        if row["status"] == STATUS_DELETING:
            return False
        row["status"] = STATUS_DELETING
        row["delete_token"] = token
        row["delete_attempts"] += 1
        row["version"] += 1
        row["status_detail"] = None
        self.events.append(("mark_deleting", document_id, token))
        return True

    async def cas_takeover_deleting(
        self, *, document_id: int, user_id: int, token: str
    ) -> bool:
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return False
        if row["status"] != STATUS_DELETING:
            return False
        row["delete_token"] = token
        row["delete_attempts"] += 1
        self.events.append(("takeover", document_id, token))
        return True

    async def cas_record_delete_error(
        self, *, document_id: int, user_id: int, token: str, detail: str
    ) -> bool:
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return False
        if row["status"] != STATUS_DELETING or row["delete_token"] != token:
            return False
        row["status_detail"] = detail[:500]
        return True

    async def cas_final_delete(
        self, *, document_id: int, user_id: int, token: str, expected_version: int
    ) -> bool:
        if self.final_delete_error is not None:
            raise self.final_delete_error
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return False
        if row["status"] != STATUS_DELETING:
            return False
        if row["delete_token"] != token:
            return False
        if row["version"] != int(expected_version):
            return False
        del self.working[int(document_id)]
        self.events.append(("final_delete", document_id))
        return True

    async def cas_update_fields(
        self, *, document_id: int, user_id: int, expected_version: int, fields: dict
    ) -> bool:
        row = self.working.get(int(document_id))
        if row is None or row["user_id"] != int(user_id):
            return False
        if row["version"] != int(expected_version):
            return False
        if row["status"] == STATUS_DELETING:
            return False
        for key, value in fields.items():
            row[key] = value
        row["version"] += 1
        return True


class FakeVectorStore:
    """记录型 Fake VectorStore：记录每一次删除 / 计数调用及其归属。"""

    def __init__(self, events: list | None = None) -> None:
        self.store: dict[tuple[int, int], int] = {}
        self.events = events if events is not None else []
        self.delete_calls: list[tuple[int, int]] = []
        self.count_calls: list[tuple[int, int]] = []
        self.delete_errors: list[BaseException] = []
        self.count_errors: list[BaseException] = []
        # 删除之后仍然残留的条数（模拟「删了一部分」）。
        self.residual_after_delete = 0

    def seed(self, document_id: int, user_id: int, count: int) -> None:
        self.store[(document_id, user_id)] = count

    def delete_document_vectors(
        self, document_id: int, *, user_id: int, collection_name: str | None = None
    ) -> int:
        self.delete_calls.append((document_id, user_id))
        self.events.append(("delete_vectors", document_id, user_id))
        if self.delete_errors:
            raise self.delete_errors.pop(0)
        removed = self.store.pop((document_id, user_id), 0)
        if self.residual_after_delete:
            self.store[(document_id, user_id)] = self.residual_after_delete
        return removed

    def count_document_vectors(
        self, document_id: int, *, user_id: int, collection_name: str | None = None
    ) -> int:
        self.count_calls.append((document_id, user_id))
        self.events.append(("count_vectors", document_id, user_id))
        if self.count_errors:
            raise self.count_errors.pop(0)
        return self.store.get((document_id, user_id), 0)


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_visibility.reset_for_test()
    document_lock.reset_for_test()
    write_gate.reset_for_test()
    yield
    deletion_visibility.reset_for_test()
    document_lock.reset_for_test()
    write_gate.reset_for_test()
    for uid in (1, 2, 3, 7, 8, 9):
        deletion_fence.unregister(uid)


def _install(monkeypatch, repo: FakeDocumentRepository, vectors: FakeVectorStore) -> None:
    monkeypatch.setattr(dd, "delete_document_vectors", vectors.delete_document_vectors)
    monkeypatch.setattr(dd, "count_document_vectors", vectors.count_document_vectors)
    monkeypatch.setattr(dd, "DocumentRepository", lambda session: repo)


def _install_session(monkeypatch, repo: FakeDocumentRepository) -> None:
    class _Ctx:
        async def __aenter__(self):
            return repo

        async def __aexit__(self, *exc):
            return False

    import app.db.session as session_module

    monkeypatch.setattr(session_module, "AsyncSessionLocal", lambda: _Ctx())


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. 正常删除
# ---------------------------------------------------------------------------

def test_normal_delete_marks_before_touching_vectors(monkeypatch):
    """🔴 核心不变量：数据库标记提交成功之前，向量删除次数必须为 0。"""
    events: list = []
    repo = FakeDocumentRepository([_row(11, 7)], events)
    vectors = FakeVectorStore(events)
    vectors.seed(11, 7, 4)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(11, user_id=7)) is True

    kinds = [e[0] for e in events]
    assert kinds.index("mark_deleting") < kinds.index("commit")
    assert kinds.index("commit") < kinds.index("delete_vectors")
    assert kinds.index("delete_vectors") < kinds.index("final_delete")
    # 归属必须同时限定 document_id 与 user_id
    assert vectors.delete_calls == [(11, 7)]
    assert vectors.count_calls == [(11, 7)]
    # 行已物理删除，向量已清空
    assert 11 not in repo.committed
    assert vectors.store == {}
    # 删除完成后仍然保持检索隔离（主键不复用，兜住迟到的孤儿向量）
    assert deletion_visibility.is_blocked(11)


def test_normal_delete_removes_storage_file(monkeypatch, tmp_path):
    target = tmp_path / "upload.bin"
    target.write_bytes(b"x")
    repo = FakeDocumentRepository([_row(12, 7, storage_path=str(target))])
    vectors = FakeVectorStore()
    vectors.seed(12, 7, 2)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(12, user_id=7)) is True
    assert not target.exists()


def test_repeat_delete_is_idempotent(monkeypatch):
    repo = FakeDocumentRepository([_row(13, 7)])
    vectors = FakeVectorStore()
    vectors.seed(13, 7, 3)
    _install(monkeypatch, repo, vectors)

    service = DocumentService(repo)
    assert _run(service.delete(13, user_id=7)) is True
    assert _run(service.delete(13, user_id=7)) is False
    # 第二次删除不得再产生任何向量删除调用
    assert vectors.delete_calls == [(13, 7)]


def test_cannot_delete_other_users_document(monkeypatch):
    repo = FakeDocumentRepository([_row(14, 7)])
    vectors = FakeVectorStore()
    vectors.seed(14, 7, 3)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(14, user_id=8)) is False
    assert vectors.delete_calls == []
    assert repo.committed[14]["status"] == "ready"
    assert not deletion_visibility.is_blocked(14)


def test_missing_document_returns_false_without_side_effects(monkeypatch):
    repo = FakeDocumentRepository([])
    vectors = FakeVectorStore()
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(999, user_id=7)) is False
    assert vectors.delete_calls == []
    assert repo.commit_calls == 0


# ---------------------------------------------------------------------------
# 2. 数据库失败
# ---------------------------------------------------------------------------

def test_mark_commit_failure_means_zero_vector_deletes(monkeypatch):
    """A. 标记事务提交失败 → 向量删除次数必须为 0。"""
    repo = FakeDocumentRepository([_row(21, 7)])
    repo.fail_commits = {1}
    vectors = FakeVectorStore()
    vectors.seed(21, 7, 5)
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError) as exc:
        _run(DocumentService(repo).delete(21, user_id=7))

    assert exc.value.stage == STAGE_MARK
    assert vectors.delete_calls == []
    assert vectors.count_calls == []
    # 文档没有被标记成删除中，也没有被隔离
    assert repo.committed[21]["status"] == "ready"
    assert not deletion_visibility.is_blocked(21)


def test_final_commit_failure_keeps_document_unretrievable_and_recoverable(monkeypatch):
    """B. 向量已删、最终数据库事务失败 → 仍不可检索、不得恢复 ready、可恢复。"""
    repo = FakeDocumentRepository([_row(22, 7)])
    # commit#1 = 标记；commit#2 = 最终删行
    repo.fail_commits = {2}
    vectors = FakeVectorStore()
    vectors.seed(22, 7, 5)
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError) as exc:
        _run(DocumentService(repo).delete(22, user_id=7))

    assert exc.value.stage == STAGE_ROW
    # 行仍在，且处于删除中（恢复依据保留）
    assert repo.committed[22]["status"] == STATUS_DELETING
    assert repo.committed[22]["status"] != "ready"
    # 仍然不可检索
    assert deletion_visibility.is_blocked(22)
    # 失败留痕只写阶段 + 类型
    assert repo.committed[22]["status_detail"] == f"{STAGE_ROW}:FinalCommitUncertain"

    # 恢复流程可以继续完成
    _install_session(monkeypatch, repo)
    summary = _run(dd.recover_pending_document_deletions())
    assert summary["found"] == 1
    assert summary["completed"] == 1
    assert 22 not in repo.committed


def test_mark_commit_uncertain_rereads_persisted_state(monkeypatch):
    """C-1. 标记提交结果不确定（实际已提交）→ 必须重新读取持久化状态后继续。"""
    repo = FakeDocumentRepository([_row(23, 7)])
    repo.uncertain_commits = {1}
    vectors = FakeVectorStore()
    vectors.seed(23, 7, 2)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(23, user_id=7)) is True
    assert vectors.delete_calls == [(23, 7)]
    assert 23 not in repo.committed


def test_mark_commit_uncertain_but_not_applied_blocks_vector_delete(monkeypatch):
    """C-2. 标记提交结果不确定（实际未提交）→ 绝不能开始删向量。"""
    repo = FakeDocumentRepository([_row(24, 7)])
    repo.fail_commits = {1}
    vectors = FakeVectorStore()
    vectors.seed(24, 7, 2)
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError):
        _run(DocumentService(repo).delete(24, user_id=7))
    assert vectors.delete_calls == []


def test_final_commit_uncertain_rereads_persisted_state(monkeypatch):
    """C-3. 最终删行提交结果不确定 → 重新读取：行已消失即视为完成。"""
    repo = FakeDocumentRepository([_row(25, 7)])
    repo.uncertain_commits = {2}
    vectors = FakeVectorStore()
    vectors.seed(25, 7, 2)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(25, user_id=7)) is True
    assert 25 not in repo.committed


def test_final_delete_statement_error_keeps_row(monkeypatch):
    repo = FakeDocumentRepository([_row(26, 7)])
    repo.final_delete_error = RuntimeError("db down")
    vectors = FakeVectorStore()
    vectors.seed(26, 7, 2)
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError) as exc:
        _run(DocumentService(repo).delete(26, user_id=7))
    assert exc.value.stage == STAGE_ROW
    assert repo.committed[26]["status"] == STATUS_DELETING
    assert deletion_visibility.is_blocked(26)


# ---------------------------------------------------------------------------
# 3. 向量失败
# ---------------------------------------------------------------------------

def test_vector_delete_exception_keeps_recovery_anchor(monkeypatch):
    repo = FakeDocumentRepository([_row(31, 7)])
    vectors = FakeVectorStore()
    vectors.seed(31, 7, 5)
    vectors.delete_errors = [RuntimeError("milvus unavailable")]
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError) as exc:
        _run(DocumentService(repo).delete(31, user_id=7))

    assert exc.value.stage == STAGE_VECTORS
    # 清理未完成 → 恢复依据必须保留
    assert repo.committed[31]["status"] == STATUS_DELETING
    assert repo.committed[31]["status_detail"] == f"{STAGE_VECTORS}:RuntimeError"
    # 文档不能重新进入正常检索
    assert deletion_visibility.is_blocked(31)


def test_vector_delete_timeout_then_retry_completes(monkeypatch):
    repo = FakeDocumentRepository([_row(32, 7)])
    vectors = FakeVectorStore()
    vectors.seed(32, 7, 5)
    vectors.delete_errors = [TimeoutError("milvus timeout")]
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)

    with pytest.raises(DocumentDeletionError):
        _run(DocumentService(repo).delete(32, user_id=7))
    assert repo.committed[32]["status"] == STATUS_DELETING

    summary = _run(dd.recover_pending_document_deletions())
    assert summary["completed"] == 1
    assert 32 not in repo.committed
    assert vectors.store == {}


def test_partial_vector_delete_blocks_final_row_delete(monkeypatch):
    """删除只生效一部分（残留非 0）→ 不得物理删除数据库中的恢复依据。"""
    repo = FakeDocumentRepository([_row(33, 7)])
    vectors = FakeVectorStore()
    vectors.seed(33, 7, 5)
    vectors.residual_after_delete = 2
    _install(monkeypatch, repo, vectors)

    with pytest.raises(DocumentDeletionError) as exc:
        _run(DocumentService(repo).delete(33, user_id=7))

    assert exc.value.stage == STAGE_VECTORS
    assert exc.value.error_type == "ResidualVectors"
    assert repo.committed[33]["status"] == STATUS_DELETING
    assert deletion_visibility.is_blocked(33)


def test_repeated_vector_delete_is_idempotent(monkeypatch):
    repo = FakeDocumentRepository([_row(34, 7)])
    vectors = FakeVectorStore()
    vectors.seed(34, 7, 3)
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)

    assert _run(DocumentService(repo).delete(34, user_id=7)) is True
    # 再跑一次恢复：没有未完成任务，向量删除调用次数不再增加
    before = len(vectors.delete_calls)
    summary = _run(dd.recover_pending_document_deletions())
    assert summary["found"] == 0
    assert len(vectors.delete_calls) == before


def test_vector_delete_never_touches_other_users_vectors(monkeypatch):
    repo = FakeDocumentRepository([_row(35, 7), _row(36, 8)])
    vectors = FakeVectorStore()
    vectors.seed(35, 7, 3)
    vectors.seed(36, 8, 4)
    _install(monkeypatch, repo, vectors)

    assert _run(DocumentService(repo).delete(35, user_id=7)) is True
    assert vectors.store == {(36, 8): 4}


# ---------------------------------------------------------------------------
# 4. 进程中断与恢复
# ---------------------------------------------------------------------------

def test_recovery_continues_marked_but_uncleaned_document(monkeypatch):
    """标记 deleting 之后进程退出 → 重启恢复能发现并继续。"""
    repo = FakeDocumentRepository([_row(41, 7, status=STATUS_DELETING, version=2)])
    vectors = FakeVectorStore()
    vectors.seed(41, 7, 6)
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)

    summary = _run(dd.recover_pending_document_deletions())
    assert summary == {"found": 1, "completed": 1, "failed": 0, "skipped": 0}
    assert 41 not in repo.committed
    assert vectors.store == {}


def test_recovery_continues_after_vectors_already_deleted(monkeypatch):
    """向量已删、删行前进程退出 → 恢复只补做删行，不重复破坏。"""
    repo = FakeDocumentRepository([_row(42, 7, status=STATUS_DELETING, version=2)])
    vectors = FakeVectorStore()
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)

    summary = _run(dd.recover_pending_document_deletions())
    assert summary["completed"] == 1
    assert 42 not in repo.committed
    # 向量删除幂等：没有向量时也安全
    assert vectors.delete_calls == [(42, 7)]


def test_recovery_never_restores_document_to_ready(monkeypatch):
    repo = FakeDocumentRepository([_row(43, 7, status=STATUS_DELETING, version=2)])
    vectors = FakeVectorStore()
    vectors.seed(43, 7, 6)
    vectors.delete_errors = [RuntimeError("milvus down")]
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)

    summary = _run(dd.recover_pending_document_deletions())
    assert summary["failed"] == 1
    assert repo.committed[43]["status"] == STATUS_DELETING
    assert repo.committed[43]["status"] != "ready"
    assert deletion_visibility.is_blocked(43)


def test_recovery_skips_user_under_account_deletion(monkeypatch):
    repo = FakeDocumentRepository([_row(44, 9, status=STATUS_DELETING, version=2)])
    vectors = FakeVectorStore()
    vectors.seed(44, 9, 6)
    _install(monkeypatch, repo, vectors)
    _install_session(monkeypatch, repo)
    deletion_fence.register(9, "token")

    summary = _run(dd.recover_pending_document_deletions())
    assert summary["skipped"] == 1
    assert summary["completed"] == 0
    # 仍然必须被隔离
    assert deletion_visibility.is_blocked(44)
    assert repo.committed[44]["status"] == STATUS_DELETING
    assert vectors.delete_calls == []


def test_sync_visibility_from_db_blocks_all_deleting_documents(monkeypatch):
    repo = FakeDocumentRepository([
        _row(45, 7, status=STATUS_DELETING, version=2),
        _row(46, 7),
    ])
    _install(monkeypatch, repo, FakeVectorStore())
    _install_session(monkeypatch, repo)

    assert _run(dd.sync_visibility_from_db()) == 1
    assert deletion_visibility.is_blocked(45)
    assert not deletion_visibility.is_blocked(46)


# ---------------------------------------------------------------------------
# 5. 并发
# ---------------------------------------------------------------------------

def test_two_concurrent_deletes_clean_only_once(monkeypatch):
    repo = FakeDocumentRepository([_row(51, 7)])
    vectors = FakeVectorStore()
    vectors.seed(51, 7, 4)
    _install(monkeypatch, repo, vectors)

    async def scenario():
        service = DocumentService(repo)
        return await asyncio.gather(
            service.delete(51, user_id=7),
            service.delete(51, user_id=7),
        )

    results = _run(scenario())
    assert sorted(results) == [False, True]
    assert vectors.delete_calls == [(51, 7)]
    assert 51 not in repo.committed


def test_lost_ownership_stops_before_any_destructive_action(monkeypatch):
    """令牌被新执行者接管后，旧执行者不得继续任何破坏性操作。"""
    repo = FakeDocumentRepository([
        _row(52, 7, status=STATUS_DELETING, version=2, delete_token="new-token")
    ])
    vectors = FakeVectorStore()
    vectors.seed(52, 7, 4)
    _install(monkeypatch, repo, vectors)

    service = DocumentDeletionService(repo)
    stale_state = {
        "id": 52,
        "user_id": 7,
        "status": STATUS_DELETING,
        "version": 2,
        "storage_path": None,
        "delete_token": "old-token",
        "delete_attempts": 1,
    }
    with pytest.raises(DocumentDeletionError) as exc:
        _run(service._cleanup(stale_state))

    assert exc.value.stage == STAGE_MARK
    assert exc.value.error_type == "OwnershipLost"
    assert vectors.delete_calls == []
    assert 52 in repo.committed


def test_version_mismatch_stops_before_any_destructive_action(monkeypatch):
    """版本不匹配 → 立即停止，不删向量、不删行。"""
    repo = FakeDocumentRepository([
        _row(53, 7, status=STATUS_DELETING, version=5, delete_token="tok")
    ])
    vectors = FakeVectorStore()
    vectors.seed(53, 7, 4)
    _install(monkeypatch, repo, vectors)

    service = DocumentDeletionService(repo)
    stale_state = {
        "id": 53,
        "user_id": 7,
        "status": STATUS_DELETING,
        "version": 4,
        "storage_path": None,
        "delete_token": "tok",
        "delete_attempts": 1,
    }
    with pytest.raises(DocumentDeletionError) as exc:
        _run(service._cleanup(stale_state))

    assert exc.value.error_type == "OwnershipLost"
    assert vectors.delete_calls == []
    assert 53 in repo.committed


def test_different_users_documents_deleted_concurrently(monkeypatch):
    repo = FakeDocumentRepository([_row(54, 7), _row(55, 8)])
    vectors = FakeVectorStore()
    vectors.seed(54, 7, 2)
    vectors.seed(55, 8, 3)
    _install(monkeypatch, repo, vectors)

    async def scenario():
        service = DocumentService(repo)
        return await asyncio.gather(
            service.delete(54, user_id=7),
            service.delete(55, user_id=8),
        )

    assert _run(scenario()) == [True, True]
    assert sorted(vectors.delete_calls) == [(54, 7), (55, 8)]
    assert repo.committed == {}


# ---------------------------------------------------------------------------
# 6. 重新索引与删除的竞争
# ---------------------------------------------------------------------------

def test_reindex_refuses_document_in_deleting_state(monkeypatch):
    from app.services.ingest_service import DocumentDeletingError, IngestService

    repo = FakeDocumentRepository([_row(61, 7, status=STATUS_DELETING, version=2)])
    _install(monkeypatch, repo, FakeVectorStore())

    with pytest.raises(DocumentDeletingError):
        _run(IngestService(repo).ingest_text(61, user_id=7))


def test_update_refuses_document_in_deleting_state(monkeypatch):
    from app.schemas.documents import DocumentUpdate

    repo = FakeDocumentRepository([_row(62, 7, status=STATUS_DELETING, version=2)])
    _install(monkeypatch, repo, FakeVectorStore())

    result = _run(
        DocumentService(repo).update(
            62, DocumentUpdate(title="x", content="y"), user_id=7
        )
    )
    assert result is None
    assert repo.committed[62]["status"] == STATUS_DELETING
    assert repo.committed[62]["content"] == "c"


def test_update_uses_version_cas(monkeypatch):
    from app.schemas.documents import DocumentUpdate

    repo = FakeDocumentRepository([_row(63, 7, version=3)])
    _install(monkeypatch, repo, FakeVectorStore())

    result = _run(
        DocumentService(repo).update(
            63, DocumentUpdate(title="new", content="body"), user_id=7
        )
    )
    assert result is not None
    assert result.title == "new"
    assert repo.committed[63]["version"] == 4
