"""管理员永久删除 / 恢复 / 防重 / fence 的纯逻辑单元测试。

Σ 用内存 fake 覆盖业务分支；真实 MySQL 行锁、生成列唯一约束与外键行为见
tests/integration/test_admin_account_deletion.py（隔离库）。
外部存储用 FakeCleaner 注入并明确标识为 Fake，绝不触碰真实 Milvus / Redis / 文件。

🔴 权限（401/403）不在本文件断言 callable —— 由 tests/unit/test_admin_route.py
   通过 ASGITransport 真实调用路由验证 HTTP 状态码。
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import deletion_fence
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    REDIS_SKIPPED_UNKNOWN,
    AccountDeletionService,
    ExternalCleanupError,
)
from app.services.admin_service import AdminOperationError, AdminService


def _user(user_id, username=None, *, is_admin=False, is_active=True):
    return SimpleUser(user_id, username or f"u{user_id}", is_admin, is_active)


class SimpleUser:
    def __init__(self, user_id, username, is_admin, is_active):
        self.id = user_id
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active
        self.password_hash = "fake-hash"


class FakeUserRepo:
    def __init__(self, users):
        self.users = {u.id: u for u in users}
        self.commits = 0
        self.rollbacks = 0
        self.lock_calls = 0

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

    async def rollback(self):
        self.rollbacks += 1

    async def list_page(self, offset, limit):
        return list(self.users.values())[offset:offset + limit], len(self.users)

    async def admin_summary(self):
        return {
            "total": len(self.users),
            "active": sum(1 for u in self.users.values() if u.is_active),
            "admins": self.count_active_admins_sync(),
            "inactive": sum(1 for u in self.users.values() if not u.is_active),
        }

    def count_active_admins_sync(self):
        return sum(1 for u in self.users.values() if u.is_admin and u.is_active)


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
    """模拟 active_lock 唯一约束 + CAS claim 语义的内存任务仓库。"""

    def __init__(self):
        self.tasks = {}
        self._next = 1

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
        # 数据库层兜底：同一用户第二个未完成任务触发唯一约束
        # （直接扫描任务表，不经过 get_active，避免被测试覆写影响）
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
        return bool(
            task is not None
            and task.status in ("in_progress", "failed")
            and task.owner_token == owner_token
        )

    async def release_owner(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        if task and task.owner_token == owner_token and task.status in ("in_progress", "failed"):
            task.owner_token = None
            return True
        return False

    async def mark_stage(self, task, stage):
        task.stage = stage

    async def mark_failed(self, task, stage, error_type):
        task.status = "failed"
        task.last_error = f"{stage}:{error_type}"
        task.attempts += 1
        task.owner_token = None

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
    def __init__(self, ownership=None, preview=None, inflight=0):
        self.ownership = ownership or {
            "document_ids": [10, 11],
            "thread_ids": ["u2:t1", "u2:t2"],
            "storage_paths": ["uploads/2/a.md"],
        }
        self.preview_data = preview or {
            "documents": 2, "conversations": 2, "agent_requests": 1,
            "thread_execution": 1, "checkpoints": None, "vectors": None,
            "files": None, "redis_keys": None,
        }
        self.deleted_user_ids = []
        self.inflight = inflight

    async def collect_ownership(self, user_id):
        return dict(self.ownership)

    async def delete_owned_rows(self, user_id):
        self.deleted_user_ids.append(user_id)

    async def count_preview(self, user_id):
        return dict(self.preview_data)

    async def count_inflight_requests(self, user_id):
        return self.inflight

    async def classify_inflight_requests(self, user_id):
        # 三态分类：默认全部为"正在执行"（租约未过期）；
        # 测试可用 self.unknown_inflight 注入租约过期未知态。
        return {
            "executing": self.inflight,
            "unknown": getattr(self, "unknown_inflight", 0),
        }


class FakeCleaner:
    """🔴 明确标识：这是 Fake 外部清理器，仅测试业务编排，
    不代表真实 Milvus / Redis / 文件系统验证。"""

    def __init__(self, fail_on=None, redis_result=REDIS_CLEANED):
        self.fail_on = fail_on
        self.redis_result = redis_result
        self.calls = []

    async def _maybe_fail(self, stage):
        self.calls.append(stage)
        if self.fail_on == stage:
            raise RuntimeError("fake external failure with /path/secret")

    async def delete_evidence_snapshots(self, user_id):
        # 单元测试不触碰真实 JSONL；返回"无未知记录"的干净结果。
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors(self, document_ids):
        await self._maybe_fail("milvus")
        self.calls.append(f"vectors:{document_ids}")

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        """严格协议替身：逐篇 + owner 限定 + 残留复核（恒为 0）。

        🔴 账号永久删除强制要求本方法；缺失即 fail closed。
        """
        cleaned = []
        for document_id in document_ids:
            await self._maybe_fail("milvus")
            self.calls.append(f"vectors:{[int(document_id)]}")
            self.calls.append(f"owner:{int(user_id)}")
            cleaned.append(int(document_id))
        return {"cleaned": cleaned, "residual": 0}

    async def delete_files(self, user_id, storage_paths):
        await self._maybe_fail("files")
        self.calls.append(f"files:{user_id}")

    async def delete_redis_keys(self, user_id):
        await self._maybe_fail("redis")
        self.calls.append(f"redis:{user_id}")
        return self.redis_result

    async def delete_checkpoints(self, thread_ids):
        await self._maybe_fail("checkpoint")
        self.calls.append(f"checkpoint:{thread_ids}")

    async def count_vectors(self, ids):
        return len(ids)

    async def count_redis_keys(self, user_id):
        return 0 if self.redis_result == REDIS_CLEANED else None

    async def count_files(self, user_id):
        return 1


class FakeCheckpointCounter:
    def __init__(self, value=3):
        self.value = value

    async def count_checkpoints_by_threads(self, thread_ids):
        return self.value


def _build(users, *, fail_on=None, ownership=None, inflight=0,
           redis_result=REDIS_CLEANED):
    actor = next(
        (u for u in users if u.is_admin and u.is_active),
        _user(1, "admin", is_admin=True),
    )
    user_repo = FakeUserRepo(users)
    task_repo = FakeTaskRepo()
    data_repo = FakeDataRepo(ownership, inflight=inflight)
    cleaner = FakeCleaner(fail_on, redis_result)
    deletion = AccountDeletionService(user_repo, task_repo, data_repo, cleaner)
    service = AdminService(user_repo, deletion_service=deletion,
                           deletion_repo=task_repo)
    return service, user_repo, task_repo, data_repo, cleaner, actor


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clear_fence():
    """fence 是进程内注册表，测试间必须清空避免相互污染。"""
    deletion_fence._fenced.clear()
    yield
    deletion_fence._fenced.clear()


# ---------------- CRITICAL-1：最后管理员保护（精确判断） ----------------

def test_cannot_delete_last_active_admin():
    """删除后有效管理员数 = 0 → 409（精确判断：CRITICAL-1）。

    🔴 第四阶段缺口一：actor 必须是有效管理员（否则先被 actor 复核 403）。
    这里让 actor 为有效管理员，并让 count_active_admins 在锁内返回 1 ——
    模拟"删除目标后系统不再有有效管理员"的防御场景，验证保护逻辑本身。
    """
    actor = _user(1, "boss", is_admin=True, is_active=True)
    target = _user(2, "sole", is_admin=True)
    ur = FakeUserRepo([actor, target])
    tr = FakeTaskRepo()
    dr = FakeDataRepo()
    deletion = AccountDeletionService(ur, tr, dr, FakeCleaner())
    # 锁内当前读：目标仍算 1 个有效管理员，删除后为 0 → 拒绝。
    ur.count_active_admins = lambda: _async(1)
    service = AdminService(ur, deletion_service=deletion, deletion_repo=tr)
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 2))
    assert e.value.status_code == 409


def test_can_delete_inactive_admin_when_one_active_admin_remains():
    """🔴 修复目标：两个管理员，目标停用后剩余 1 个有效管理员
    —— 删除停用管理员不减少有效管理员数，不允许误拒绝。"""
    actor = _user(1, "admin", is_admin=True)          # 唯一有效管理员
    target = _user(2, "old", is_admin=True, is_active=False)  # 停用管理员
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])
    task = _run(service.permanent_delete_user(actor, 2))
    assert data_repo.deleted_user_ids == [2]
    assert task.status == "completed"


def test_cannot_delete_second_admin_when_it_is_last_other_active():
    """两个 active 管理员互相删除：A 删 B 后只剩 A（合法）；
    但 B 在停用前若只剩它一个有效管理员则必须拒绝。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "other", is_admin=True)
    service, *_ = _build([actor, target])
    # 让仓库在 start 检查时只统计到 1 个（模拟另一个管理员刚被撤销的窗口）
    service.deletion_service.user_repo.count_active_admins = lambda: _async(1)
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 2))
    assert e.value.status_code == 409


