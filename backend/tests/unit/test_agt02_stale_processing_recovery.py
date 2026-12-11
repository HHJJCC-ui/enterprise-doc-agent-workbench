"""阶段四 AGT-02：陈旧 processing 任务的惰性恢复。

🔴 修复前：`_decide_existing` 对 `processing` 无条件返回 PROCESSING，
租约到期后同一 request_id 与同一 thread 都会**永久 409**，quiesce 永远判 unknown。

本文件用内存假仓储真实驱动 `IdempotencyService.claim` 的调用链，验证：
  · 未过期（含一次心跳延迟）绝不接管；
  · 租约确已过期时，同一 request_id 被 CAS 接管，新 owner 可继续执行；
  · 旧 owner 的续租 / 结算全部 CAS 失败（AGT-01 不回归）；
  · 并发接管只有一个赢家，恢复可重复执行且幂等；
  · 线程记录不一致 / checkpoint 不可用时 fail closed；
  · 停用 / 永久删除中的账号不得恢复；
  · 不同 request_id 遇到陈旧占用时只冻结、不重跑（不重复副作用）。
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import deletion_fence, write_gate
from app.services import idempotency_service as idem_mod
from app.services.deletion_fence import DeletionFencedError
from app.services.idempotency_service import ClaimStatus, IdempotencyService
from app.services.user_activity import UserInactiveError


def _run(coro):
    return asyncio.run(coro)


class _DB:
    """最小事务语义：rollback 恢复本次操作开始前的快照。"""

    def __init__(self):
        self.requests: dict[tuple[int, str], SimpleNamespace] = {}
        self.threads: dict[tuple[int, str], SimpleNamespace] = {}
        self.commits = 0
        self.rollbacks = 0
        self._snap = None

    def ensure_snapshot(self):
        if self._snap is None:
            self._snap = (copy.deepcopy(self.requests), copy.deepcopy(self.threads))

    async def commit(self):
        self.commits += 1
        self._snap = None

    async def rollback(self):
        self.rollbacks += 1
        if self._snap is not None:
            self.requests.clear()
            self.requests.update(self._snap[0])
            self.threads.clear()
            self.threads.update(self._snap[1])
            self._snap = None


class _FakeRequests:
    def __init__(self, db: _DB):
        self.db = db
        self.takeover_calls = 0
        self.writes = 0
        self._next_id = 1

    async def get_by_key(self, user_id, request_id):
        return self.db.requests.get((user_id, request_id))

    async def add_claim(self, **kw):
        self.writes += 1
        self.db.ensure_snapshot()
        row = SimpleNamespace(
            id=self._next_id,
            user_id=kw["user_id"],
            request_id=kw["request_id"],
            thread_id=kw["thread_id"],
            question_hash=kw["question_hash"],
            status="processing",
            owner_id=kw["owner_id"],
            version=1,
            lease_expires_at=kw["lease_expires_at"],
            expires_at=kw["expires_at"],
            answer=None, sources=None, model=None, error=None, completed_at=None,
        )
        self._next_id += 1
        self.db.requests[(kw["user_id"], kw["request_id"])] = row
        return row

    async def cas_takeover_stale(self, *, record_id, owner_id, version,
                                 new_owner, now, lease_expires_at):
        row = next((r for r in self.db.requests.values() if r.id == record_id), None)
        if row is None:
            return 0
        if not (row.owner_id == owner_id and row.version == version
                and row.status == "processing" and row.lease_expires_at <= now):
            return 0
        self.db.ensure_snapshot()
        row.owner_id = new_owner
        row.version += 1
        row.lease_expires_at = lease_expires_at
        self.takeover_calls += 1
        return 1

    async def cas_finish(self, *, record_id, owner_id, version, status, now,
                         answer=None, sources=None, model=None, error=None):
        row = next((r for r in self.db.requests.values() if r.id == record_id), None)
        if row is None:
            return 0
        if not (row.owner_id == owner_id and row.version == version
                and row.status == "processing"):
            return 0
        self.db.ensure_snapshot()
        row.status = status
        row.version += 1
        row.answer = answer
        row.sources = sources
        row.model = model
        row.error = error
        row.completed_at = now if status == "completed" else None
        return 1

    async def cas_renew_lease(self, *, record_id, owner_id, version, now, extra_seconds):
        row = next((r for r in self.db.requests.values() if r.id == record_id), None)
        if row is None:
            return 0
        if not (row.owner_id == owner_id and row.version == version
                and row.status == "processing"):
            return 0
        row.lease_expires_at = now + timedelta(seconds=extra_seconds)
        return 1


class _FakeThreads:
    def __init__(self, db: _DB):
        self.db = db

    async def get_by_key(self, user_id, thread_id):
        return self.db.threads.get((user_id, thread_id))

    async def ensure_row(self, user_id, thread_id):
        key = (user_id, thread_id)
        row = self.db.threads.get(key)
        if row is None:
            self.db.ensure_snapshot()
            row = SimpleNamespace(
                user_id=user_id, thread_id=thread_id, status="idle",
                active_request_id=None, owner_id=None, version=1,
                acquired_at=None, updated_at=None,
            )
            self.db.threads[key] = row
        return row

    async def cas_acquire(self, user_id, thread_id, request_id, owner_id, version, now):
        row = self.db.threads.get((user_id, thread_id))
        if row is None or row.status != "idle" or row.version != version:
            return 0
        self.db.ensure_snapshot()
        row.status = "processing"
        row.active_request_id = request_id
        row.owner_id = owner_id
        row.version += 1
        row.acquired_at = now
        return 1

    async def cas_finish(self, user_id, thread_id, active_request_id, owner_id,
                         version, status, now):
        row = self.db.threads.get((user_id, thread_id))
        if row is None:
            return 0
        if not (row.active_request_id == active_request_id
                and row.owner_id == owner_id and row.version == version):
            return 0
        self.db.ensure_snapshot()
        row.status = status
        row.active_request_id = None
        row.owner_id = None
        row.version += 1
        return 1

    async def cas_takeover(self, *, user_id, thread_id, active_request_id,
                           old_owner, new_owner, version, now):
        row = self.db.threads.get((user_id, thread_id))
        if row is None:
            return 0
        if not (row.active_request_id == active_request_id
                and row.owner_id == old_owner and row.version == version
                and row.status == "processing"):
            return 0
        self.db.ensure_snapshot()
        row.owner_id = new_owner
        row.version += 1
        row.acquired_at = now
        return 1


def _svc(db: _DB | None = None):
    db = db or _DB()
    svc = IdempotencyService(db)
    svc.requests = _FakeRequests(db)
    svc.threads = _FakeThreads(db)
    return svc, db


def _seed_stale(db: _DB, *, user_id=7, request_id="r1", thread_id="u7:t1",
                lease_ago=60, owner="old-owner", status="processing",
                thread_status="processing", thread_request_id=None):
    """造一条"请求 + 线程"都处于 processing 的陈旧现场。"""
    now = datetime.now()
    row = SimpleNamespace(
        id=1, user_id=user_id, request_id=request_id, thread_id=thread_id,
        question_hash="h", status=status, owner_id=owner, version=1,
        lease_expires_at=now - timedelta(seconds=lease_ago),
        expires_at=now + timedelta(days=1),
        answer=None, sources=None, model=None, error=None, completed_at=None,
    )
    thread = SimpleNamespace(
        user_id=user_id, thread_id=thread_id, status=thread_status,
        active_request_id=(request_id if thread_request_id is None else thread_request_id),
        owner_id=owner, version=1, acquired_at=now, updated_at=now,
    )
    db.requests[(user_id, request_id)] = row
    db.threads[(user_id, thread_id)] = thread
    return row, thread


@pytest.fixture(autouse=True)
def _isolate_process_state(monkeypatch):
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()

    async def _active(user_id):  # 默认账号有效
        return None

    monkeypatch.setattr(idem_mod, "ensure_user_active", _active)
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


def _claim(svc, *, user_id=7, request_id="r1", thread_id="u7:t1"):
    return svc.claim(user_id=user_id, request_id=request_id,
                     thread_id=thread_id, question_hash="h")


# ---------------------------------------------------------------------------
# 1-3：过期判定
# ---------------------------------------------------------------------------

def test_fresh_processing_is_not_reclaimed():
    """① 正常 processing（租约仍有效）不被回收。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=-60)  # 60 秒后才过期
    result = _run(_claim(svc))
    assert result.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 0
    assert db.requests[(7, "r1")].version == 1
    assert db.requests[(7, "r1")].owner_id == "old-owner"
    assert db.commits == 0


