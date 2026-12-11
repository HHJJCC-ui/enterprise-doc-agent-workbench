"""T6：Redis 协调层语义 + 路由有限等待/回查。

两条铁律（上一版测试踩过的坑）：
  1. 🔴 必须打**真实** `RedisCoordinator`：只测本地 `resolve()` 镜像或 MemoryCoordinator，
     会让 peek 位置参数、logger 未定义、Lua 返回值这类缺陷全部逃逸。
  2. 🔴 必须打**真实路由**：`claim → 等待 → 回查 MySQL → 回放/409` 的分支只在
     `agent_chat` 里，镜像函数测不到状态码与响应模型。

不连库、不连 Redis：用最小 FakeRedis 客户端 + dependency_overrides。
异步一律 `asyncio.run`（项目未装 pytest-asyncio，见 tests/unit/test_agent_loop.py）。
"""
import asyncio

import httpx
import pytest

from app.api.dependencies import (
    get_conversation_repository, get_current_user, get_idempotency_service,
)
from app.core.redis_coordinator import RedisCoordinator
from app.main import app
from app.services.idempotency_service import ClaimResult, ClaimStatus

# 标准 UUIDv4，供路由级用例固定 request_id。
REQUEST_ID = "0f0e0d0c-0b0a-4908-8706-050403020100"


def run(coro):
    return asyncio.run(coro)


class FakeRedis:
    """只实现协调层用到的 5 个命令，返回值对齐 redis-py 语义。

    set(nx=True) 失败返回 None（不是 False）；
    eval 只在 owner 完全相等时删键并返回 1，否则返回 0。
    """

    def __init__(self, fail=(), transition_after=None):
        self.fail = set(fail)
        self.transition_after = transition_after
        self.lock = {}
        self.hash = {}
        self.hset_calls = []
        self.polls = 0

    async def set(self, key, value, nx=False, px=None):
        if "set" in self.fail:
            raise ConnectionError("boom")
        if nx and key in self.lock:
            return None
        self.lock[key] = value
        return True

    async def hset(self, key, mapping=None):
        if "hset" in self.fail:
            raise ConnectionError("boom")
        self.hset_calls.append((key, dict(mapping or {})))
        self.hash.setdefault(key, {}).update(mapping or {})
        return 1

    async def expire(self, key, ttl):
        return True

    async def hgetall(self, key):
        if "hgetall" in self.fail:
            raise ConnectionError("boom")
        self.polls += 1
        if self.transition_after is not None and self.polls > self.transition_after:
            return {"status": "completed", "owner_id": "o1"}
        return dict(self.hash.get(key, {}))

    async def eval(self, script, numkeys, key, owner):
        if "eval" in self.fail:
            raise ConnectionError("boom")
        if self.lock.get(key) == owner:
            self.lock.pop(key, None)
            return 1
        return 0


# ---------------------------------------------------------------- 协调层语义

def test_mark_processing_set_nx_semantics():
    fc = FakeRedis()
    c = RedisCoordinator(fc)
    first = run(c.mark_processing(user_id=1, request_id="r", owner_id="o1"))
    second = run(c.mark_processing(user_id=1, request_id="r", owner_id="o2"))
    assert (first, second) == (True, False)
    assert run(c.peek(user_id=1, request_id="r")) == {
        "owner_id": "o1", "status": "processing",
    }


def test_settle_wrong_owner_never_touches_state():
    """Lua 释放失败（owner 不匹配）时，绝不能覆盖新 owner 的 processing。"""
    fc = FakeRedis()
    c = RedisCoordinator(fc)
    run(c.mark_processing(user_id=1, request_id="r", owner_id="o1"))
    before = len(fc.hset_calls)
    run(c.settle(user_id=1, request_id="r", owner_id="stale", status="failed"))
    assert fc.lock["idem:lock:{1}:r"] == "o1"
    assert run(c.peek(user_id=1, request_id="r"))["status"] == "processing"
    assert len(fc.hset_calls) == before, "错 owner 的 settle 不得写状态"


def test_settle_right_owner_releases_and_writes_terminal():
    fc = FakeRedis()
    c = RedisCoordinator(fc)
    run(c.mark_processing(user_id=1, request_id="r", owner_id="o1"))
    run(c.settle(user_id=1, request_id="r", owner_id="o1", status="completed"))
    assert "idem:lock:{1}:r" not in fc.lock
    assert run(c.peek(user_id=1, request_id="r"))["status"] == "completed"