async def _async(value):
    return value


def test_admin_check_happens_before_task_creation():
    """CRITICAL-1：管理员检查被拒时不得创建任务、不得停用用户、不得清外部。"""
    actor = _user(1, "boss", is_admin=True, is_active=True)
    target = _user(2, "sole", is_admin=True)
    ur = FakeUserRepo([actor, target])
    tr = FakeTaskRepo()
    dr = FakeDataRepo()
    cl = FakeCleaner()
    deletion = AccountDeletionService(ur, tr, dr, cl)
    ur.count_active_admins = lambda: _async(1)  # 删除后有效管理员为 0 → 拒绝
    service = AdminService(ur, deletion_service=deletion, deletion_repo=tr)
    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))
    assert tr.tasks == {}                 # 无任务创建
    assert target.is_active is True       # 用户未被停用
    assert dr.deleted_user_ids == []
    assert cl.calls == []                 # 外部清理未开始
    assert ur.commits == 0


# ---------------- 永久删除成功路径 ----------------

def test_permanent_delete_removes_user_and_cleans_all_external():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim", is_admin=False)
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])
    task = _run(service.permanent_delete_user(actor, 2))

    assert data_repo.deleted_user_ids == [2]
    assert target.is_active is False
    assert task.status == "completed"
    assert task.stage == "done"
    assert "milvus" in cleaner.calls
    assert "files" in cleaner.calls
    assert "redis" in cleaner.calls
    assert any(str(c).startswith("checkpoint:") for c in cleaner.calls)


