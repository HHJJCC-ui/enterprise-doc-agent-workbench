"""阶段一 DEL-03：取消异常留痕与 write_gate 生命周期。

🔴 修复前的两个问题：
  1. `run_purge()` 只捕获 `Exception`，`asyncio.CancelledError`（BaseException）
     直接穿过 → 任务停在 in_progress、owner_token 残留、无 last_error，
     而外部清理可能已经发生。
  2. `permanent_delete()` 的 finally **无条件**解除 fence 并开放 write_gate ——
     失败 / 取消 / 状态未知时 gate 被提前打开。

本文件通过**真实 AccountDeletionService 编排路径**验证：
  数据库状态、stage、vector_progress、fence、write_gate、owner_token、
  外部清理调用次数。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.models.document import STATUS_DELETING
from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
)
from app.services.admin_service import AdminOperationError, AdminService


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class SimpleUser:
    def __init__(self, uid, username, *, is_admin=False, is_active=True):
        self.id = uid
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active
        self.password_hash = "fake"


class FakeTask:
    def __init__(self, tid, user_id, username, payload,
                 status="in_progress", stage="collect"):
        self.id = tid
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
        self._committed = None
        self.fail_mark_failed = False

    def _snap(self):
        return {
            t: (x.status, x.stage, x.attempts, x.last_error, x.owner_token,
                dict(x.payload or {}))
            for t, x in self.tasks.items()
        }

    def on_commit(self):
        self._committed = self._snap()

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

    async def create_task(self, *, user_id, username, payload, owner_token=None):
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

    async def has_owner(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        return bool(task is not None
                    and task.status in ("in_progress", "failed")
                    and task.owner_token == owner_token)

    async def mark_stage(self, task, stage):
        task.stage = stage

    async def mark_failed_by_id(self, task_id, stage, error_type, owner_token=None):
        if self.fail_mark_failed:
            raise RuntimeError("mark_failed 失败")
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
    def __init__(self, document_states=None, events=None):
        self.committed_docs = dict(document_states or {})
        self.working_docs = dict(self.committed_docs)
        self.events = events if events is not None else []
        self.deleted_user_ids: list[int] = []
        self.rows_deleted = False
        self._c_rows = False
        self._c_deleted: list[int] = []
        self.inflight = 0
        self.unknown = 0

    def on_commit(self):
        self.committed_docs = dict(self.working_docs)
        self._c_rows = self.rows_deleted
        self._c_deleted = list(self.deleted_user_ids)

    def on_rollback(self):
        self.working_docs = dict(self.committed_docs)
        self.rows_deleted = self._c_rows
        self.deleted_user_ids = list(self._c_deleted)

    async def collect_ownership(self, user_id):
        return {
            "document_ids": sorted(self.working_docs),
            "thread_ids": [], "storage_paths": [],
        }

    async def delete_owned_rows(self, user_id):
        self.events.append(("mysql_delete", user_id))
        self.deleted_user_ids.append(user_id)
        self.rows_deleted = True
        self.working_docs.clear()

    async def count_inflight_requests(self, user_id):
        return self.inflight

    async def classify_inflight_requests(self, user_id):
        return {"executing": self.inflight, "unknown": self.unknown}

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
        return sorted(d for d, s in self.working_docs.items() if s == STATUS_DELETING)


class FakeUserRepo:
    def __init__(self, users, data_repo, events=None):
        self.users = {u.id: u for u in users}
        self.data_repo = data_repo
        self.task_repo = None
        self.events = events if events is not None else []
        self.commits = 0
        self.rollbacks = 0
        self.fail_rollback = False

    async def lock_all_users(self):
        return None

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
        self.events.append(("commit", self.commits))
        self.data_repo.on_commit()
        if self.task_repo is not None:
            self.task_repo.on_commit()

    async def rollback(self):
        self.rollbacks += 1
        if self.fail_rollback:
            raise RuntimeError("rollback 失败")
        self.data_repo.on_rollback()
        if self.task_repo is not None:
            self.task_repo.on_rollback()


class StrictFakeCleaner:
    """🔴 显式标识的 Fake：实现严格向量协议，可在任意阶段注入取消。"""

    def __init__(self, events=None, cancel_at=None):
        self.events = events if events is not None else []
        self.vector_calls: list[tuple[int, int]] = []
        self.cancel_at = cancel_at or set()

    def _maybe_cancel(self, point: str):
        if point in self.cancel_at:
            raise asyncio.CancelledError(f"cancel at {point}")

    async def delete_evidence_snapshots(self, user_id):
        self.events.append(("evidence", user_id))
        self._maybe_cancel("evidence")
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        for document_id in document_ids:
            doc_id = int(document_id)
            self.vector_calls.append((doc_id, int(user_id)))
            self.events.append(("delete_vectors", doc_id, int(user_id)))
            self._maybe_cancel(f"vector:{doc_id}")
        return {"cleaned": [int(d) for d in document_ids], "residual": 0}

    async def delete_files(self, user_id, storage_paths):
        self.events.append(("files", user_id))
        self._maybe_cancel("files")

    async def delete_redis_keys(self, user_id):
        self.events.append(("redis", user_id))
        self._maybe_cancel("redis")
        return REDIS_CLEANED

    async def delete_checkpoints(self, thread_ids):
        self.events.append(("checkpoint", list(thread_ids)))
        self._maybe_cancel("checkpoint")

    async def count_vectors(self, ids):
        return 0

    async def count_redis_keys(self, uid):
        return 0

    async def count_files(self, uid):
        return 0


def _build(users, *, document_states=None, cancel_at=None, events=None):
    events = events if events is not None else []
    actor = next((u for u in users if u.is_admin and u.is_active),
                 SimpleUser(1, "admin", is_admin=True))
    data_repo = FakeDataRepo(document_states, events)
    user_repo = FakeUserRepo(users, data_repo, events)
    task_repo = FakeTaskRepo()
    user_repo.task_repo = task_repo
    cleaner = StrictFakeCleaner(events, cancel_at)
    deletion = AccountDeletionService(user_repo, task_repo, data_repo, cleaner)
    service = AdminService(user_repo, deletion_service=deletion,
                           deletion_repo=task_repo)
    return service, user_repo, task_repo, data_repo, cleaner, actor


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


# ---------------------------------------------------------------------------
# 1. 各阶段取消：必须留痕 + 保持 fail closed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cancel_at", [
    {"evidence"},
    {"files"},
    {"redis"},
    {"checkpoint"},
    {"vector:10"},
])
def test_cancellation_at_each_stage_leaves_trace_and_keeps_gate_closed(cancel_at):
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}, cancel_at=cancel_at
    )

    with pytest.raises((asyncio.CancelledError, AdminOperationError, BaseException)):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    # 🔴 必须留痕：不能停在 in_progress
    assert task.status == "failed", cancel_at
    assert task.last_error, cancel_at
    assert "CancelledError" in task.last_error or "_CancelledMarker" in task.last_error
    # 🔴 不得物理删除恢复依据
    assert not data_repo.rows_deleted, cancel_at
    assert data_repo.deleted_user_ids == [], cancel_at
    # 🔴 账号保持停用
    assert victim.is_active is False, cancel_at
    # 🔴 文档保持 deleting
    assert data_repo.committed_docs.get(10) == STATUS_DELETING, cancel_at
    # 🔴 gate 与 fence 保持关闭（fail closed）
    assert deletion_fence.is_fenced(2), cancel_at
    assert write_gate.is_closed(2), cancel_at


def test_cancellation_preserves_completed_vector_progress():
    """🔴 已提交的逐篇进度不得因取消而丢失。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, _c, _a = _build(
        [actor, victim],
        document_states={10: "ready", 11: "ready"},
        cancel_at={"vector:11"},
    )

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    progress = task.payload.get("vector_progress", {})
    # 第一篇已完成并提交
    assert progress.get("10") == "cleaned"
    assert progress.get("11") != "cleaned"
    assert not data_repo.rows_deleted


