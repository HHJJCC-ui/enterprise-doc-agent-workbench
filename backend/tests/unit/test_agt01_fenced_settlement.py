"""AGT-01 / DEL-01 回归测试：写入许可被拒时必须结算已 claim 的幂等记录。

缺陷（审计确认）
----------------
`claim()` 已经把 `agent_requests` / `thread_execution` 置为 `processing` 之后，
如果 `write_gate.acquire_async()` 因为账号删除已开始而抛 `DeletionFencedError`，
旧实现**完全不结算**：

  * `stream.py::_events` / `_resume_events` 的 `except DeletionFencedError`
    只发 error / done 帧；
  * `agent.py` 的 `except DeletionFencedError` 把结算包在 `_settle_permitted`
    里，而它自己也要申请许可 → 门已关闭 → 结算被丢弃。

后果：记录永久停在 `processing` → 租约过期后被 `classify_inflight_requests`
判为 `unknown` → `AccountDeletionService.quiesce` 永久 fail closed。

本文件覆盖（单测层，不连数据库）
--------------------------------
  A  SSE 入口：许可在入口被拒 → 必须结算成 failed，且不执行 Agent / Tool
  B  非流式入口：同上
  C  CAS 冲突：owner / version 已变 → 不覆盖其他执行者，不重试
  D  重复结算：幂等，不产生状态污染
  +  `_run_agent_fenced` 区分「入口被拒」与「执行中途 fence」
  +  `_resume_events` 必须用 mark_recovery_required（不能用 fail）
  +  门开着时行为与修复前逐字一致（不削弱正常路径）
  +  纯生成模式（svc / claim 均为 None）不得触发结算
"""
from __future__ import annotations

import asyncio

import pytest

from app.api.routes import agent as A
from app.api.routes import stream as S
from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError
from app.services.idempotency_service import ClaimResult, ClaimStatus
from app.services.task_settlement import settle_task_state

_USER = 9052
_THREAD = f"u{_USER}:agt01"
_REQUEST_ID = "11111111-2222-4333-8444-555555555555"


class _RecordingService:
    """与真实 IdempotencyService 形状一致的替身，只记录调用。"""

    coordinator = None

    def __init__(self, *, cas_result=True, raise_on=None, on_claim=None):
        self.calls: list[tuple[str, dict]] = []
        self.cas_result = cas_result
        self.raise_on = raise_on
        self.on_claim = on_claim

    async def _record(self, method: str, kw: dict):
        self.calls.append((method, kw))
        if self.raise_on == method:
            raise RuntimeError("模拟结算失败")
        return self.cas_result

    async def claim(self, **kw):
        # 模拟「claim 成功之后、申请写入许可之前」删除流程关闭了门。
        if self.on_claim is not None:
            self.on_claim()
        return ClaimResult(ClaimStatus.CLAIMED, record_id=1,
                           owner_id="owner-1", version=1)

    async def complete(self, **kw):
        return await self._record("complete", kw)

    async def fail(self, **kw):
        return await self._record("fail", kw)

    async def mark_recovery_required(self, **kw):
        return await self._record("mark_recovery_required", kw)

    async def pause_for_confirmation(self, **kw):
        return await self._record("pause_for_confirmation", kw)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]


def _claim() -> ClaimResult:
    return ClaimResult(ClaimStatus.CLAIMED, record_id=1,
                       owner_id="owner-1", version=1)


@pytest.fixture(autouse=True)
def _clean_gates():
    write_gate.reset_for_test()
    deletion_fence.unregister(_USER)
    yield
    write_gate.reset_for_test()
    deletion_fence.unregister(_USER)


# ---------------------------------------------------------------------------
# A：SSE 入口
# ---------------------------------------------------------------------------

def test_A_sse_permit_refused_settles_request_and_never_runs_agent(monkeypatch):
    """SSE：许可在入口被拒 → 结算成 failed，且 Agent / Tool 一次都没跑。"""
    svc = _RecordingService()
    executed: list[str] = []

    async def _boom(*a, **k):
        executed.append("_events_impl")
        raise AssertionError("许可被拒后不得进入 _events_impl")

    monkeypatch.setattr(S, "_events_impl", _boom)
    write_gate.close(_USER)

    async def scenario():
        gen = S._events("问题", _USER, _THREAD,
                        request_id=_REQUEST_ID, svc=svc, claim=_claim())
        frames = [f async for f in gen]
        await gen.aclose()
        return frames

    frames = asyncio.run(scenario())

    assert executed == [], "不得执行 Agent"
    assert any("event: error" in f for f in frames)
    assert any("event: done" in f for f in frames)
    # 结算必须是正式状态机方法，且用的是 fail（从未执行 → 结果确定）
    assert svc.methods() == ["fail"], svc.calls
    kw = svc.calls[0][1]
    assert kw["error"] == "deletion_fenced_before_start"
    assert kw["record_id"] == 1
    assert kw["owner_id"] == "owner-1"
    assert kw["version"] == 1
    assert kw["user_id"] == _USER
    assert kw["thread_id"] == _THREAD
    assert kw["request_id"] == _REQUEST_ID