def test_unexpired_lease_not_taken_over():
    """② 只差 1 秒到期（模拟一次心跳延迟）也不能接管。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=-1)
    result = _run(_claim(svc))
    assert result.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 0


def test_expired_lease_is_reclaimed():
    """③ 租约确已过期 → 同一 request_id 被 CAS 接管，租约续上。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    result = _run(_claim(svc))

    assert result.status == ClaimStatus.CLAIMED
    assert result.owner_id and result.owner_id != "old-owner"
    assert result.version == 2

    row = db.requests[(7, "r1")]
    thread = db.threads[(7, "u7:t1")]
    assert row.owner_id == result.owner_id
    assert row.version == 2
    assert row.lease_expires_at > datetime.now()
    assert thread.owner_id == result.owner_id
    assert thread.version == 2
    assert thread.status == "processing"
    assert db.commits == 1


# ---------------------------------------------------------------------------
# 4-5 / 12：旧 owner 失效、新 owner 可继续、AGT-01 settlement 不回归
# ---------------------------------------------------------------------------

def test_old_owner_cannot_write_after_takeover():
    """④ 接管后旧 owner 的续租与结算全部 CAS 失败。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    claim = _run(_claim(svc))

    async def scenario():
        renewed = await svc.renew_lease(record_id=1, owner_id="old-owner", version=1)
        finished = await svc.complete(
            record_id=1, owner_id="old-owner", version=1,
            user_id=7, thread_id="u7:t1", request_id="r1",
            answer="伪造答案", sources=[], model="m",
        )
        return renewed, finished

    renewed, finished = _run(scenario())
    assert renewed is False
    assert finished is False
    row = db.requests[(7, "r1")]
    assert row.status == "processing"
    assert row.owner_id == claim.owner_id
    assert row.answer is None


def test_new_owner_can_continue():
    """⑤ 新 owner 用接管返回的 version 可以正常结算。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    claim = _run(_claim(svc))

    async def scenario():
        return await svc.complete(
            record_id=claim.record_id, owner_id=claim.owner_id,
            version=claim.version, user_id=7, thread_id="u7:t1",
            request_id="r1", answer="恢复后的答案", sources=[], model="m",
        )

    assert _run(scenario()) is True
    row = db.requests[(7, "r1")]
    thread = db.threads[(7, "u7:t1")]
    assert row.status == "completed"
    assert row.answer == "恢复后的答案"
    assert thread.status == "idle"