def test_permanent_delete_order_external_before_mysql():
    """外部清理必须发生在删除 MySQL 行之前（删除后无法再采集归属快照）。"""
    order = []

    class OrderedData(FakeDataRepo):
        async def delete_owned_rows(self, user_id):
            order.append("mysql-delete")
            await super().delete_owned_rows(user_id)

    class OrderedCleaner(FakeCleaner):
        async def delete_vectors_for_user(self, document_ids, *, user_id):
            order.append("milvus")
            return await super().delete_vectors_for_user(
                document_ids, user_id=user_id
            )

        async def delete_checkpoints(self, ids):
            order.append("checkpoint")
            await super().delete_checkpoints(ids)

    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "v")
    ur = FakeUserRepo([actor, target])
    tr = FakeTaskRepo()
    dr = OrderedData()
    cl = OrderedCleaner()
    deletion = AccountDeletionService(ur, tr, dr, cl)
    _run(AdminService(ur, deletion_service=deletion,
                      deletion_repo=tr).permanent_delete_user(actor, 2))
    assert order.index("milvus") < order.index("checkpoint") < order.index("mysql-delete")


def test_other_users_data_not_touched():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    other = _user(3, "other")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target, other])
    _run(service.permanent_delete_user(actor, 2))
    assert data_repo.deleted_user_ids == [2]  # 只针对目标 user_id
    assert other.is_active is True


