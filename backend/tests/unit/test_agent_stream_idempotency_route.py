"""T5b：/chat/stream 接入幂等 Service 的真实路由测试。

不连库、不调 LLM：三个依赖全部 dependency_overrides，
build_react_graph 换编译好的 mini graph，checkpointer 换 MemorySaver。
🔴 除「消费端取消 / aclose」两条（ASGITransport 无法模拟客户端断流）外，
   其余全部用 ASGITransport 打真实路由 —— 只调 _events 测不到 409 / 422 / 回放。
"""
import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, TypedDict

import httpx
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph
from langgraph.graph.message import add_messages

from app.api.dependencies import (
    get_conversation_repository, get_current_user, get_idempotency_service,
)
from app.api.routes import stream as S
from app.main import app
from app.services.idempotency_service import ClaimResult, ClaimStatus
from app.utils.idempotency import compute_question_hash


class _FakeUser:
    id = 52


class _FakeRepo:
    async def get_by_thread(self, user_id, thread_id):
        return object()

    async def touch(self, conv, title=None):
        return conv

    async def commit(self):
        return None


class _FakeService:
    """用 setup() 初始化，保持类定义里没有构造器方法。"""

    # T6：路由会读 svc.coordinator 决定是否有限等待；替身必须与真实 Service 形状一致，
    # 否则 PROCESSING 用例会在 AttributeError 上变成 500（实测过）。
    coordinator = None

    def setup(self):
        self.result = ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1)
        self.claims = []
        self.completed = []
        self.failed = []
        self.recovery = []
        return self

    async def claim(self, **kw):
        self.claims.append(kw)
        return self.result

    async def complete(self, **kw):
        self.completed.append(kw)
        return True

    async def fail(self, **kw):
        self.failed.append(kw)
        return True

    async def mark_recovery_required(self, **kw):
        self.recovery.append(kw)
        return True


class _GraphState(TypedDict):
    messages: Annotated[list, add_messages]


def _make_graph(mode):
    """编译一个只做一件事的 mini graph，让帧序列与调用次数完全可控。"""
    async def node(state):
        mode["calls"] += 1
        if mode["kind"] == "sleep":
            await asyncio.sleep(10)
        if mode["kind"] == "boom":
            raise RuntimeError("上游敏感信息")
        msg = AIMessage(content="固定答案")
        msg.response_metadata = {"model_name": "deepseek-flash"}
        return {"messages": [msg]}

    g = StateGraph(_GraphState)
    g.add_node("n", node)
    g.add_edge(START, "n")
    return g.compile(checkpointer=MemorySaver())