def test_wait_for_terminal_three_outcomes():
    """completed / timeout / lost 三态，且 peek 必须以关键字参数调用。"""
    fc = FakeRedis(transition_after=2)
    c = RedisCoordinator(fc)
    run(c.mark_processing(user_id=1, request_id="r", owner_id="o1"))
    assert run(c.wait_for_terminal(user_id=1, request_id="r")) == "completed"

    fc2 = FakeRedis()
    c2 = RedisCoordinator(fc2)
    run(c2.mark_processing(user_id=1, request_id="r", owner_id="o1"))
    assert run(c2.wait_for_terminal(user_id=1, request_id="r")) == "timeout"

    fc3 = FakeRedis()
    c3 = RedisCoordinator(fc3)
    assert run(c3.wait_for_terminal(user_id=1, request_id="never")) == "lost"


def test_redis_failure_degrades_to_none_not_raise():
    """Redis 故障一律降级（None / False / 静默），绝不把 500 抛给调用方。"""
    fc = FakeRedis(fail={"hgetall", "set", "eval"})
    c = RedisCoordinator(fc)
    assert run(c.peek(user_id=1, request_id="r")) is None
    assert run(c.mark_processing(user_id=1, request_id="r", owner_id="o1")) is False
    run(c.settle(user_id=1, request_id="r", owner_id="o1", status="completed"))


# ---------------------------------------------------------------- 路由行为

class FakeUser:
    id = 52


class FakeRepo:
    async def get_by_thread(self, user_id, thread_id):
        return object()

    async def touch(self, conv, title=None):
        return conv

    async def commit(self):
        return None


class FakeCoordinator:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    async def wait_for_terminal(self, *, user_id, request_id):
        self.calls.append((user_id, request_id))
        return self.outcome


class FakeService:
    """与真实 IdempotencyService 的对外形状对齐：必须有 coordinator 属性。"""

    coordinator = None

    def __init__(self, status, replay=None, coordinator=None):
        self.result = ClaimResult(status, detail="x")
        self.coordinator = coordinator
        self.replay_result = ClaimResult(
            ClaimStatus.COMPLETED,
            replay=replay or {"answer": "A", "sources": [], "model": "m"},
        )
        self.replay_calls = []

    async def claim(self, **kw):
        return self.result

    async def replay(self, **kw):
        self.replay_calls.append(kw)
        return self.replay_result

    async def complete(self, **kw):
        return True

    async def fail(self, **kw):
        return True

    async def mark_recovery_required(self, **kw):
        return True


def call_agent(svc):
    app.dependency_overrides[get_current_user] = lambda: FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: svc

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(
                "/api/v1/chat/agent",
                json={"question": "测试", "thread_id": "u52:t"},
                headers={"Idempotency-Key": REQUEST_ID},
            )

    try:
        return run(scenario())
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("outcome", ["completed", "lost", "timeout"])
def test_processing_waits_then_replays_from_mysql(outcome):
    """三种等待结果都必须回查 MySQL —— Redis 终态不是结果。"""
    coord = FakeCoordinator(outcome)
    svc = FakeService(ClaimStatus.PROCESSING, coordinator=coord)
    res = call_agent(svc)
    assert res.status_code == 200, res.text
    assert res.json()["answer"] == "A"
    assert len(svc.replay_calls) == 1
    assert coord.calls == [(52, REQUEST_ID)]


@pytest.mark.parametrize("outcome", ["failed", "recovery_required"])
def test_processing_frozen_terminal_is_409_without_recheck(outcome):
    """冻结态直接 409，不回查 —— 不放宽 D7=A。"""
    coord = FakeCoordinator(outcome)
    svc = FakeService(ClaimStatus.PROCESSING, coordinator=coord)
    res = call_agent(svc)
    assert res.status_code == 409, res.text
    assert svc.replay_calls == []


def test_s5_redis_completed_but_mysql_frozen_must_409():
    """🔴 Redis 说 completed、MySQL 说冻结：必须以 MySQL 为准返回 409。"""
    coord = FakeCoordinator("completed")
    svc = FakeService(ClaimStatus.PROCESSING, coordinator=coord)
    svc.replay_result = ClaimResult(ClaimStatus.RECOVERY_REQUIRED, detail="frozen")
    res = call_agent(svc)
    assert res.status_code == 409, res.text
    assert len(svc.replay_calls) == 1, "必须回查 MySQL 才能发现冻结"


def test_coordinator_none_keeps_legacy_409():
    """Redis 未启用 = 完全走 T5a 旧路径：立即 409，不等待不回查。"""
    svc = FakeService(ClaimStatus.PROCESSING, coordinator=None)
    res = call_agent(svc)
    assert res.status_code == 409, res.text
    assert svc.replay_calls == []