def test_shared_document_not_deleted():
    """项目当前不存在共享文档：所有业务行按 user_id 单归属。
    验证清理器只收到目标用户的 document_ids，不含他人文档。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    ownership = {
        "document_ids": [10],
        "thread_ids": ["u2:t1"],
        "storage_paths": [],
    }
    service, _ur, _tr, _dr, cleaner, _actor = _build([actor, target], ownership=ownership)
    _run(service.permanent_delete_user(actor, 2))
    assert "vectors:[10]" in cleaner.calls
    assert not any("11" in str(c) for c in cleaner.calls)


def test_checkpoint_cleanup_uses_exact_thread_ids_only():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    ownership = {
        "document_ids": [],
        "thread_ids": ["u2:t1", "u2:t2"],
        "storage_paths": [],
    }
    service, _ur, _tr, _dr, cleaner, _actor = _build([actor, target], ownership=ownership)
    _run(service.permanent_delete_user(actor, 2))
    checkpoint_call = [c for c in cleaner.calls if str(c).startswith("checkpoint:")][0]
    assert "u2:t1" in checkpoint_call and "u2:t2" in checkpoint_call
    assert "u1:" not in checkpoint_call and "u3:" not in checkpoint_call


def test_final_snapshot_merges_new_data():
    """HIGH-3：purge 窗口内重新采集快照并与原快照合并。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    original = {"document_ids": [10], "thread_ids": ["u2:t1"], "storage_paths": []}
    recollected = {"document_ids": [10, 12], "thread_ids": ["u2:t1", "u2:t9"],
                   "storage_paths": ["uploads/2/a.md"]}
    service, _ur, _tr, dr, cleaner, _actor = _build(
        [actor, target], ownership=original)
    # 第一次 collect_ownership（start）返回 original，第二次（purge）返回 recollected
    calls = {"n": 0}

    async def collect(user_id):
        calls["n"] += 1
        return dict(original if calls["n"] == 1 else recollected)

    dr.collect_ownership = collect
    _run(service.permanent_delete_user(actor, 2))
    # 🔴 严格协议下向量清理是**逐篇**的：合并后的快照必须覆盖 10 与 12。
    vector_calls = [c for c in cleaner.calls if str(c).startswith("vectors:")]
    assert any("10" in str(c) for c in vector_calls)
    assert any("12" in str(c) for c in vector_calls)  # 隔离间隙的新 document_id 被合并
    checkpoint_call = [c for c in cleaner.calls if str(c).startswith("checkpoint:")][0]
    assert "u2:t9" in str(checkpoint_call)   # 新 thread_id 被合并


# ---------------- 权限与安全 ----------------

def test_cannot_delete_self_permanently():
    actor = _user(1, "admin", is_admin=True)
    service, user_repo, *_ = _build([actor])
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 1))
    assert e.value.status_code == 400
    assert "自己" in e.value.detail


def test_missing_user_permanent_delete_404():
    actor = _user(1, "admin", is_admin=True)
    service, *_ = _build([actor])
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 999))
    assert e.value.status_code == 404


# ---------------- MEDIUM-5：防重 ----------------

def test_duplicate_task_creation_maps_409():
    """唯一约束兜底：绕过查重直建第二个任务时 IntegrityError → 409。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, *_ = _build([actor, target])
    task_repo = service.deletion_service.deletion_repo
    # 预置一个未完成任务，模拟并发赢家的提交结果
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {"document_ids": []})
    task_repo._next = 2
    # 让 get_active 暂时“看不到”任务（模拟与并发赢家同时通过查重的竞态），
    # 此时 create_task 直写触发生成列唯一约束 → IntegrityError → 409。
    async def _none_active(uid):
        return None
    task_repo.get_active = _none_active
    with pytest.raises(AdminOperationError) as e:
        _run(service.deletion_service.start(actor, 2))
    assert e.value.status_code == 409


def test_second_click_reuses_existing_task():
    """重复提交（前一任务仍在）复用现有任务，不创建第二个任务。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])
    existing = FakeTask(1, 2, "victim",
                        {"document_ids": [10], "thread_ids": [], "storage_paths": []})
    task_repo.tasks[1] = existing
    task_repo._next = 2
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.id == 1                      # 复用同一任务
    assert task.status == "completed"
    # 只存在一个任务记录：重复点击没有创建第二个任务
    assert len(task_repo.tasks) == 1
    assert data_repo.deleted_user_ids == [2]
    assert data_repo.deleted_user_ids == [2]


