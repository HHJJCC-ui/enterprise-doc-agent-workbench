"""账号永久删除：清理器 DI 防降级（强制严格向量清理协议）。

🔴 修复前的降级路径：
    `AccountDeletionService._clean_vectors()` 用
    `getattr(self.cleaner, "delete_vectors_for_user", None)` 判断，
    缺失时**自动退回** `delete_vectors(document_ids)` ——
    旧协议没有 owner 限定、没有删除后残留复核，
    却会继续走完 B 段并进入 C 段物理删除。

🔴 修复后的不变量（本文件逐条验证）：
    1. 生产默认 DI 始终装配 `StrictExternalCleaner`；
    2. 任何不满足严格协议的清理器一律 fail closed；
    3. 拒绝发生在**任何状态变更与外部副作用之前**（start 入口）；
    4. 不合规清理器不会触发任何向量删除；
    5. 严格协议必须传入 user_id、逐篇处理、删除后复核残留；
    6. 残留非零 / 残留未知 → 不得进入 C 段；
    7. 中途失败时已完成文档的进度仍然保留，重试不丢失。

🔴 不存在任何 TEST_MODE / 环境变量开关可以在生产中绕过严格协议。
"""
from __future__ import annotations

import asyncio

import pytest

from app.models.document import STATUS_DELETING
from app.rag import deletion_visibility
from app.services import deletion_fence, document_lock, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
    CleanerProtocolError,
    DefaultExternalCleaner,
    StrictExternalCleaner,
    StrictVectorCleaner,
    assert_strict_vector_cleaner,
)
from app.services.admin_service import AdminOperationError, AdminService


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