def test_cancellation_after_vector_progress_commit_keeps_progress():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, _dr, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}, cancel_at={"files"}
    )

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.payload.get("vector_progress", {}).get("10") == "cleaned"
    assert task.status == "failed"


# ---------------------------------------------------------------------------
# 2. 正常完成才开放 gate
# ---------------------------------------------------------------------------

def test_successful_delete_opens_gate_and_clears_fence():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    task = _run(service.permanent_delete_user(actor, 2))

    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    assert not deletion_fence.is_fenced(2)
    assert not write_gate.is_closed(2)


def test_stage_failure_keeps_gate_closed():
    """🔴 阶段失败（非取消）同样不得提前开放 gate。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    async def boom(user_id, storage_paths):
        raise RuntimeError("files 失败")

    cleaner.delete_files = boom

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    assert not data_repo.rows_deleted
    assert deletion_fence.is_fenced(2)
    assert write_gate.is_closed(2)


# ---------------------------------------------------------------------------
# 3. 旧 owner 不得影响新 owner
# ---------------------------------------------------------------------------

def test_old_owner_cancellation_does_not_lift_new_owner_fence():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, _dr, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    _, task, token_a = _run(service.deletion_service.start(actor, 2))
    # 新执行者接管（提交到 fake 的持久化快照，避免被后续 rollback 还原）
    _run(task_repo.reset_owner(task, "b" * 32))
    _run(service.deletion_service.user_repo.commit())
    deletion_fence.register(2, "b" * 32, takeover=True)
    write_gate.close(2)

    # 旧执行者被取消
    async def scenario():
        try:
            await service.deletion_service.run_purge(task, token_a)
        except BaseException:
            pass

    _run(scenario())

    # 🔴 旧 owner 的取消留痕不得覆盖新 owner（CAS 校验 owner_token）
    task_row = task_repo.tasks[task.id]
    assert task_row.owner_token == "b" * 32
    assert task_row.status == "in_progress"
    # 🔴 新 owner 的 fence 与 gate 不受影响
    assert deletion_fence.owner_token_of(2) == "b" * 32
    assert write_gate.is_closed(2)


# ---------------------------------------------------------------------------
# 4. 留痕本身失败 / 数据库不可用
# ---------------------------------------------------------------------------

def test_failure_recording_failure_does_not_open_gate():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, user_repo, task_repo, _dr, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )
    task_repo.fail_mark_failed = True

    async def boom(user_id, storage_paths):
        raise RuntimeError("files 失败")

    service.deletion_service.cleaner.delete_files = boom

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    # 留痕失败也必须保持 fail closed
    assert deletion_fence.is_fenced(2)
    assert write_gate.is_closed(2)


def test_rollback_failure_during_cancellation_does_not_crash(monkeypatch):
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, user_repo, task_repo, _dr, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}, cancel_at={"files"}
    )
    user_repo.fail_rollback = True

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    # 回滚失败不覆盖取消语义；仍然 fail closed
    assert deletion_fence.is_fenced(2)
    assert write_gate.is_closed(2)


# ---------------------------------------------------------------------------
# 5. 管理员重试可恢复
# ---------------------------------------------------------------------------

def test_admin_retry_recovers_after_cancellation():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}, cancel_at={"files"}
    )

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    assert task.owner_token is None

    # 重试：清理器恢复
    cleaner.cancel_at = set()
    done = _run(service.permanent_delete_user(actor, 2))
    assert done.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    assert not deletion_fence.is_fenced(2)
    assert not write_gate.is_closed(2)


# ---------------------------------------------------------------------------
# 6. 与 AGT-04 普通停用 fence 不互相解除
# ---------------------------------------------------------------------------

def test_deactivation_fence_is_not_lifted_by_failed_permanent_delete():
    from app.services.admin_service import DEACTIVATION_FENCE_TOKEN

    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim", is_active=False)
    service, _ur, _tr, _dr, _c, _a = _build(
        [actor, victim], document_states={10: STATUS_DELETING}, cancel_at={"files"}
    )

    # 先有普通停用注册的 fence
    deletion_fence.register(2, DEACTIVATION_FENCE_TOKEN)
    write_gate.close(2)

    with pytest.raises(BaseException):
        _run(service.permanent_delete_user(actor, 2))

    # 🔴 永久删除失败不得把普通停用的 fence 解除，也不得开放 gate
    assert deletion_fence.is_fenced(2)
    assert write_gate.is_closed(2)