def test_claim_rejects_second_executor():
    """任务被其他执行者持有时，第二个执行者 claim 失败 → 409。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])
    task = FakeTask(1, 2, "victim",
                    {"document_ids": [10], "thread_ids": [], "storage_paths": []})
    task_repo.tasks[1] = task
    # 模拟执行者 A 已持有任务
    task.owner_token = "executor-a"
    task.status = "in_progress"

    # reset_owner（start 复用路径）会释放令牌；这里直接绕过 start，
    # 模拟并发执行者 B 未经过 start 的窗口抢占：
    async def scenario():
        return await task_repo.claim_task(1, "executor-b")

    assert _run(scenario()) is False


# ---------------- HIGH-3：fence 与在途等待 ----------------

def test_fence_blocks_writes_during_deletion():
    """删除期间 fence 注册 → 写入被拒；终态解除后恢复。"""
    deletion_fence.register(2)
    assert deletion_fence.is_fenced(2)
    with pytest.raises(deletion_fence.DeletionFencedError):
        deletion_fence.ensure_writable(2)
    deletion_fence.unregister(2)
    assert not deletion_fence.is_fenced(2)
    deletion_fence.ensure_writable(2)  # 不抛


def test_permanent_delete_registers_fence_and_unregisters_after():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])

    registered_during = {}

    class SpyData(FakeDataRepo):
        async def delete_owned_rows(self, user_id):
            registered_during["fenced"] = deletion_fence.is_fenced(user_id)
            await super().delete_owned_rows(user_id)

    service.deletion_service.data_repo = SpyData(
        ownership={"document_ids": [], "thread_ids": [], "storage_paths": []}
    )
    _run(service.permanent_delete_user(actor, 2))
    assert registered_during["fenced"] is True    # 删除期间 fence 生效
    assert not deletion_fence.is_fenced(2)        # 结束后解除


def test_quiesce_waits_for_inflight_then_proceeds(monkeypatch):
    """在途请求清零后才继续；不清零超时则失败留痕，绝不清理。"""
    import app.services.account_deletion_service as ads

    monkeypatch.setattr(ads, "_QUIESCE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(ads, "_QUIESCE_POLL_SECONDS", 0.02)

    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build(
        [actor, target], inflight=3)
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 2))
    assert e.value.status_code == 500        # 路由层转 5xx，绝不返回成功
    task = task_repo.tasks[1]
    assert task.status == "failed"
    assert "InflightBusy" in (task.last_error or "")
    assert data_repo.deleted_user_ids == []       # 未删除
    assert cleaner.calls == []                    # 未清理


def test_quiesce_passes_when_no_inflight():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, *_ = _build([actor, target], inflight=0)
    task_repo = service.deletion_service.deletion_repo
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {"document_ids": [], "thread_ids": [], "storage_paths": []})
    _run(service.deletion_service.quiesce(task_repo.tasks[1]))  # 不抛


# ---------------- 失败与重试 ----------------

def test_external_failure_does_not_return_success():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build(
        [actor, target], fail_on="milvus"
    )
    with pytest.raises(AdminOperationError) as e:
        _run(service.permanent_delete_user(actor, 2))
    assert e.value.status_code == 500
    assert data_repo.deleted_user_ids == []  # MySQL 行未删
    task = task_repo.tasks[1]
    assert task is not None and task.status == "failed"
    assert "/path/secret" not in str(task.last_error)  # 错误脱敏


def test_retry_resumes_after_failure():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build(
        [actor, target], fail_on="milvus"
    )
    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    # 第二次：清理器恢复，重试应从失败任务继续且最终成功。
    cleaner.fail_on = None
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    completed = [t for t in task_repo.tasks.values() if t.status == "completed"]
    assert len(completed) == 1


def test_failed_stage_not_marked_completed():
    """失败阶段不得被标记成已完成，否则重试会永久跳过。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build(
        [actor, target], fail_on="files"
    )
    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))
    task = task_repo.tasks[1]
    # 窗口事务失败 → 任务标 failed，失败阶段留痕正确。
    # 🔴 内存 fake 不模拟数据库回滚（真实库回滚后 stage 保持窗口开始前的值，
    #    由集成测试验证）；这里只断言 fake 语义下的结果。
    assert task.status == "failed"
    assert (task.last_error or "").startswith("files:")  # 失败阶段留痕正确
    assert task.stage != "files"            # 失败阶段不得被标成已完成进度
    cleaner.fail_on = None
    _run(service.permanent_delete_user(actor, 2))
    after = [c for c in cleaner.calls if c == "files"]
    assert len(after) >= 2  # 失败一次 + 重试一次


# ---------------- MEDIUM-6：Redis UNKNOWN ----------------

