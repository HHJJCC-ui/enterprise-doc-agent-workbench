"""账号永久删除与向量一致性（DEL 收尾，原 RAG-01 遗留 P1）。

🔴 修复前的真实顺序（漏洞）：
    run_purge() 在**同一个事务窗口**内先执行 Milvus 删除，随后删除 MySQL 行，
    最后才 commit 一次。最终提交失败 / 进程退出 → 整个窗口回滚，
    用户行与文档行恢复，但向量已经被删除且无法回滚 ——
    出现「数据库显示正常、向量已丢失」且无法恢复。

🔴 修复后的不变量（本文件逐条验证）：
    1. 账号删除状态（任务 + 文档 deleting）必须**先提交**，之后才允许任何外部副作用；
    2. 向量按 document_id **且** user_id 逐篇删除，删除后复核残留；
    3. 残留非零 / 任一篇失败 → 不得进入最终物理删除，恢复依据必须保留；
    4. 每个破坏性操作前复核执行权（owner_token）与文档状态；
    5. 账号删除中的文档不可检索、不可更新、不可重新索引。

全部使用 Fake VectorStore / 内存 Fake Repository，不连接真实 Milvus 与数据库。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.models.document import STATUS_DELETING
from app.models.user_deletion import STAGE_ISOLATE, STAGE_MILVUS
from app.rag import deletion_visibility
from app.services import deletion_fence, document_lock, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
    ExternalCleanupError,
    StrictExternalCleaner,
)
from app.services.admin_service import AdminOperationError, AdminService


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class SimpleUser:
    def __init__(self, user_id, username, *, is_admin=False, is_active=True):
        self.id = user_id
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active
        self.password_hash = "fake-hash"


class FakeTask:
    def __init__(self, task_id, user_id, username, payload,
                 status="in_progress", stage="collect"):
        self.id = task_id
        self.user_id = user_id
        self.username = username
        self.payload = payload
        self.status = status
        self.stage = stage
        self.attempts = 1
        self.last_error = None
        self.owner_token = None


class FakeTaskRepo:
    def __init__(self):
        self.tasks: dict[int, FakeTask] = {}
        self._next = 1
        self._committed: dict | None = None

    # ---- 事务钩子：真实库回滚会撤销 mark_completed / mark_stage ----
    def _snapshot(self) -> dict:
        return {
            tid: (t.status, t.stage, t.attempts, t.last_error, t.owner_token,
                  dict(t.payload or {}))
            for tid, t in self.tasks.items()
        }

    def on_commit(self):
        self._committed = self._snapshot()

    def on_rollback(self):
        if self._committed is None:
            return
        for tid, snap in self._committed.items():
            task = self.tasks.get(tid)
            if task is None:
                continue
            (task.status, task.stage, task.attempts,
             task.last_error, task.owner_token, payload) = snap
            task.payload = dict(payload)

    async def get_active(self, user_id):
        for t in sorted(self.tasks.values(), key=lambda x: x.id, reverse=True):
            if t.user_id == user_id and t.status in ("in_progress", "failed"):
                return t
        return None

    async def has_active(self, user_id):
        return await self.get_active(user_id) is not None

    async def has_active_for_update(self, user_id):
        # 🔴 DEL-04：锁内判定必须走锁定读；Fake 语义与 has_active 相同。
        return await self.get_active(user_id) is not None

    async def create_task(self, *, user_id, username, payload, owner_token=None):
        if any(t.user_id == user_id and t.status in ("in_progress", "failed")
               for t in self.tasks.values()):
            from sqlalchemy.exc import IntegrityError
            raise IntegrityError("uq_user_deletions_active_lock", {}, Exception("dup"))
        task = FakeTask(self._next, user_id, username, payload)
        task.owner_token = owner_token
        self._next += 1
        self.tasks[task.id] = task
        return task

    async def claim_task(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        if task is None or task.status not in ("in_progress", "failed"):
            return False
        if task.owner_token not in (None, owner_token):
            return False
        task.owner_token = owner_token
        task.status = "in_progress"
        return True

    async def reset_owner(self, task, owner_token=None):
        task.owner_token = owner_token

    async def get_owner_token(self, task_id):
        task = self.tasks.get(task_id)
        return task.owner_token if task else None

    async def has_owner(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        return bool(task is not None
                    and task.status in ("in_progress", "failed")
                    and task.owner_token == owner_token)

    async def release_owner(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        if task and task.owner_token == owner_token and task.status in ("in_progress", "failed"):
            task.owner_token = None
            return True
        return False

    async def mark_stage(self, task, stage):
        task.stage = stage

    async def mark_failed_by_id(self, task_id, stage, error_type, owner_token=None):
        task = self.tasks.get(task_id)
        if task is None or task.status not in ("in_progress", "failed"):
            return False
        if owner_token is not None and task.owner_token != owner_token:
            return False
        task.status = "failed"
        task.last_error = f"{stage}:{error_type}"
        task.attempts += 1
        task.owner_token = None
        return True

    async def mark_completed(self, task):
        task.status = "completed"
        task.stage = "done"
        task.owner_token = None


class FakeDataRepo:
    """带事务语义的账号数据仓库（working / committed 双份状态）。"""

    def __init__(self, document_states=None, ownership=None, events=None):
        self.committed_docs: dict[int, str] = dict(document_states or {})
        self.working_docs: dict[int, str] = dict(self.committed_docs)
        self.ownership = ownership or {
            "document_ids": sorted(self.committed_docs),
            "thread_ids": ["u2:t1"],
            "storage_paths": [],
        }
        self.events = events if events is not None else []
        self.deleted_user_ids: list[int] = []
        self.rows_deleted = False
        self._committed_rows_deleted = False
        self._committed_deleted_user_ids: list[int] = []
        self.inflight = 0
        self.unknown = 0

    # ---- 事务钩子（由 FakeUserRepo 调用）----
    def on_commit(self):
        self.committed_docs = dict(self.working_docs)
        self._committed_rows_deleted = self.rows_deleted
        self._committed_deleted_user_ids = list(self.deleted_user_ids)

    def on_rollback(self):
        self.working_docs = dict(self.committed_docs)
        self.rows_deleted = self._committed_rows_deleted
        self.deleted_user_ids = list(self._committed_deleted_user_ids)

    async def collect_ownership(self, user_id):
        return dict(self.ownership)

    async def delete_owned_rows(self, user_id):
        self.events.append(("mysql_delete", user_id))
        self.deleted_user_ids.append(user_id)
        self.rows_deleted = True
        self.working_docs.clear()

    async def count_inflight_requests(self, user_id):
        return self.inflight

    async def classify_inflight_requests(self, user_id):
        return {"executing": self.inflight, "unknown": self.unknown}

    # ---- 账号删除一致性：文档批量隔离 ----
    async def mark_documents_deleting(self, user_id):
        ids = sorted(self.working_docs)
        for doc_id in ids:
            if self.working_docs[doc_id] != STATUS_DELETING:
                self.working_docs[doc_id] = STATUS_DELETING
                self.events.append(("mark_deleting", doc_id))
        return ids

    async def get_document_status(self, document_id, user_id):
        return self.working_docs.get(int(document_id))

    async def list_deleting_document_ids(self, user_id):
        return sorted(
            doc_id for doc_id, status in self.working_docs.items()
            if status == STATUS_DELETING
        )


class FakeUserRepo:
    def __init__(self, users, data_repo: FakeDataRepo, events=None):
        self.users = {u.id: u for u in users}
        self.data_repo = data_repo
        self.task_repo: FakeTaskRepo | None = None
        self.events = events if events is not None else []
        self.commits = 0
        self.rollbacks = 0
        self.lock_calls = 0
        self.fail_commits: set[int] = set()
        self.uncertain_commits: set[int] = set()

    async def lock_all_users(self):
        self.lock_calls += 1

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
        self.commits += 1
        n = self.commits
        self.events.append(("commit", n))
        if n in self.fail_commits:
            raise RuntimeError("commit_failed")
        self.data_repo.on_commit()
        if self.task_repo is not None:
            self.task_repo.on_commit()
        if n in self.uncertain_commits:
            raise RuntimeError("commit_outcome_unknown")

    async def rollback(self):
        self.rollbacks += 1
        self.events.append(("rollback", self.rollbacks))
        self.data_repo.on_rollback()
        if self.task_repo is not None:
            self.task_repo.on_rollback()

    async def list_page(self, offset, limit):
        return list(self.users.values())[offset:offset + limit], len(self.users)

    async def admin_summary(self):
        return {"total": len(self.users), "active": 1, "admins": 1, "inactive": 0}


class StrictFakeCleaner:
    """🔴 显式标识的 Fake：实现严格逐篇向量清理协议，不触碰真实 Milvus。"""

    def __init__(self, events=None, document_states=None):
        self.events = events if events is not None else []
        self.vector_calls: list[tuple[int, int]] = []
        self.file_calls: list[int] = []
        self.checkpoint_calls: list[list[str]] = []
        self.evidence_calls: list[int] = []
        self.redis_calls: list[int] = []
        # (document_id) -> 残留条数；默认 0
        self.residual: dict[int, int] = {}
        self.fail_on_document: dict[int, BaseException] = {}
        self.fail_count: dict[int, BaseException] = {}
        self.fail_files = False

    async def delete_evidence_snapshots(self, user_id):
        self.evidence_calls.append(user_id)
        self.events.append(("evidence", user_id))
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        for document_id in document_ids:
            doc_id = int(document_id)
            self.vector_calls.append((doc_id, int(user_id)))
            self.events.append(("delete_vectors", doc_id, int(user_id)))
            if doc_id in self.fail_on_document:
                raise self.fail_on_document.pop(doc_id)
            if doc_id in self.fail_count:
                raise self.fail_count.pop(doc_id)
        residual = sum(int(self.residual.get(int(d), 0)) for d in document_ids)
        return {"cleaned": [int(d) for d in document_ids], "residual": residual}

    async def delete_files(self, user_id, storage_paths):
        if self.fail_files:
            raise RuntimeError("files failure")
        self.file_calls.append(user_id)
        self.events.append(("files", user_id))

    async def delete_redis_keys(self, user_id):
        self.redis_calls.append(user_id)
        self.events.append(("redis", user_id))
        return REDIS_CLEANED

    async def delete_checkpoints(self, thread_ids):
        self.checkpoint_calls.append(list(thread_ids))
        self.events.append(("checkpoint", list(thread_ids)))

    async def count_vectors(self, ids):
        return 0

    async def count_redis_keys(self, uid):
        return 0

    async def count_files(self, uid):
        return 0


def _build(users, *, document_states=None, ownership=None, events=None):
    events = events if events is not None else []
    actor = next((u for u in users if u.is_admin and u.is_active),
                 SimpleUser(1, "admin", is_admin=True))
    data_repo = FakeDataRepo(document_states, ownership, events)
    user_repo = FakeUserRepo(users, data_repo, events)
    task_repo = FakeTaskRepo()
    user_repo.task_repo = task_repo
    cleaner = StrictFakeCleaner(events)
    deletion = AccountDeletionService(user_repo, task_repo, data_repo, cleaner)
    service = AdminService(user_repo, deletion_service=deletion,
                           deletion_repo=task_repo)
    return service, user_repo, task_repo, data_repo, cleaner, actor


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    document_lock.reset_for_test()
    deletion_visibility.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    document_lock.reset_for_test()
    deletion_visibility.reset_for_test()


def _kinds(events):
    return [e[0] for e in events]


# ---------------------------------------------------------------------------
# 1. 正常账号删除
# ---------------------------------------------------------------------------

def test_user_without_documents_completes():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={}
    )
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    assert cleaner.vector_calls == []
    # 审计 / 恢复记录保留
    assert task_repo.tasks[task.id].status == "completed"


def test_single_document_user_cleans_with_owner_scope():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    # 🔴 必须同时限定 document_id 与 user_id
    assert cleaner.vector_calls == [(10, 2)]
    assert data_repo.deleted_user_ids == [2]


def test_multi_document_user_cleans_each_document():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready", 12: "failed"}
    )
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert sorted(cleaner.vector_calls) == [(10, 2), (11, 2), (12, 2)]
    assert data_repo.deleted_user_ids == [2]


def test_isolation_state_is_committed_before_any_external_side_effect():
    """🔴 核心不变量：文档 deleting 标记提交成功之前，不得有任何外部副作用。"""
    events: list = []
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, _dr, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}, events=events
    )
    _run(service.permanent_delete_user(actor, 2))

    kinds = _kinds(events)
    mark_index = kinds.index("mark_deleting")
    # 标记之后必须先有一次 commit，才允许出现任何外部清理
    commits_after_mark = [
        i for i, k in enumerate(kinds)
        if k == "commit" and i > mark_index
    ]
    assert commits_after_mark, "隔离标记之后必须提交"
    first_external = min(
        i for i, k in enumerate(kinds)
        if k in ("evidence", "delete_vectors", "files", "redis", "checkpoint")
    )
    assert commits_after_mark[0] < first_external
    # 最终物理删除必须在所有外部清理之后
    assert kinds.index("mysql_delete") > kinds.index("checkpoint")


def test_documents_are_isolated_in_visibility_registry():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, _dr, _c, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )
    _run(service.permanent_delete_user(actor, 2))
    assert deletion_visibility.is_blocked(10)
    assert deletion_visibility.is_blocked(11)


# ---------------------------------------------------------------------------
# 2. 首次状态提交失败
# ---------------------------------------------------------------------------

def test_first_state_commit_failure_touches_no_external_resource():
    """准备/隔离事务提交失败 → Milvus 0 次、文件 0 次、用户保持原安全状态。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    # start() 提交 1 次；run_purge 的隔离提交是第 2 次
    user_repo.fail_commits = {2}

    with pytest.raises(AdminOperationError) as exc:
        _run(service.permanent_delete_user(actor, 2))
    assert exc.value.status_code == 500

    assert cleaner.vector_calls == []
    assert cleaner.file_calls == []
    assert cleaner.evidence_calls == []
    assert cleaner.checkpoint_calls == []
    assert data_repo.deleted_user_ids == []
    assert not data_repo.rows_deleted
    # 文档没有被标记（事务回滚），也没有被隔离
    assert data_repo.committed_docs[10] == "ready"
    assert not deletion_visibility.is_blocked(10)
    # 任务留痕保留，可重试
    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    assert (task.last_error or "").startswith(f"{STAGE_ISOLATE}:")