def test_A2_sse_pure_generation_mode_never_settles(monkeypatch):
    """纯生成模式（svc / claim 均为 None）不得触发结算，保持旧行为。"""
    write_gate.close(_USER)

    async def scenario():
        gen = S._events("问题", _USER, _THREAD, svc=None, claim=None)
        frames = [f async for f in gen]
        await gen.aclose()
        return frames

    frames = asyncio.run(scenario())
    assert any("event: error" in f for f in frames)


def test_A3_sse_mid_run_fence_keeps_original_settlement(monkeypatch):
    """已取得许可并进入 _events_impl 后，结算仍由 _events_impl 自己负责。

    本测试只断言外层不会重复结算（permitted=True 时不走无许可终结通道）。
    """
    svc = _RecordingService()

    async def _impl(*a, **k):
        # 模拟 _events_impl 内部已经按原语义结算并给出 error 帧
        await svc.fail(record_id=1, owner_id="owner-1", version=1,
                       user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
                       error="deletionfencederror")
        yield S.sse("error", {"message": "该账号正在被删除，本次请求已终止"})

    monkeypatch.setattr(S, "_events_impl", _impl)

    async def scenario():
        gen = S._events("问题", _USER, _THREAD,
                        request_id=_REQUEST_ID, svc=svc, claim=_claim())
        frames = [f async for f in gen]
        await gen.aclose()
        return frames

    asyncio.run(scenario())
    # 只有 _events_impl 自己那一次结算，外层不得追加第二次
    assert svc.methods() == ["fail"], svc.calls


def test_A4_sse_resume_permit_refused_uses_recovery_required(monkeypatch):
    """确认恢复流：许可在入口被拒 → 必须用 mark_recovery_required。

    不能用 fail()：暂停时 checkpoint 里已经有一条没有 ToolMessage 的
    `AIMessage(tool_calls=[...])`，把会话放回 idle 会让下一轮直接 400。
    """
    svc = _RecordingService()

    async def _boom(*a, **k):
        raise AssertionError("许可被拒后不得进入 _resume_events_impl")

    monkeypatch.setattr(S, "_resume_events_impl", _boom)
    write_gate.close(_USER)

    async def scenario():
        gen = S._resume_events(claim=_claim(), request_id=_REQUEST_ID,
                               thread_id=_THREAD, user_id=_USER, svc=svc)
        frames = [f async for f in gen]
        await gen.aclose()
        return frames

    frames = asyncio.run(scenario())
    assert any("event: error" in f for f in frames)
    assert svc.methods() == ["mark_recovery_required"], svc.calls
    assert svc.calls[0][1]["reason"] == "deletion_fenced_before_resume"


# ---------------------------------------------------------------------------
# B：非流式入口
# ---------------------------------------------------------------------------

def test_B_non_stream_permit_refused_settles_and_never_runs_agent(monkeypatch):
    """非流式：claim 成功后许可被拒 → 409 + 结算成 failed，且 Agent 一次都没跑。

    🔴 门必须在 **claim 之后** 关闭：路由入口的 `ensure_owned_conversation`
    自己就要申请写入许可，门一开始就关着的话请求会死在 claim 之前，
    根本不会留下 processing 记录，也就不构成 AGT-01 场景。
    """
    import httpx

    from app.api.dependencies import (
        get_conversation_repository, get_current_user, get_idempotency_service,
    )
    from app.main import app

    svc = _RecordingService(on_claim=lambda: write_gate.close(_USER))
    runs: list[str] = []

    async def fake_run(question, user_id, thread_id, request_id=None, **kwargs):
        runs.append(request_id)
        raise AssertionError("许可被拒后不得执行 Agent")

    class _FakeUser:
        id = _USER

    class _FakeRepo:
        async def get_by_thread(self, user_id, thread_id):
            return object()

        async def touch(self, conv, title=None):
            return conv

        async def commit(self):
            return None

    monkeypatch.setattr(A, "run_react_agent", fake_run)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: svc
    try:
        async def scenario():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as c:
                return await c.post(
                    "/api/v1/chat/agent",
                    json={"question": "测试", "thread_id": _THREAD},
                )

        res = asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 409, res.text
    assert runs == [], "不得执行 Agent"
    assert svc.methods() == ["fail"], svc.calls
    assert svc.calls[0][1]["error"] == "deletion_fenced_before_start"


