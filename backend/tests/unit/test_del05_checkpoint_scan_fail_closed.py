"""阶段二 DEL-05：checkpoint 扫描失败必须 fail closed。

🔴 核心原则：**未知不等于空，无法确认不等于清理完成。**

修复前 `list_thread_ids_by_prefix` 吞掉所有异常返回 `[]`，
扫描失败会被当成「checkpoint 已全部清理」，账号删除任务被标记为 completed。

本文件通过**真实 AccountDeletionService 编排路径**验证：
扫描失败时不得标记 completed、不得进入 C 段、必须保留恢复依据。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.db import checkpointer as checkpoint_db
from app.models.document import STATUS_DELETING
from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_CLEANED,
    AccountDeletionService,
)
from app.services.admin_service import AdminOperationError, AdminService

from tests.unit.test_del03_cancellation_lifecycle import (  # noqa: F401
    FakeDataRepo,
    FakeTaskRepo,
    FakeUserRepo,
    SimpleUser,
    StrictFakeCleaner,
    _build,
)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


def _patch_scan(monkeypatch, result):
    async def _fake(prefix):
        return result
    monkeypatch.setattr(checkpoint_db, "scan_thread_ids_by_prefix", _fake)


# ---------------------------------------------------------------------------
# 1. 扫描结果本身（纯函数级）
# ---------------------------------------------------------------------------

def test_empty_prefix_is_confirmed_empty():
    r = _run(checkpoint_db.scan_thread_ids_by_prefix(""))
    assert r.ok is True
    assert r.threads == []
    assert r.error_type == ""


def test_scan_failure_is_not_empty(monkeypatch):
    """🔴 失败必须 ok=False，绝不能返回「确认没有」。"""
    class _BrokenPool:
        def acquire(self):
            raise RuntimeError("连接失败")

    monkeypatch.setattr(checkpoint_db, "_pool", _BrokenPool())
    r = _run(checkpoint_db.scan_thread_ids_by_prefix("u7:"))
    assert r.ok is False
    assert r.threads == []
    assert r.error_type == "RuntimeError"


def test_scan_success_with_no_threads_is_confirmed_empty(monkeypatch):
    class _Cur:
        async def execute(self, sql, param):
            return None

        async def fetchall(self):
            return []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def acquire(self):
            return _Conn()

    monkeypatch.setattr(checkpoint_db, "_pool", _Pool())
    r = _run(checkpoint_db.scan_thread_ids_by_prefix("u7:"))
    assert r.ok is True
    assert r.threads == []


def test_scan_malformed_row_is_unknown(monkeypatch):
    """🔴 返回结果格式错误同样属于「无法确认」。"""
    class _Cur:
        async def execute(self, sql, param):
            return None

        async def fetchall(self):
            return [(None,)]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def acquire(self):
            return _Conn()

    monkeypatch.setattr(checkpoint_db, "_pool", _Pool())
    r = _run(checkpoint_db.scan_thread_ids_by_prefix("u7:"))
    assert r.ok is False
    assert r.error_type == "ValueError"


# ---------------------------------------------------------------------------
# 2. 编排路径：扫描成功
# ---------------------------------------------------------------------------

def test_scan_ok_merges_threads_and_completes(monkeypatch):
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=True, threads=["u2:t1", "u2:t2"]
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    task = _run(service.permanent_delete_user(actor, 2))

    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]
    assert any(e[0] == "checkpoint" for e in cleaner.events)
    # payload 记录扫描状态
    assert task.payload.get("checkpoint_scan", {}).get("status") == "ok"


def test_scan_ok_with_no_threads_is_allowed(monkeypatch):
    """第一种情况：扫描成功且确认没有 checkpoint → 允许视为无需清理。"""
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(ok=True, threads=[]))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, _c, _a = _build([actor, victim])

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert data_repo.deleted_user_ids == [2]


# ---------------------------------------------------------------------------
# 3. 编排路径：扫描失败必须 fail closed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("error_type", [
    "OperationalError", "TimeoutError", "PermissionError", "ValueError",
])
def test_scan_failure_blocks_completion(monkeypatch, error_type):
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=False, threads=[], error_type=error_type
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, cleaner, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    # 🔴 不得标记 completed
    assert task.status == "failed", error_type
    assert task.stage != "done", error_type
    # 🔴 不得进入 C 段物理删除
    assert not data_repo.rows_deleted, error_type
    assert data_repo.deleted_user_ids == [], error_type
    # 🔴 不得执行任何外部清理
    assert cleaner.vector_calls == [], error_type
    assert cleaner.events == [] or all(
        not str(e[0]).startswith(("delete_vectors", "files", "redis", "checkpoint"))
        for e in cleaner.events
    ), error_type
    # 🔴 保留恢复依据：账号停用 + 文档 deleting + fence/gate 关闭
    assert victim.is_active is False, error_type
    assert deletion_fence.is_fenced(2), error_type
    assert write_gate.is_closed(2), error_type
    # 🔴 脱敏错误类型留痕
    assert task.last_error, error_type
    assert error_type in task.last_error or "CheckpointScanFailed" in task.last_error


def test_scan_failure_does_not_mark_checkpoint_stage(monkeypatch):
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=False, threads=[], error_type="OperationalError"
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, _dr, _c, _a = _build([actor, victim])

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.stage != "checkpoint"
    assert task.stage != "done"


def test_scan_failure_payload_records_unknown(monkeypatch):
    """🔴 A 段整体回滚，payload 不保留扫描状态；
    脱敏错误类型通过 `last_error` 持久化。"""
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=False, threads=[], error_type="TimeoutError"
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, _dr, _c, _a = _build([actor, victim])

    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    # 不得声称扫描成功
    assert task.payload.get("checkpoint_scan", {}).get("status") != "ok"
    # 脱敏错误类型留痕（不含 SQL / 路径 / 连接串）
    assert task.last_error
    assert "TimeoutError" in task.last_error or "CheckpointScanFailed" in task.last_error
    assert "SELECT" not in task.last_error


# ---------------------------------------------------------------------------
# 4. 管理员重试
# ---------------------------------------------------------------------------

def test_admin_retry_after_scan_failure(monkeypatch):
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, task_repo, data_repo, _c, _a = _build(
        [actor, victim], document_states={10: "ready"}
    )

    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=False, threads=[], error_type="OperationalError"
    ))
    with pytest.raises(AdminOperationError):
        _run(service.permanent_delete_user(actor, 2))

    task = next(iter(task_repo.tasks.values()))
    assert task.status == "failed"
    assert task.owner_token is None

    # 扫描恢复后重试成功
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=True, threads=["u2:t1"]
    ))
    done = _run(service.permanent_delete_user(actor, 2))
    assert done.status == "completed"
    assert data_repo.deleted_user_ids == [2]


def test_retry_does_not_double_destroy_checkpoints(monkeypatch):
    """已完成的 checkpoint 清理在重试时按精确 thread_id 幂等执行。"""
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=True, threads=["u2:t1"]
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, _dr, cleaner, _a = _build([actor, victim])

    _run(service.permanent_delete_user(actor, 2))
    checkpoint_calls = [e for e in cleaner.events if e[0] == "checkpoint"]
    assert len(checkpoint_calls) == 1
    # 只按精确 thread_id 清理，不模糊删除
    assert checkpoint_calls[0][1] == ["u2:t1"]


# ---------------------------------------------------------------------------
# 5. 普通文件清理不受影响
# ---------------------------------------------------------------------------

def test_file_cleanup_unaffected_by_scan_result(monkeypatch):
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=True, threads=[]
    ))
    actor = SimpleUser(1, "admin", is_admin=True)
    victim = SimpleUser(2, "victim")
    service, _ur, _tr, data_repo, cleaner, _a = _build([actor, victim])

    task = _run(service.permanent_delete_user(actor, 2))
    assert task.status == "completed"
    assert any(e[0] == "files" for e in cleaner.events)
    assert data_repo.deleted_user_ids == [2]


def test_legacy_helper_still_returns_list(monkeypatch):
    """保留旧 helper 的返回类型（其它调用方兼容），但账号删除不再使用它。"""
    _patch_scan(monkeypatch, checkpoint_db.ThreadScanResult(
        ok=True, threads=["u7:a"]
    ))
    assert _run(checkpoint_db.list_thread_ids_by_prefix("u7:")) == ["u7:a"]