def test_uncertain_first_commit_still_isolates_persisted_documents():
    """提交结果不确定（实际已提交）→ 必须重新读取并把已标记文档立即隔离。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, user_repo, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    user_repo.uncertain_commits = {2}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    # 数据库里文档确实已是 deleting，内存隔离必须跟上
    assert data_repo.committed_docs[10] == STATUS_DELETING
    assert deletion_visibility.is_blocked(10)
    assert cleaner.vector_calls == []
    assert data_repo.deleted_user_ids == []


# ---------------------------------------------------------------------------
# 3. 向量删除失败
# ---------------------------------------------------------------------------

def test_second_document_failure_keeps_account_unusable_and_recoverable():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )
    cleaner.fail_on_document = {11: RuntimeError("milvus unavailable")}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    # 账号不能恢复活跃
    assert victim.is_active is False
    # 未清理的文档保持不可检索
    assert deletion_visibility.is_blocked(10)
    assert deletion_visibility.is_blocked(11)
    # 不得提前物理删除仍需要恢复依据的行
    assert not data_repo.rows_deleted
    assert data_repo.deleted_user_ids == []
    # 任务保留
    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    assert (task.last_error or "").startswith(f"{STAGE_MILVUS}:")
    # 第一篇的进度已持久化
    assert task.payload.get("vector_progress", {}).get("10") == "cleaned"


def test_residual_vectors_block_final_delete():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    cleaner.residual = {10: 3}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    assert not data_repo.rows_deleted
    assert data_repo.deleted_user_ids == []
    assert deletion_visibility.is_blocked(10)
    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"


def test_count_query_failure_blocks_final_delete():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    cleaner.fail_count = {10: TimeoutError("milvus timeout")}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))
    assert not data_repo.rows_deleted


def test_retry_after_vector_failure_completes():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )
    cleaner.fail_on_document = {11: RuntimeError("milvus unavailable")}
    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    # 已完成的进度不重复执行
    assert cleaner.vector_calls.count((10, 2)) == 1


def test_never_deletes_other_users_vectors():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    other = SimpleUser(3, "other")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim, other], document_states={10: "ready"}
    )
    _run(service.permanent_delete_user(actor, 2))
    assert cleaner.vector_calls == [(10, 2)]
    assert all(uid == 2 for _doc, uid in cleaner.vector_calls)
    assert other.is_active is True


# ---------------------------------------------------------------------------
# 4. 最终数据库事务失败
# ---------------------------------------------------------------------------

def test_final_transaction_failure_keeps_task_and_never_restores_account():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    original_commit = user_repo.commit

    async def flaky_commit():
        # 最终事务的判据：业务行已经执行删除
        if data_repo.rows_deleted:
            await user_repo.rollback()
            raise RuntimeError("final commit failed")
        return await original_commit()

    user_repo.commit = flaky_commit

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    assert victim.is_active is False
    assert not data_repo.rows_deleted
    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    # 文档不会恢复为 ready
    assert data_repo.committed_docs.get(10) != "ready"
    assert deletion_visibility.is_blocked(10)

    # 重启 / 重试后可以继续完成最终清理
    user_repo.commit = original_commit
    done = _run(service.permanent_delete_user(actor, 2))
    assert done.status == "completed"
    assert data_repo.deleted_user_ids == [2]


# ---------------------------------------------------------------------------
# 5. 进程中断与恢复
# ---------------------------------------------------------------------------

def test_recovery_resumes_when_task_left_in_progress():
    """进程在隔离提交之后退出：任务仍在、文档已 deleting、向量未清理。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim", is_active=False)
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: STATUS_DELETING}
    )
    task_repo.tasks[1] = FakeTask(
        1, 2, "victim",
        {"document_ids": [10], "thread_ids": [], "storage_paths": []},
        status="in_progress", stage=STAGE_ISOLATE,
    )
    task_repo._next = 2

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert cleaner.vector_calls == [(10, 2)]
    assert data_repo.deleted_user_ids == [2]