def test_B2_run_agent_fenced_distinguishes_before_start_from_mid_run():
    """_run_agent_fenced 必须区分「入口被拒」与「执行中途 fence」。"""

    async def _never_started():
        write_gate.close(_USER)
        coro = asyncio.sleep(0.01)
        try:
            with pytest.raises(A._FencedBeforeStart):
                await A._run_agent_fenced(coro, _USER)
        finally:
            coro.close()
        write_gate.open(_USER)

    asyncio.run(_never_started())

    async def _mid_run():
        # 许可已取得；执行中途 fence 触发 → 必须抛**原始** DeletionFencedError
        started = asyncio.Event()

        async def _agent():
            started.set()
            await asyncio.sleep(5)          # 让轮询循环有机会检查 fence
            return "never"

        task_coro = _agent()
        gate_task = asyncio.ensure_future(A._run_agent_fenced(task_coro, _USER))
        await started.wait()
        deletion_fence.register(_USER)       # 执行中途才注册 fence
        try:
            with pytest.raises(DeletionFencedError) as exc:
                await gate_task
            assert not isinstance(exc.value, A._FencedBeforeStart)
        finally:
            deletion_fence.unregister(_USER)

    asyncio.run(_mid_run())


# ---------------------------------------------------------------------------
# C：CAS 冲突
# ---------------------------------------------------------------------------

def test_C_cas_conflict_is_not_forced_over():
    """CAS 不命中（owner / version 已变）→ 返回 False，绝不重试、绝不换方法。"""
    svc = _RecordingService(cas_result=False)
    write_gate.close(_USER)

    ok = asyncio.run(settle_task_state(
        svc=svc, method="fail", claim=_claim(),
        user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
        context="unit_cas_conflict", error="deletion_fenced_before_start",
    ))

    assert ok is False
    # 只尝试一次、只用同一个方法 —— 不覆盖其他执行者的状态
    assert svc.methods() == ["fail"], svc.calls


def test_C2_settlement_failure_is_logged_not_swallowed(caplog):
    """结算本身抛异常 → ERROR 级别记录，不静默吞掉，也不向上抛。"""
    import logging

    svc = _RecordingService(raise_on="fail")
    write_gate.close(_USER)

    with caplog.at_level(logging.ERROR, logger="app.services.task_settlement"):
        ok = asyncio.run(settle_task_state(
            svc=svc, method="fail", claim=_claim(),
            user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
            context="unit_settle_error", error="deletion_fenced_before_start",
        ))

    assert ok is None
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors, "结算失败必须按 ERROR 记录"
    msg = errors[0].getMessage()
    assert _REQUEST_ID in msg and _THREAD in msg and str(_USER) in msg
    # 不允许把敏感参数写进日志
    assert "password" not in msg.lower() and "token" not in msg.lower()


# ---------------------------------------------------------------------------
# D：重复结算
# ---------------------------------------------------------------------------

def test_D_repeat_settlement_is_idempotent():
    """重复触发拒绝路径：每次都是一次独立 CAS，不产生额外状态污染。"""
    svc = _RecordingService()
    write_gate.close(_USER)

    async def scenario():
        first = await settle_task_state(
            svc=svc, method="fail", claim=_claim(),
            user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
            context="unit_repeat_1", error="deletion_fenced_before_start",
        )
        second = await settle_task_state(
            svc=svc, method="fail", claim=_claim(),
            user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
            context="unit_repeat_2", error="deletion_fenced_before_start",
        )
        return first, second

    first, second = asyncio.run(scenario())
    assert first is True
    # 真实库里第二次 CAS 会因为 status 已不是 processing 而不命中；
    # 这里替身固定返回 True，只断言"不抛异常、不换方法、不做第三次写入"。
    assert second is True
    assert svc.methods() == ["fail", "fail"], svc.calls


# ---------------------------------------------------------------------------
# 不削弱正常路径
# ---------------------------------------------------------------------------

def test_gate_open_uses_permitted_path_and_never_reopens_gate():
    """门开着时必须在写入许可内结算，行为与修复前逐字一致。"""
    svc = _RecordingService()

    ok = asyncio.run(settle_task_state(
        svc=svc, method="complete", claim=_claim(),
        user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
        context="unit_normal", answer="a", sources=[], model="m",
    ))
    assert ok is True
    assert svc.methods() == ["complete"]
    # 结算不得把门重新打开
    assert write_gate.is_closed(_USER) is False


def test_settle_never_reopens_closed_gate():
    """无许可终结通道绝不能把 write_gate 重新打开。"""
    svc = _RecordingService()
    write_gate.close(_USER)

    asyncio.run(settle_task_state(
        svc=svc, method="fail", claim=_claim(),
        user_id=_USER, thread_id=_THREAD, request_id=_REQUEST_ID,
        context="unit_no_reopen", error="deletion_fenced_before_start",
    ))
    assert write_gate.is_closed(_USER) is True, "结算不得重新开放写入许可"