def test_redis_disabled_marks_unknown_not_pass():
    """Redis 未启用时不得声称清理 PASS：payload 留痕 UNKNOWN，
    预览计数为 None（未知）。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build(
        [actor, target], redis_result=REDIS_SKIPPED_UNKNOWN)
    task = _run(service.permanent_delete_user(actor, 2))
    assert task.payload.get("redis_cleanup") == REDIS_SKIPPED_UNKNOWN


def test_preview_redis_unknown(monkeypatch):
    from app.db import checkpointer as checkpoint_db

    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, *_ = _build([actor, target],
                         redis_result=REDIS_SKIPPED_UNKNOWN)

    async def fake_count(thread_ids):
        return 3

    monkeypatch.setattr(checkpoint_db, "count_checkpoints_by_threads", fake_count)
    preview = _run(service.deletion_preview(2))
    assert preview["counts"]["documents"] == 2
    assert preview["counts"]["checkpoints"] == 3
    assert preview["counts"]["redis_keys"] is None  # 未知，不伪造 0
    assert preview["has_pending_task"] is False


# ---------------- CRITICAL-2：恢复 / 权限变更与删除任务互斥 ----------------

def test_restore_rejected_while_deletion_task_active():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim", is_active=False)
    service, user_repo, task_repo, *_ = _build([actor, target])
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {}, status="in_progress")
    with pytest.raises(AdminOperationError) as e:
        _run(service.restore_user(actor, 2))
    assert e.value.status_code == 409
    assert target.is_active is False            # 未被恢复


def test_restore_rejected_while_deletion_task_failed():
    """failed 任务同样阻止恢复：必须通过安全重试完成清理。"""
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim", is_active=False)
    service, user_repo, task_repo, *_ = _build([actor, target])
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {}, status="failed")
    with pytest.raises(AdminOperationError) as e:
        _run(service.restore_user(actor, 2))
    assert e.value.status_code == 409


def test_set_admin_rejected_while_deletion_task_active():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, *_ = _build([actor, target])
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {}, status="in_progress")
    with pytest.raises(AdminOperationError) as e:
        _run(service.set_admin(actor, 2, True))
    assert e.value.status_code == 409


def test_deactivate_rejected_while_deletion_task_active():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, *_ = _build([actor, target])
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {}, status="in_progress")
    with pytest.raises(AdminOperationError) as e:
        _run(service.delete_user(actor, 2))
    assert e.value.status_code == 409


def test_restore_allowed_after_task_completed():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim", is_active=False)
    service, user_repo, task_repo, *_ = _build([actor, target])
    task_repo.tasks[1] = FakeTask(1, 2, "victim", {}, status="completed")
    result = _run(service.restore_user(actor, 2))
    assert result.is_active is True


# ---------------- 恢复基础行为 ----------------

def test_admin_restores_deactivated_user():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "gone", is_active=False)
    service, user_repo, *_ = _build([actor, target])
    result = _run(service.restore_user(actor, 2))
    assert result.is_active is True
    assert target.is_admin is False  # 不改权限
    assert target.password_hash == "fake-hash"
    assert user_repo.commits == 1


def test_restore_keeps_admin_flag():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "oldadmin", is_admin=True, is_active=False)
    service, *_ = _build([actor, target])
    result = _run(service.restore_user(actor, 2))
    assert result.is_admin is True


def test_restore_missing_user_404():
    actor = _user(1, "admin", is_admin=True)
    service, *_ = _build([actor])
    with pytest.raises(AdminOperationError) as e:
        _run(service.restore_user(actor, 999))
    assert e.value.status_code == 404


def test_restore_active_user_returns_business_error():
    actor = _user(1, "admin", is_admin=True)
    normal = _user(2, "normal", is_active=True)
    service, user_repo, *_ = _build([actor, normal])
    original = normal.is_active
    with pytest.raises(AdminOperationError) as e:
        _run(service.restore_user(actor, 2))
    assert e.value.status_code == 409
    assert normal.is_active == original
    assert user_repo.commits == 0


# ---------------- 预览与旧行为 ----------------

def test_preview_returns_unknown_for_unreliable_counts(monkeypatch):
    from app.db import checkpointer as checkpoint_db

    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, *_ = _build([actor, target])

    async def fake_count(thread_ids):
        return 3

    monkeypatch.setattr(checkpoint_db, "count_checkpoints_by_threads", fake_count)

    class UnknownCleaner(FakeCleaner):
        async def count_vectors(self, ids):
            return None

    service.deletion_service.cleaner = UnknownCleaner()
    preview = _run(service.deletion_preview(2))
    assert preview["counts"]["documents"] == 2
    assert preview["counts"]["checkpoints"] == 3
    assert preview["counts"]["vectors"] is None  # 未知，不伪造 0
    assert preview["has_pending_task"] is False


def test_old_deactivate_behavior_unchanged():
    actor = _user(1, "admin", is_admin=True)
    target = _user(2, "victim")
    service, user_repo, task_repo, data_repo, cleaner, actor = _build([actor, target])
    result = _run(service.delete_user(actor, 2))
    assert result.is_active is False
    assert 2 in user_repo.users  # 行仍在（逻辑删除）
    assert data_repo.deleted_user_ids == []
    assert cleaner.calls == []