def test_agt01_settlement_not_regressed():
    """⑫ AGT-01：接管不改变结算 fencing —— 旧 owner 仍无法结算。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    _run(_claim(svc))

    async def scenario():
        return await svc.fail(
            record_id=1, owner_id="old-owner", version=1,
            user_id=7, thread_id="u7:t1", request_id="r1", error="late",
        )

    assert _run(scenario()) is False
    assert db.requests[(7, "r1")].status == "processing"
    assert db.requests[(7, "r1")].error is None


# ---------------------------------------------------------------------------
# 6 / 8 / 9：并发、重启、可重复执行
# ---------------------------------------------------------------------------

def test_concurrent_takeover_has_single_winner():
    """⑥ 并发接管只有一个赢家，另一个回到 PROCESSING。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)

    async def scenario():
        return await asyncio.gather(_claim(svc), _claim(svc))

    results = _run(scenario())
    statuses = [r.status for r in results]
    assert statuses.count(ClaimStatus.CLAIMED) == 1
    assert statuses.count(ClaimStatus.PROCESSING) == 1
    assert svc.requests.takeover_calls == 1
    assert db.requests[(7, "r1")].version == 2


def test_recovery_after_restart():
    """⑧ 进程重启后（新的 Service 实例）仍能从数据库现场恢复。"""
    svc1, db = _svc()
    _seed_stale(db, lease_ago=60)
    svc2, _ = _svc(db)  # 模拟重启：全新实例、同一份持久化状态
    result = _run(_claim(svc2))
    assert result.status == ClaimStatus.CLAIMED
    assert result.version == 2