def test_recovery_resumes_after_partial_vector_cleanup():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim", is_active=False)
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: STATUS_DELETING, 11: STATUS_DELETING}
    )
    task_repo.tasks[1] = FakeTask(
        1, 2, "victim",
        {
            "document_ids": [10, 11],
            "thread_ids": [],
            "storage_paths": [],
            "vector_progress": {"10": "cleaned"},
        },
        status="failed", stage="isolate",
    )
    task_repo._next = 2

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    # 已清理的文档不再重复删除
    assert cleaner.vector_calls == [(11, 2)]


def test_recovery_never_restores_account_to_active():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim", is_active=False)
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: STATUS_DELETING}
    )
    task_repo.tasks[1] = FakeTask(
        1, 2, "victim",
        {"document_ids": [10], "thread_ids": [], "storage_paths": []},
        status="failed", stage="isolate",
    )
    task_repo._next = 2
    cleaner.residual = {10: 2}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    assert victim.is_active is False
    assert not data_repo.rows_deleted
    assert deletion_visibility.is_blocked(10)


# ---------------------------------------------------------------------------
# 6. 并发与 fencing
# ---------------------------------------------------------------------------

def test_lost_ownership_stops_before_isolation_and_external_cleanup():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    _, task, token_a = _run(service.deletion_service.start(actor, 2))
    _run(task_repo.reset_owner(task, "b" * 32))

    with pytest.raises(AdminOperationError) as exc:
        _run(service.deletion_service.run_purge(task, token_a))
    assert exc.value.status_code == 409
    assert cleaner.vector_calls == []
    assert cleaner.evidence_calls == []
    assert data_repo.deleted_user_ids == []
    # 旧执行者不得标记文档
    assert data_repo.committed_docs[10] == "ready"


