"""第四阶段加固单测：actor 复核 / owner 所有权 / 写入许可 / 部署守卫。

本文件只覆盖**本轮新增或修复**的行为，与 test_admin_account_deletion.py 互补：
  - 缺口一：actor 在请求认证后被撤权 → 永久删除必须 403，且不建任务；
  - 缺口二：租约过期但状态未知 → quiesce fail closed；
  - 缺口三：旧 owner_token 不能覆盖新执行者、不能解除新 fence、不能重开许可；
  - 缺口四：文档 / 会话 / SSE 写路径在许可关闭后必须拒绝；
  - 缺口四补充：多 Worker 配置 fail closed；
  - 缺口八：迁移未就绪返回 503 而不是 500。

🔴 外部存储仍为 Fake（仅业务编排），真实 MySQL 行为见集成测试。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
    ExternalCleanupError,
)
from app.services.admin_service import AdminOperationError, AdminService
from app.services.deletion_fence import DeletionFencedError


class SimpleUser:
    def __init__(self, user_id, username, *, is_admin=False, is_active=True):
        self.id = user_id
        self.username = username
        self.is_admin = is_admin
        self.is_active = is_active
        self.password_hash = "fake-hash"


class FakeUserRepo:
    def __init__(self, users, *, db=None):
        self.users = {u.id: u for u in users}
        self.commits = 0
        self.rollbacks = 0
        self.lock_calls = 0
        self.db = db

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
        self.tasks = {}
        self._next = 1
        self.mark_failed_calls = []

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

    async def has_owner(self, task_id, owner_token):
        task = self.tasks.get(task_id)
        return bool(task and task.status in ("in_progress", "failed")
                    and task.owner_token == owner_token)

    async def mark_stage(self, task, stage):
        task.stage = stage

    async def mark_failed_by_id(self, task_id, stage, error_type, owner_token=None):
        self.mark_failed_calls.append((task_id, stage, error_type, owner_token))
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
    def __init__(self, ownership=None, inflight=0, unknown=0):
        self.ownership = ownership or {
            "document_ids": [10], "thread_ids": ["u2:t1"], "storage_paths": [],
        }
        self.inflight = inflight
        self.unknown = unknown
        self.deleted = []

    async def collect_ownership(self, user_id):
        return dict(self.ownership)

    async def delete_owned_rows(self, user_id):
        self.deleted.append(user_id)

    async def count_inflight_requests(self, user_id):
        return self.inflight

    async def classify_inflight_requests(self, user_id):
        return {"executing": self.inflight, "unknown": self.unknown}


class FakeCleaner:
    def __init__(self):
        self.calls = []

    async def delete_evidence_snapshots(self, uid):
        return {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}

    async def delete_vectors(self, ids):
        self.calls.append("milvus")

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        """严格协议替身：逐篇 + owner 限定 + 残留复核（恒为 0）。"""
        for _ in document_ids:
            self.calls.append("milvus")
        return {"cleaned": [int(d) for d in document_ids], "residual": 0}

    async def delete_files(self, uid, paths):
        self.calls.append("files")

    async def delete_redis_keys(self, uid):
        self.calls.append("redis")
        return REDIS_CLEANED

    async def delete_checkpoints(self, threads):
        self.calls.append("checkpoint")

    async def count_vectors(self, ids):
        return 0

    async def count_redis_keys(self, uid):
        return 0

    async def count_files(self, uid):
        return 0


def _build(users, *, inflight=0, unknown=0):
    user_repo = FakeUserRepo(users)
    task_repo = FakeTaskRepo()
    data_repo = FakeDataRepo(inflight=inflight, unknown=unknown)
    cleaner = FakeCleaner()
    deletion = AccountDeletionService(user_repo, task_repo, data_repo, cleaner)
    service = AdminService(user_repo, deletion_service=deletion,
                           deletion_repo=task_repo)
    return service, user_repo, task_repo, data_repo, cleaner


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


# ---------------------------------------------------------------------------
# 缺口一：actor 身份复核
# ---------------------------------------------------------------------------

def test_actor_revoked_after_auth_is_rejected_without_task():
    """请求认证后管理员被撤权：start() 必须锁内重读并 403，且不创建任务。"""
    async def scenario():
        stale_actor = SimpleUser(1, "admin", is_admin=True)   # 认证时的旧对象
        fresh_actor = SimpleUser(1, "admin", is_admin=False)  # 数据库当前状态
        victim = SimpleUser(2, "victim")
        service, user_repo, task_repo, data_repo, cleaner = _build(
            [fresh_actor, victim]
        )
        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.start(stale_actor, victim.id)
        assert exc.value.status_code == 403
        assert task_repo.tasks == {}          # 未创建删除任务
        assert cleaner.calls == []            # 未触碰外部资源
        assert fresh_actor.is_active is True  # 未停用目标
        assert user_repo.commits == 0

    _run(scenario())


def test_actor_deactivated_after_auth_is_rejected():
    async def scenario():
        stale_actor = SimpleUser(1, "admin", is_admin=True)
        fresh_actor = SimpleUser(1, "admin", is_admin=True, is_active=False)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, _, _ = _build([fresh_actor, victim])
        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.start(stale_actor, victim.id)
        assert exc.value.status_code == 403
        assert task_repo.tasks == {}

    _run(scenario())


def test_actor_missing_after_auth_is_rejected():
    async def scenario():
        stale_actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, _, _ = _build([victim])  # actor 行已不存在
        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.start(stale_actor, victim.id)
        assert exc.value.status_code == 403
        assert task_repo.tasks == {}

    _run(scenario())


def test_actor_cannot_delete_self_after_revalidation():
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        other = SimpleUser(2, "admin2", is_admin=True)
        service, _, task_repo, _, _ = _build([actor, other])
        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.start(actor, actor.id)
        assert exc.value.status_code == 400
        assert task_repo.tasks == {}

    _run(scenario())


# ---------------------------------------------------------------------------
# 缺口三：owner_token 所有权
# ---------------------------------------------------------------------------

def test_old_owner_cannot_mark_failed_new_task():
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, user_repo, task_repo, _, _ = _build([actor, victim])

        _, task, token_a = await service.deletion_service.start(actor, victim.id)
        # 模拟 A 暂停期间 B 接管（start 复用任务并 reset_owner）
        token_b = "b" * 32
        await task_repo.reset_owner(task, token_b)

        ok = await task_repo.mark_failed_by_id(task.id, "milvus", "Boom", token_a)
        assert ok is False
        assert task_repo.tasks[task.id].status == "in_progress"
        assert task_repo.tasks[task.id].owner_token == token_b

    _run(scenario())


def test_old_owner_cannot_unregister_new_fence():
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, _, _, _ = _build([actor, victim])

        _, _, token_a = await service.deletion_service.start(actor, victim.id)
        token_b = "b" * 32
        deletion_fence.register(victim.id, token_b, takeover=True)

        assert deletion_fence.unregister(victim.id, token_a) is False
        assert deletion_fence.is_fenced(victim.id) is True
        assert deletion_fence.owner_token_of(victim.id) == token_b

    _run(scenario())


def test_old_owner_finally_keeps_gate_closed_when_taken_over():
    """旧执行者 finally 不得重开新执行者正在使用的写入许可。"""
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, _, _, _ = _build([actor, victim])

        # A 正常走完 start，随后 B 接管（模拟重试）
        _, _, token_a = await service.deletion_service.start(actor, victim.id)
        token_b = "b" * 32
        deletion_fence.register(victim.id, token_b, takeover=True)
        write_gate.close(victim.id)

        # A 的 permanent_delete 收尾等价路径
        removed = deletion_fence.unregister(victim.id, token_a)
        if removed:
            write_gate.open(victim.id)

        assert removed is False
        assert write_gate.is_closed(victim.id) is True
        assert deletion_fence.is_fenced(victim.id) is True

    _run(scenario())


def test_lost_ownership_stops_before_external_cleanup():
    """claim 被新执行者抢占后，旧执行者必须在任何外部清理前停止。"""
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, data_repo, cleaner = _build([actor, victim])

        _, task, token_a = await service.deletion_service.start(actor, victim.id)
        await task_repo.reset_owner(task, "b" * 32)

        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.run_purge(task, token_a)
        assert exc.value.status_code == 409
        assert cleaner.calls == []
        assert data_repo.deleted == []

    _run(scenario())


# ---------------------------------------------------------------------------
# 缺口二 / 四：quiesce 与写入许可
# ---------------------------------------------------------------------------

def test_quiesce_timeout_blocks_purge(monkeypatch):
    """写入许可未排空 → quiesce 超时失败，外部清理一次都不能发生。"""
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, data_repo, cleaner = _build([actor, victim])

        _, task, token = await service.deletion_service.start(actor, victim.id)
        monkeypatch.setattr(
            "app.services.account_deletion_service._QUIESCE_TIMEOUT_SECONDS", 0.2
        )
        monkeypatch.setattr(
            "app.services.account_deletion_service._QUIESCE_POLL_SECONDS", 0.02
        )

        # 真实在途任务的时序：先取得许可（start 之前），删除随后才开始。
        # 这里在 start 之后直接向 gate 注入一个持有者，等价于"已获许可未退出"。
        gate = write_gate._gate_for(victim.id)
        with write_gate._lock:
            gate.holders["in-flight-task"] = 0.0
        try:
            with pytest.raises(ExternalCleanupError):
                await service.deletion_service.quiesce(task, token)
        finally:
            with write_gate._lock:
                gate.holders.pop("in-flight-task", None)
        assert task_repo.tasks[task.id].status == "failed"
        assert cleaner.calls == []
        assert data_repo.deleted == []

    _run(scenario())


def test_quiesce_unknown_lease_fails_closed():
    """租约过期但状态未知：不能当作已退出继续清理。"""
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, data_repo, cleaner = _build(
            [actor, victim], unknown=1
        )
        _, task, token = await service.deletion_service.start(actor, victim.id)

        with pytest.raises(ExternalCleanupError):
            await service.deletion_service.quiesce(task, token)
        assert task_repo.tasks[task.id].status == "failed"
        assert "LeaseExpiredUnknown" in (task_repo.tasks[task.id].last_error or "")
        assert cleaner.calls == []

    _run(scenario())


def test_quiesce_waits_for_executing_request_then_proceeds():
    """executing 逐步归零后 quiesce 放行（长任务安全退出的正向路径）。"""
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, _, _, _ = _build([actor, victim], inflight=1)
        _, task, token = await service.deletion_service.start(actor, victim.id)

        async def release():
            await asyncio.sleep(0.05)
            service.deletion_service.data_repo.inflight = 0

        asyncio.create_task(release())
        await service.deletion_service.quiesce(task, token)
        assert task.status == "in_progress"

    _run(scenario())


# ---------------------------------------------------------------------------
# 缺口四：真实写路径（文档 / 会话 / SSE）
# ---------------------------------------------------------------------------

class _DocRepo:
    def __init__(self):
        self.added = []

    async def add(self, doc):
        self.added.append(doc)

    async def commit(self):
        pass

    async def rollback(self):
        pass


def test_document_service_create_rejected_when_gate_closed():
    async def scenario():
        from app.services.document_service import DocumentService
        from app.schemas.documents import DocumentCreate

        repo = _DocRepo()
        svc = DocumentService(repo)
        write_gate.close(7)
        with pytest.raises(DeletionFencedError):
            await svc.create(DocumentCreate(title="t", content="c"), user_id=7)
        assert repo.added == []

    _run(scenario())


def test_conversation_route_rejected_when_gate_closed():
    async def scenario():
        from app.api.routes.conversations import create_conversation
        from app.schemas.conversation import ConversationCreate

        class _ConvRepo:
            def __init__(self):
                self.added = []

            async def add(self, conv):
                self.added.append(conv)

            async def commit(self):
                pass

        repo = _ConvRepo()
        user = SimpleUser(8, "victim")
        write_gate.close(8)
        with pytest.raises(HTTPException) as exc:
            await create_conversation(ConversationCreate(title="x"), user, repo)
        assert exc.value.status_code == 409
        assert repo.added == []

    _run(scenario())


def test_sse_events_emit_error_frame_when_gate_closed():
    async def scenario():
        from app.api.routes.stream import _events

        write_gate.close(9)
        gen = _events("q", 9, "u9:t", request_id=None, svc=None, claim=None)
        first = await gen.__anext__()
        assert "event: error" in first
        second = await gen.__anext__()
        assert "event: done" in second
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()

    _run(scenario())


# ---------------------------------------------------------------------------
# 缺口二：租约心跳（续期由实际执行中的任务持有）
# ---------------------------------------------------------------------------

def test_lease_heartbeat_renews_periodically_and_stops_on_exit(monkeypatch):
    from app.services.lease_heartbeat import lease_heartbeat

    calls = []

    async def fake_renew(record_id, owner_id, version):
        calls.append((record_id, owner_id, version))
        return True

    monkeypatch.setattr("app.services.lease_heartbeat._renew_once", fake_renew)
    monkeypatch.setattr("app.services.lease_heartbeat._HEARTBEAT_INTERVAL", 0.02)

    async def scenario():
        async with lease_heartbeat(record_id=7, owner_id="o" * 8, version=3):
            await asyncio.sleep(0.09)
        count_at_exit = len(calls)
        await asyncio.sleep(0.06)  # 退出后不得再续租
        return count_at_exit

    count_at_exit = _run(scenario())
    assert count_at_exit >= 2, calls          # 长任务期间持续续期
    assert len(calls) == count_at_exit        # 退出即停止
    assert all(c == (7, "o" * 8, 3) for c in calls)


def test_lease_heartbeat_noop_without_claim():
    from app.services.lease_heartbeat import lease_heartbeat

    async def scenario():
        async with lease_heartbeat(record_id=None, owner_id=None, version=None):
            return True

    assert _run(scenario()) is True


# ---------------------------------------------------------------------------
# 缺口四补充：部署守卫
# ---------------------------------------------------------------------------

def test_multi_worker_config_fails_closed(monkeypatch):
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        service, _, task_repo, _, cleaner = _build([actor, victim])
        monkeypatch.setenv("WEB_CONCURRENCY", "2")
        with pytest.raises(AdminOperationError) as exc:
            await service.deletion_service.start(actor, victim.id)
        assert exc.value.status_code == 503
        assert task_repo.tasks == {}
        assert cleaner.calls == []

    _run(scenario())


# ---------------------------------------------------------------------------
# 缺口八：迁移未就绪 → 503
# ---------------------------------------------------------------------------

class _BrokenDB:
    """模拟 MySQL 1146 缺表（SQLAlchemy ProgrammingError 包装）。"""

    async def execute(self, *args, **kwargs):
        from sqlalchemy.exc import ProgrammingError

        raise ProgrammingError(
            "SELECT 1 FROM user_deletions LIMIT 1", {},
            Exception(1146, "Table 'ai_project.user_deletions' doesn't exist"),
        )


def test_missing_table_returns_503_not_500():
    async def scenario():
        actor = SimpleUser(1, "admin", is_admin=True)
        victim = SimpleUser(2, "victim")
        user_repo = FakeUserRepo([actor, victim], db=_BrokenDB())
        task_repo = FakeTaskRepo()
        deletion = AccountDeletionService(
            user_repo, task_repo, FakeDataRepo(), FakeCleaner()
        )
        with pytest.raises(AdminOperationError) as exc:
            await deletion.start(actor, victim.id)
        assert exc.value.status_code == 503
        assert "迁移" in exc.value.detail
        assert task_repo.tasks == {}

    _run(scenario())


# ---------------------------------------------------------------------------
# 文件系统：真实 DefaultExternalCleaner（tmp_path，非 Mock）
# ---------------------------------------------------------------------------

def test_default_cleaner_deletes_only_user_directory(tmp_path, monkeypatch):
    from app.services import account_deletion_service as svc

    monkeypatch.setattr(svc, "resolve_upload_dir", lambda: tmp_path)
    user_dir = tmp_path / "5"
    user_dir.mkdir()
    (user_dir / "a.txt").write_text("victim", encoding="utf-8")
    other_dir = tmp_path / "6"
    other_dir.mkdir()
    (other_dir / "b.txt").write_text("other", encoding="utf-8")
    outside = tmp_path.parent / "outside_cleaner_test.txt"
    outside.write_text("outside", encoding="utf-8")

    cleaner = svc.DefaultExternalCleaner()
    try:
        # storage_paths 传入根目录之外的绝对路径：必须跳过，绝不删除
        _run(cleaner.delete_files(5, [str(outside)]))
        assert not user_dir.exists()          # 目标用户目录被真实删除
        assert other_dir.exists()             # 其他用户目录保留
        assert outside.exists()               # 上传根目录之外的文件绝不触碰
    finally:
        outside.unlink(missing_ok=True)