# 区分「未设置覆盖」与「覆盖为 None」的哨兵。
_NO_OVERRIDE = object()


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
        self._committed = None

    def _snapshot(self):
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
    def __init__(self, document_states=None, events=None):
        self.committed_docs = dict(document_states or {})
        self.working_docs = dict(self.committed_docs)
        self.events = events if events is not None else []
        self.deleted_user_ids: list[int] = []
        self.rows_deleted = False
        self._committed_rows_deleted = False
        self._committed_deleted_user_ids: list[int] = []
        self.inflight = 0
        self.unknown = 0

    def on_commit(self):
        self.committed_docs = dict(self.working_docs)
        self._committed_rows_deleted = self.rows_deleted
        self._committed_deleted_user_ids = list(self.deleted_user_ids)

    def on_rollback(self):
        self.working_docs = dict(self.committed_docs)
        self.rows_deleted = self._committed_rows_deleted
        self.deleted_user_ids = list(self._committed_deleted_user_ids)

    async def collect_ownership(self, user_id):
        return {
            "document_ids": sorted(self.working_docs),
            "thread_ids": [],
            "storage_paths": [],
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
        return sorted(
            doc_id for doc_id, status in self.working_docs.items()
            if status == STATUS_DELETING
        )


class FakeUserRepo:
    def __init__(self, users, data_repo, events=None):
        self.users = {u.id: u for u in users}
        self.data_repo = data_repo
        self.task_repo = None
        self.events = events if events is not None else []
        self.commits = 0
        self.rollbacks = 0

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
        self.data_repo.on_rollback()
        if self.task_repo is not None:
            self.task_repo.on_rollback()

    async def list_page(self, offset, limit):
        return list(self.users.values())[offset:offset + limit], len(self.users)

    async def admin_summary(self):
        return {"total": len(self.users), "active": 1, "admins": 1, "inactive": 0}


class StrictFakeCleaner:
    """🔴 显式标识的 Fake：实现严格协议，不触碰真实 Milvus。"""

    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.delete_calls: list[tuple[int, int]] = []
        self.count_calls: list[tuple[int, int]] = []
        self.residual: dict[int, int] = {}
        self.fail_on_document: dict[int, BaseException] = {}
        self.return_override: object = _NO_OVERRIDE
        self.legacy_calls: list[list[int]] = []

    async def delete_evidence_snapshots(self, user_id):
        self.events.append(("evidence", user_id))
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        if self.return_override is not _NO_OVERRIDE:
            return self.return_override
        cleaned = []
        residual = 0
        for document_id in document_ids:
            doc_id = int(document_id)
            self.delete_calls.append((doc_id, int(user_id)))
            self.events.append(("delete_vectors", doc_id, int(user_id)))
            if doc_id in self.fail_on_document:
                raise self.fail_on_document.pop(doc_id)
            self.count_calls.append((doc_id, int(user_id)))
            self.events.append(("count_vectors", doc_id, int(user_id)))
            residual += int(self.residual.get(doc_id, 0))
            cleaned.append(doc_id)
        return {"cleaned": cleaned, "residual": residual}

    async def delete_vectors(self, document_ids):
        # 旧协议：一旦被调用即说明发生了降级（测试中必须永不发生）。
        self.legacy_calls.append(list(document_ids))
        self.events.append(("LEGACY_delete_vectors", list(document_ids)))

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


class LegacyOnlyCleaner:
    """🔴 只实现旧协议：必须被拒绝，绝不允许降级执行。"""

    def __init__(self):
        self.legacy_calls: list[list[int]] = []

    async def delete_evidence_snapshots(self, user_id):
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors(self, document_ids):
        self.legacy_calls.append(list(document_ids))

    async def delete_files(self, user_id, storage_paths):
        return None

    async def delete_redis_keys(self, user_id):
        return REDIS_CLEANED

    async def delete_checkpoints(self, thread_ids):
        return None

    async def count_vectors(self, ids):
        return 0

    async def count_redis_keys(self, uid):
        return 0

    async def count_files(self, uid):
        return 0


class MissingOwnerParamCleaner(LegacyOnlyCleaner):
    """实现了方法名，但**没有 user_id 参数**：必须被拒绝。"""

    async def delete_vectors_for_user(self, document_ids):
        return {"cleaned": list(document_ids), "residual": 0}


class PositionalOnlyOwnerCleaner(LegacyOnlyCleaner):
    """user_id 只能按位置传（*args 吞掉）：必须被拒绝。"""

    async def delete_vectors_for_user(self, document_ids, *args):
        return {"cleaned": list(document_ids), "residual": 0}


def _build(users, *, document_states=None, cleaner=None, events=None):
    events = events if events is not None else []
    actor = next((u for u in users if u.is_admin and u.is_active),
                 SimpleUser(1, "admin", is_admin=True))
    data_repo = FakeDataRepo(document_states, events)
    user_repo = FakeUserRepo(users, data_repo, events)
    task_repo = FakeTaskRepo()
    user_repo.task_repo = task_repo
    chosen = cleaner if cleaner is not None else StrictFakeCleaner(events)
    deletion = AccountDeletionService(user_repo, task_repo, data_repo, chosen)
    service = AdminService(user_repo, deletion_service=deletion,
                           deletion_repo=task_repo)
    return service, user_repo, task_repo, data_repo, chosen, actor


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


# ---------------------------------------------------------------------------
# 1. 生产默认 DI
# ---------------------------------------------------------------------------

def test_default_constructor_uses_strict_cleaner():
    service = AccountDeletionService(
        FakeUserRepo([], FakeDataRepo()), FakeTaskRepo(), FakeDataRepo()
    )
    assert isinstance(service.cleaner, StrictExternalCleaner)
    assert isinstance(service.cleaner, StrictVectorCleaner)


def test_production_di_wires_strict_cleaner():
    """get_admin_service（生产唯一装配点）必须使用严格清理器。"""
    from types import SimpleNamespace

    from app.api.dependencies import get_admin_service

    class _FakeSession:
        pass

    service = get_admin_service(
        db=_FakeSession(), user_repo=SimpleNamespace(db=_FakeSession())
    )
    assert isinstance(service.deletion_service.cleaner, StrictExternalCleaner)
    assert isinstance(service.deletion_service.cleaner, StrictVectorCleaner)


def test_default_external_cleaner_alone_is_rejected():
    """旧协议清理器本身不满足严格协议（防止被误注入）。"""
    with pytest.raises(CleanerProtocolError):
        assert_strict_vector_cleaner(DefaultExternalCleaner())


# ---------------------------------------------------------------------------
# 2. 不合规 cleaner：fail closed，且发生在任何副作用之前
# ---------------------------------------------------------------------------

def test_legacy_cleaner_rejected_at_start_before_any_state_change():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    cleaner = LegacyOnlyCleaner()
    service, user_repo, task_repo, data_repo, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}, cleaner=cleaner
    )

    with pytest.raises(CleanerProtocolError):
        _run(service.deletion_service.start(actor, 2))

    # 🔴 任何状态变更都不得发生
    assert task_repo.tasks == {}                  # 任务未创建
    assert victim.is_active is True               # 用户未停用
    assert user_repo.commits == 0                 # 没有任何提交
    assert not deletion_fence.is_fenced(2)         # fence 未注册
    assert not write_gate.is_closed(2)             # 写入许可未关闭
    assert data_repo.committed_docs[10] == "ready"  # 文档未标记
    assert not deletion_visibility.is_blocked(10)
    assert cleaner.legacy_calls == []             # 旧协议一次都没被调用


def test_legacy_cleaner_rejected_through_admin_route_as_503():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    cleaner = LegacyOnlyCleaner()
    service, _ur, task_repo, data_repo, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}, cleaner=cleaner
    )

    with pytest.raises(AdminOperationError) as exc:
        _run(service.permanent_delete_user(actor, 2))
    assert exc.value.status_code == 503
    assert task_repo.tasks == {}
    assert not data_repo.rows_deleted
    assert cleaner.legacy_calls == []


def test_missing_owner_parameter_is_rejected():
    with pytest.raises(CleanerProtocolError):
        assert_strict_vector_cleaner(MissingOwnerParamCleaner())


def test_positional_only_owner_parameter_is_rejected():
    with pytest.raises(CleanerProtocolError):
        assert_strict_vector_cleaner(PositionalOnlyOwnerCleaner())


