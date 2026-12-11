"""阶段三 DEL-02：claim / claim_resume / cancel_pending 必须纳入 write_gate 许可。

🔴 修复前：三个操作只有路由层的一次性 `deletion_fence.ensure_writable()`，
不在 `write_gate.acquire_async()` 许可内 → 检查通过后账号永久删除关闭 gate，
claim 仍继续写入 processing 行（TOCTOU 窗口）。

本文件用**并发屏障 / 事件**实际制造竞态，并验证：
  · gate 关闭后三个操作全部被拒绝，且数据库零状态变更；
  · 持有 permit 期间启动账号删除，permit 释放前删除方必须等待；
  · permit 在成功 / 失败 / 异常 / 取消路径都正确释放（无泄漏、无死锁）。
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError
from app.services.idempotency_service import ClaimStatus, IdempotencyService


def _run(coro):
    return asyncio.run(coro)


class _Requests:
    def __init__(self):
        self.rows: dict[tuple[int, str], object] = {}
        self.writes = 0

    async def get_by_key(self, user_id, request_id):
        return self.rows.get((user_id, request_id))

    async def add_claim(self, **kw):
        self.writes += 1
        raise AssertionError("permit 被拒时不得写数据库")


class _Threads:
    def __init__(self):
        self.writes = 0

    async def ensure_row(self, user_id, thread_id):
        self.writes += 1
        raise AssertionError("permit 被拒时不得写数据库")

    async def get_by_key(self, user_id, thread_id):
        return None


class _DB:
    async def rollback(self):
        return None

    async def commit(self):
        return None


def _svc():
    svc = IdempotencyService(_DB())
    svc.requests = _Requests()
    svc.threads = _Threads()
    return svc


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


# ---------------------------------------------------------------------------
# 1. gate 关闭后必须拒绝，且数据库零状态变更
# ---------------------------------------------------------------------------

def test_claim_rejected_when_gate_closed():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")

    _run(scenario())
    assert svc.requests.writes == 0
    assert svc.threads.writes == 0


def test_claim_resume_rejected_when_gate_closed():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim_resume(user_id=7, request_id="r1", thread_id="u7:t1")

    _run(scenario())
    assert svc.requests.writes == 0


def test_cancel_pending_rejected_when_gate_closed():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.cancel_pending(user_id=7, request_id="r1", thread_id="u7:t1")

    _run(scenario())
    assert svc.requests.writes == 0


def test_fence_rejected_before_any_db_write():
    """fence 已注册（账号删除已开始）时同样拒绝。"""
    svc = _svc()
    deletion_fence.register(7, "perm-token")

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")

    _run(scenario())
    assert svc.requests.writes == 0


# ---------------------------------------------------------------------------
# 2. 持有 permit 期间启动账号删除 → 删除方必须等待
# ---------------------------------------------------------------------------

def test_account_deletion_waits_for_in_flight_claim_permit():
    """🔴 claim 持有 permit 时，删除方 drain 必须等待，不能直接进入外部清理。"""
    svc = _svc()
    entered = asyncio.Event()
    release = asyncio.Event()

    class _SlowRequests(_Requests):
        async def get_by_key(self, user_id, request_id):
            entered.set()
            await release.wait()
            return None

    svc.requests = _SlowRequests()

    async def scenario():
        claim_task = asyncio.create_task(
            svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                      question_hash="h")
        )
        await entered.wait()
        # claim 正在持有 permit
        assert write_gate.active_count(7) == 1

        # 账号删除开始：关闭 gate 并等待在途退出
        write_gate.close(7)
        drained = await write_gate.drain(7, timeout=0.2, poll=0.01)
        assert drained is False          # 🔴 仍在途，删除方必须继续等

        release.set()
        with pytest.raises(Exception):
            await claim_task              # 后续 DB 写入会失败（Fake），但 permit 已释放

        drained_after = await write_gate.drain(7, timeout=0.2, poll=0.01)
        assert drained_after is True      # permit 已释放

    _run(scenario())


def test_new_claim_rejected_after_gate_closed_while_old_permit_held():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim(user_id=7, request_id="r2", thread_id="u7:t2",
                            question_hash="h")
        # 🔴 删除期间不会出现新的有效 Agent 执行许可
        assert write_gate.active_count(7) == 0

    _run(scenario())


# ---------------------------------------------------------------------------
# 3. permit 在所有路径都正确释放
# ---------------------------------------------------------------------------

def test_permit_released_on_success_path():
    svc = _svc()
    svc.requests.rows[(7, "r1")] = None

    async def scenario():
        # 让 _claim_impl 在拿到 permit 后正常返回（记录不存在 → 继续写，Fake 抛错）
        with pytest.raises(Exception):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")
        assert write_gate.active_count(7) == 0

    _run(scenario())


def test_permit_released_on_exception_path():
    svc = _svc()

    class _Boom(_Requests):
        async def get_by_key(self, user_id, request_id):
            raise RuntimeError("db down")

    svc.requests = _Boom()

    async def scenario():
        with pytest.raises(RuntimeError):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")
        assert write_gate.active_count(7) == 0

    _run(scenario())


def test_permit_released_on_cancellation():
    svc = _svc()
    started = asyncio.Event()

    class _Hang(_Requests):
        async def get_by_key(self, user_id, request_id):
            started.set()
            await asyncio.sleep(10)
            return None

    svc.requests = _Hang()

    async def scenario():
        task = asyncio.create_task(
            svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                      question_hash="h")
        )
        await started.wait()
        assert write_gate.active_count(7) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 🔴 取消路径也必须释放 permit（无泄漏）
        assert write_gate.active_count(7) == 0

    _run(scenario())


# ---------------------------------------------------------------------------
# 4. 无死锁 / 并发
# ---------------------------------------------------------------------------

def test_concurrent_claims_do_not_deadlock():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        results = await asyncio.gather(
            *[svc.claim(user_id=7, request_id=f"r{i}", thread_id=f"u7:t{i}",
                        question_hash="h") for i in range(5)],
            return_exceptions=True,
        )
        assert all(isinstance(r, DeletionFencedError) for r in results)
        assert write_gate.active_count(7) == 0

    _run(scenario())


def test_permit_released_allows_other_requests():
    svc = _svc()

    async def scenario():
        # 第一次失败（Fake 抛错），permit 释放
        with pytest.raises(Exception):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")
        assert write_gate.active_count(7) == 0
        # 第二次仍能进入（gate 未关闭）
        with pytest.raises(Exception):
            await svc.claim(user_id=7, request_id="r2", thread_id="u7:t2",
                            question_hash="h")
        assert write_gate.active_count(7) == 0

    _run(scenario())


# ---------------------------------------------------------------------------
# 5. 不同用户隔离 + AGT-04 不受影响
# ---------------------------------------------------------------------------

def test_gate_is_per_user():
    svc = _svc()
    write_gate.close(7)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")
        # 用户 8 不受影响
        with pytest.raises(Exception) as exc:
            await svc.claim(user_id=8, request_id="r1", thread_id="u8:t1",
                            question_hash="h")
        assert not isinstance(exc.value, DeletionFencedError)

    _run(scenario())


def test_deactivation_fence_also_blocks_claim():
    """AGT-04 普通停用注册的 fence 同样阻止 claim。"""
    from app.services.admin_service import DEACTIVATION_FENCE_TOKEN

    svc = _svc()
    deletion_fence.register(7, DEACTIVATION_FENCE_TOKEN)

    async def scenario():
        with pytest.raises(DeletionFencedError):
            await svc.claim(user_id=7, request_id="r1", thread_id="u7:t1",
                            question_hash="h")

    _run(scenario())
    assert ClaimStatus is not None