def test_two_workers_cannot_both_clean():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    _, task, token_a = _run(service.deletion_service.start(actor, 2))
    _run(task_repo.reset_owner(task, "b" * 32))

    assert _run(task_repo.claim_task(task.id, token_a)) is False
    assert _run(task_repo.claim_task(task.id, "b" * 32)) is True


def test_two_different_users_do_not_cross_delete():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim_a = SimpleUser(2, "a")
    victim_b = SimpleUser(3, "b")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim_a, victim_b], document_states={10: "ready"}
    )
    _run(service.permanent_delete_user(actor, 2))
    assert cleaner.vector_calls == [(10, 2)]
    assert data_repo.deleted_user_ids == [2]
    assert victim_b.is_active is True


def test_ownership_is_rechecked_before_every_document():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )

    original_has_owner = task_repo.has_owner
    state = {"n": 0}

    async def losing_owner(task_id, owner_token):
        state["n"] += 1
        if state["n"] >= 4:   # 前几次是阶段级复查，之后是逐篇复查
            return False
        return await original_has_owner(task_id, owner_token)

    task_repo.has_owner = losing_owner

    with pytest.raises(AdminOperationError) as exc:
        _run(service.permanent_delete_user(actor, 2))
    assert exc.value.status_code == 409
    assert data_repo.deleted_user_ids == []