def test_non_callable_strict_attribute_is_rejected():
    class _Broken:
        delete_vectors_for_user = "not-callable"

    with pytest.raises(CleanerProtocolError):
        assert_strict_vector_cleaner(_Broken())


def test_cleaner_swapped_after_start_is_rejected_at_run_purge():
    """防御：cleaner 在 start 之后被替换成不合规实现。"""
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    events: list = []
    service, _ur, task_repo, data_repo, strict, _a = _build(
        [actor, victim], document_states={10: "ready"}, events=events
    )
    _, task, token = _run(service.deletion_service.start(actor, 2))

    legacy = LegacyOnlyCleaner()
    service.deletion_service.cleaner = legacy

    with pytest.raises(CleanerProtocolError):
        _run(service.deletion_service.run_purge(task, token))

    assert legacy.legacy_calls == []
    assert strict.delete_calls == []
    assert not data_repo.rows_deleted


def test_no_environment_switch_can_bypass(monkeypatch):
    """🔴 不存在任何环境变量 / TEST_MODE 可以绕过严格协议校验。"""
    for name in (
        "DEL_ALLOW_LEGACY_CLEANER",
        "TEST_MODE",
        "ALLOW_LEGACY_VECTOR_CLEANER",
        "DEL_STRICT_DISABLED",
    ):
        monkeypatch.setenv(name, "1")

    with pytest.raises(CleanerProtocolError):
        assert_strict_vector_cleaner(LegacyOnlyCleaner())


# ---------------------------------------------------------------------------
# 3. 严格协议的真实编排行为
# ---------------------------------------------------------------------------

def test_strict_cleaner_receives_correct_user_id_per_document():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    events: list = []
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}, events=events
    )
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    # 🔴 每篇文档都传入正确的 user_id
    assert sorted(cleaner.delete_calls) == [(10, 2), (11, 2)]
    assert cleaner.legacy_calls == []


def test_every_document_is_deleted_then_residual_checked():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    events: list = []
    service, _ur, _tr, _dr, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}, events=events
    )
    _run(service.permanent_delete_user(actor, 2))

    kinds = [e[0] for e in events]
    # 🔴 每篇文档：先删除，再复核残留
    for doc_id in (10, 11):
        delete_index = next(
            i for i, e in enumerate(events)
            if e[0] == "delete_vectors" and e[1] == doc_id
        )
        count_index = next(
            i for i, e in enumerate(events)
            if e[0] == "count_vectors" and e[1] == doc_id
        )
        assert delete_index < count_index
    assert sorted(cleaner.delete_calls) == [(10, 2), (11, 2)]
    assert sorted(cleaner.count_calls) == [(10, 2), (11, 2)]
    # 复核必须发生在最终物理删除之前
    assert kinds.index("count_vectors") < kinds.index("mysql_delete")


def test_non_zero_residual_blocks_final_delete():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )
    cleaner.residual = {11: 2}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    assert not data_repo.rows_deleted
    assert data_repo.deleted_user_ids == []
    assert victim.is_active is False
    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"


def test_unknown_residual_blocks_final_delete():
    """残留数量未知（None / 非整数 / 缺键 / 非映射）→ 不得进入 C 段。"""
    for override in (None, {"cleaned": [10]}, {"residual": None},
                     {"residual": "0"}, {"residual": True}, "not-a-dict"):
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _ur, _tr, data_repo, cleaner, _a = _build(
            [actor, victim], document_states={10: "ready"}
        )
        cleaner.return_override = override
        with pytest.raises(AdminOperationError):
            _run(service.permanent_delete_user(actor, 2))
        assert not data_repo.rows_deleted, override
        assert data_repo.deleted_user_ids == [], override


def test_progress_survives_midway_failure_and_retry():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready", 11: "ready"}
    )
    cleaner.fail_on_document = {11: RuntimeError("milvus unavailable")}

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    # 已完成文档的进度仍然保留
    assert task.payload.get("vector_progress", {}).get("10") == "cleaned"
    assert not data_repo.rows_deleted

    # 重试：只补做未完成的文档，进度不丢失
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert cleaner.delete_calls.count((10, 2)) == 1
    assert cleaner.delete_calls.count((11, 2)) == 2
    assert data_repo.deleted_user_ids == [2]


def test_strict_protocol_never_calls_legacy_interface():
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    events: list = []
    service, _ur, _tr, _dr, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}, events=events
    )
    _run(service.permanent_delete_user(actor, 2))
    assert cleaner.legacy_calls == []
    assert not any(e[0] == "LEGACY_delete_vectors" for e in events)


def test_rejection_message_is_desensitized():
    """拒绝文案不得包含类名 / 路径 / 连接串等内部细节。"""
    cleaner = LegacyOnlyCleaner()
    with pytest.raises(CleanerProtocolError) as exc:
        assert_strict_vector_cleaner(cleaner)
    message = str(exc.value)
    assert "LegacyOnlyCleaner" not in message
    assert "D:" not in message and "/" not in message
    assert "严格向量清理协议" in message