@pytest.fixture
def wired(monkeypatch):
    svc = _FakeService().setup()
    mode = {"kind": "ok", "calls": 0}

    @asynccontextmanager
    async def fake_ctx():
        yield MemorySaver()

    monkeypatch.setattr(S, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(
        S, "build_react_graph",
        lambda user_id, checkpointer=None, **kwargs: _make_graph(mode),
    )
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: svc
    yield svc, mode
    app.dependency_overrides.clear()


def _call(headers=None, body=None):
    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(
                "/api/v1/chat/stream",
                json=body or {"question": "测试", "thread_id": "u52:test"},
                headers=headers or {},
            )
    return asyncio.run(scenario())


def _frames(res):
    return [line.replace("event: ", "")
            for line in res.text.splitlines() if line.startswith("event: ")]


def _data(res, event):
    for block in res.text.split("\n\n"):
        if block.startswith("event: " + event + "\n"):
            return json.loads(block.split("data: ", 1)[1])
    return None


def test_missing_header_still_claims(wired):
    svc, mode = wired
    res = _call()
    assert res.status_code == 200
    assert uuid.UUID(svc.claims[0]["request_id"]).version == 4
    assert _frames(res) == ["stage", "stage", "answer", "done"]
    assert len(svc.completed) == 1
    assert mode["calls"] == 1


def test_valid_header_normalized(wired):
    svc, _ = wired
    upper = "A0B1C2D3-4E5F-4A7B-8C9D-0E1F2A3B4C5D"
    res = _call(headers={"Idempotency-Key": upper})
    assert res.status_code == 200
    assert svc.claims[0]["request_id"] == upper.lower()


def test_invalid_header_422_without_claim(wired):
    svc, mode = wired
    res = _call(headers={"Idempotency-Key": "not-a-uuid"})
    assert res.status_code == 422
    assert svc.claims == []
    assert mode["calls"] == 0


def test_claim_receives_hash_and_ids(wired):
    svc, _ = wired
    _call()
    kw = svc.claims[0]
    assert kw["user_id"] == 52
    assert kw["thread_id"] == "u52:test"
    assert kw["question_hash"] == compute_question_hash("测试")


def test_normal_run_emits_frames(wired):
    res = _call()
    assert _frames(res) == ["stage", "stage", "answer", "done"]
    assert _data(res, "answer")["answer"] == "固定答案"
    assert isinstance(_data(res, "done")["elapsed_ms"], int)


def test_complete_receives_result(wired):
    svc, _ = wired
    _call()
    kw = svc.completed[0]
    assert kw["answer"] == "固定答案"
    assert kw["model"] == "deepseek-flash"
    assert kw["sources"] == []
    assert kw["request_id"] == svc.claims[0]["request_id"]


def test_complete_happens_before_done_frame(wired, monkeypatch):
    svc, _ = wired
    order = []
    orig_sse = S.sse
    orig_complete = svc.complete

    def spy_sse(event, data):
        if event == "done":
            order.append("done")
        return orig_sse(event, data)

    async def spy_complete(**kw):
        order.append("complete")
        return await orig_complete(**kw)

    monkeypatch.setattr(S, "sse", spy_sse)
    svc.complete = spy_complete
    _call()
    assert order == ["complete", "done"]


def test_completed_replays_without_graph(wired):
    svc, mode = wired
    svc.result = ClaimResult(ClaimStatus.COMPLETED, replay={
        "answer": "缓存答案", "sources": [{"filename": "a.md"}], "model": "m",
    })
    res = _call()
    assert res.status_code == 200
    assert _data(res, "answer") == {
        "answer": "缓存答案", "sources": [{"filename": "a.md"}], "model": "m",
    }
    assert mode["calls"] == 0
    assert svc.completed == []


def test_replay_does_not_fake_stage_or_tool(wired):
    svc, _ = wired
    svc.result = ClaimResult(ClaimStatus.COMPLETED,
                             replay={"answer": "A", "sources": [], "model": ""})
    assert _frames(_call()) == ["answer", "done"]


@pytest.mark.parametrize("st", [
    ClaimStatus.PROCESSING, ClaimStatus.THREAD_BUSY, ClaimStatus.CONFLICT,
    ClaimStatus.FAILED, ClaimStatus.RECOVERY_REQUIRED,
    ClaimStatus.THREAD_RECOVERY_REQUIRED,
])
def test_non_claimable_status_maps_to_409(wired, st):
    svc, mode = wired
    svc.result = ClaimResult(st, detail="x")
    res = _call()
    assert res.status_code == 409, res.text
    assert mode["calls"] == 0
    assert svc.completed == []


def test_claim_rejection_is_json_not_sse(wired):
    svc, _ = wired
    svc.result = ClaimResult(ClaimStatus.THREAD_BUSY, detail="busy")
    res = _call()
    assert "application/json" in res.headers.get("content-type", "")
    assert "event:" not in res.text
    assert res.json()["detail"]


def test_graph_exception_calls_fail_and_emits_error(wired):
    svc, mode = wired
    mode["kind"] = "boom"
    res = _call()
    assert res.status_code == 200          # SSE 头已发，改不了状态码
    assert _frames(res) == ["stage", "error"]
    assert len(svc.failed) == 1
    assert svc.failed[0]["error"] == "RuntimeError"   # 只记类型
    assert svc.completed == []
    assert svc.recovery == []


def test_consumer_cancel_freezes_thread(wired):
    svc, mode = wired
    mode["kind"] = "sleep"
    claim = ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1)

    async def scenario():
        async def consume():
            async for _ in S._events("测试", 52, "u52:test", "r", svc=svc, claim=claim):
                pass
        t = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(scenario())
    assert len(svc.recovery) == 1
    assert svc.recovery[0]["reason"] == "client_cancelled"
    assert svc.failed == []
    assert svc.completed == []


def test_generator_exit_freezes_thread(wired):
    svc, mode = wired
    mode["kind"] = "sleep"
    claim = ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1)

    async def scenario():
        ag = S._events("测试", 52, "u52:test", "r", svc=svc, claim=claim)
        await anext(ag)
        await ag.aclose()

    asyncio.run(scenario())
    assert len(svc.recovery) == 1
    assert svc.recovery[0]["reason"] == "generator_closed"
    assert svc.failed == []


def test_foreign_thread_rejected_before_claim(wired):
    svc, mode = wired
    res = _call(body={"question": "测试", "thread_id": "u99:foreign"})
    assert res.status_code == 400
    assert svc.claims == []
    assert mode["calls"] == 0


def test_pure_generator_mode_does_not_touch_service(wired):
    svc, _ = wired

    async def collect():
        return [f async for f in S._events("测试", 52, "u52:test")]

    frames = asyncio.run(collect())
    names = [f.split(chr(10))[0].replace("event: ", "") for f in frames]
    assert names == ["stage", "stage", "answer", "done"]
    assert svc.completed == [] and svc.failed == [] and svc.recovery == []


def test_request_id_forwarded_to_initial_messages(wired, monkeypatch):
    seen = []
    orig = S.build_initial_messages

    def spy(question, request_id=None):
        seen.append(request_id)
        return orig(question, request_id)

    monkeypatch.setattr(S, "build_initial_messages", spy)
    upper = "A0B1C2D3-4E5F-4A7B-8C9D-0E1F2A3B4C5D"
    _call(headers={"Idempotency-Key": upper})
    assert seen == [upper.lower()]


def test_complete_false_still_emits_done(wired):
    svc, _ = wired

    async def noop_complete(**kw):
        svc.completed.append(kw)
        return False

    svc.complete = noop_complete
    assert _frames(_call())[-1] == "done"