def test_unexpected_document_state_stops_destructive_work():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    original = data_repo.get_document_status

    async def weird(document_id, user_id):
        return "pending"   # 既不是 deleting 也不是不存在

    data_repo.get_document_status = weird

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    assert cleaner.vector_calls == []
    assert not data_repo.rows_deleted
    data_repo.get_document_status = original


def test_document_row_already_deleted_is_skipped_idempotently():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    async def gone(document_id, user_id):
        return None   # 并发的单篇删除流程已删行（且已确认向量清理）

    data_repo.get_document_status = gone

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert cleaner.vector_calls == []
    assert data_repo.deleted_user_ids == [2]


# ---------------------------------------------------------------------------
# 7. 与 RAG-01 的联动
# ---------------------------------------------------------------------------

def test_isolated_documents_cannot_be_updated_or_reindexed():
    """账号删除把文档标记为 deleting 之后，RAG-01 的状态机必须拒绝写入。"""
    from app.repositories.document_repository import DocumentRepository
    from app.schemas.documents import DocumentUpdate
    from app.services.document_service import DocumentService
    from app.services.ingest_service import DocumentDeletingError, IngestService

    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    # 只跑到隔离提交为止：直接调用准备阶段
    _, task, token = _run(service.deletion_service.start(actor, 2))
    _run(service.deletion_service._prepare_and_isolate(task, int(task.id), 2, token))
    assert data_repo.committed_docs[10] == STATUS_DELETING

    class _Repo(DocumentRepository):
        def __init__(self, states):
            self.states = states

        async def get_for_user(self, document_id, user_id):
            status = self.states.get(int(document_id))
            if status is None:
                return None
            return SimpleNamespace(
                id=int(document_id), user_id=int(user_id), status=status,
                version=2, storage_path=None, title="t", content="c",
                status_detail=None, delete_token=None, delete_attempts=0,
            )

    repo = _Repo(data_repo.committed_docs)
    assert _run(
        DocumentService(repo).update(
            10, DocumentUpdate(title="x", content="y"), user_id=2
        )
    ) is None
    with pytest.raises(DocumentDeletingError):
        _run(IngestService(repo).ingest_text(10, user_id=2))


def test_strict_cleaner_is_production_default():
    """生产默认清理器必须实现逐篇 + owner 限定 + 残留复核协议。"""
    service = AccountDeletionService(
        FakeUserRepo([], FakeDataRepo()), FakeTaskRepo(), FakeDataRepo()
    )
    assert isinstance(service.cleaner, StrictExternalCleaner)
    assert hasattr(service.cleaner, "delete_vectors_for_user")