def test_recovery_is_idempotent():
    """⑨ 恢复重复执行：第二次看到的是新租约，不会重复接管。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    first = _run(_claim(svc))
    second = _run(_claim(svc))
    assert first.status == ClaimStatus.CLAIMED
    assert second.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 1
    assert db.requests[(7, "r1")].version == 2


# ---------------------------------------------------------------------------
# 7 / 10 / 11：fail closed 与账号状态
# ---------------------------------------------------------------------------

def test_inconsistent_thread_fails_closed():
    """⑦ checkpoint/线程记录不一致（active_request_id 对不上）→ 不接管。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60, thread_request_id="another-request")
    result = _run(_claim(svc))
    assert result.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 0
    assert db.requests[(7, "r1")].owner_id == "old-owner"
    assert db.commits == 0


def test_missing_thread_fails_closed():
    """⑦ 线程行缺失同样视为无法确认，不接管。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    db.threads.clear()
    result = _run(_claim(svc))
    assert result.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 0


def test_deactivated_user_not_recovered(monkeypatch):
    """⑩ 账号已停用（持久化 is_active=False）不得恢复。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)

    async def _inactive(user_id):
        raise UserInactiveError(user_id, "账号已停用")

    monkeypatch.setattr(idem_mod, "ensure_user_active", _inactive)
    result = _run(_claim(svc))
    assert result.status == ClaimStatus.PROCESSING
    assert svc.requests.takeover_calls == 0


def test_deletion_fenced_user_not_recovered():
    """⑪ 账号永久删除期间（fence + gate 关闭）直接拒绝 claim。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)
    deletion_fence.register(7, "perm-token")
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await _claim(svc)

    _run(scenario())
    assert svc.requests.takeover_calls == 0
    assert db.requests[(7, "r1")].owner_id == "old-owner"


# ---------------------------------------------------------------------------
# 不同 request_id 遇到陈旧占用：只冻结，不重跑
# ---------------------------------------------------------------------------

def test_stale_busy_thread_is_settled_not_rerun():
    """新请求遇到被陈旧请求占用的 thread → 冻结会话，不重跑别人的图。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=60)

    result = _run(_claim(svc, request_id="r2", thread_id="u7:t1"))

    assert result.status == ClaimStatus.THREAD_RECOVERY_REQUIRED
    assert svc.requests.takeover_calls == 0
    assert svc.requests.writes == 0          # 没有为新请求新建 processing 行
    assert db.requests[(7, "r1")].status == "recovery_required"
    assert db.threads[(7, "u7:t1")].status == "recovery_required"
    assert db.threads[(7, "u7:t1")].active_request_id is None
    assert db.commits == 1


def test_fresh_busy_thread_still_thread_busy():
    """未过期的在途占用保持 THREAD_BUSY，不误冻结。"""
    svc, db = _svc()
    _seed_stale(db, lease_ago=-60)

    result = _run(_claim(svc, request_id="r2", thread_id="u7:t1"))
    assert result.status == ClaimStatus.THREAD_BUSY
    assert db.requests[(7, "r1")].status == "processing"
    assert db.threads[(7, "u7:t1")].status == "processing"
