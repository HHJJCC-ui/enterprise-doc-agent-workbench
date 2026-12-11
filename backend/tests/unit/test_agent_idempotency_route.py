"""T5a：/chat/agent 接入幂等 Service 的真实路由测试。

不连库、不调 LLM：三个依赖全部 dependency_overrides，run_react_agent 换假实现。
🔴 全部用 ASGITransport 打真实路由 —— 纯函数单测拦不住状态码与响应模型校验。
"""
import asyncio
import uuid

import httpx
import pytest
from langchain_core.messages import AIMessage

from app.api.dependencies import (
    get_conversation_repository, get_current_user, get_idempotency_service,
)
from app.api.routes import agent as A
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
    # T6：路由会读 svc.coordinator 决定是否有限等待；替身必须与真实 Service 形状一致，
    # 否则 PROCESSING 用例会在 AttributeError 上变成 500（实测过）。
    coordinator = None

    def __init__(self):
        self.result = ClaimResult(
            ClaimStatus.CLAIMED, record_id=1, owner_id="owner-1", version=1,
        )
        self.claims = []
        self.completed = []
        self.failed = []
        self.recovery = []
        self.complete_ok = True

    async def claim(self, **kw):
        self.claims.append(kw)
        return self.result

    async def complete(self, **kw):
        self.completed.append(kw)
        return self.complete_ok

    async def fail(self, **kw):
        self.failed.append(kw)
        return True

    async def mark_recovery_required(self, **kw):
        self.recovery.append(kw)
        return True


@pytest.fixture
def wired(monkeypatch):
    svc = _FakeService()
    runs = []

    async def fake_run(question, user_id, thread_id, request_id=None, **kwargs):
        runs.append((question, user_id, thread_id, request_id))
        msg = AIMessage(content="固定答案")
        msg.response_metadata = {"model_name": "deepseek-flash"}
        return {"messages": [msg], "tool_rounds": 0}

    monkeypatch.setattr(A, "run_react_agent", fake_run)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: svc
    yield svc, runs
    app.dependency_overrides.clear()


def _call(headers=None, body=None):
    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(
                "/api/v1/chat/agent",
                json=body or {"question": "测试", "thread_id": "u52:test"},
                headers=headers or {},
            )
    return asyncio.run(scenario())


def test_missing_header_generates_uuid4_and_still_claims(wired):
    svc, runs = wired
    res = _call()
    assert res.status_code == 200, res.text
    rid = svc.claims[0]["request_id"]
    assert uuid.UUID(rid).version == 4
    assert runs[0][3] == rid
    assert len(svc.completed) == 1


def test_valid_header_normalized_to_lowercase(wired):
    svc, runs = wired
    upper = "A0B1C2D3-4E5F-4A7B-8C9D-0E1F2A3B4C5D"
    res = _call(headers={"Idempotency-Key": upper})
    assert res.status_code == 200, res.text
    assert svc.claims[0]["request_id"] == upper.lower()
    assert runs[0][3] == upper.lower()


def test_invalid_header_returns_422_without_claim(wired):
    svc, runs = wired
    res = _call(headers={"Idempotency-Key": "not-a-uuid"})
    assert res.status_code == 422, res.text
    assert svc.claims == []
    assert runs == []


def test_claim_receives_question_hash(wired):
    svc, _ = wired
    _call()
    assert svc.claims[0]["question_hash"] == compute_question_hash("测试")
    assert svc.claims[0]["user_id"] == 52
    assert svc.claims[0]["thread_id"] == "u52:test"


def test_completed_replays_without_running_agent(wired):
    svc, runs = wired
    svc.result = ClaimResult(ClaimStatus.COMPLETED, replay={
        "answer": "缓存答案", "sources": [{"filename": "a.md"}], "model": "deepseek-flash",
    })
    res = _call()
    assert res.status_code == 200, res.text
    assert res.json()["answer"] == "缓存答案"
    assert res.json()["sources"] == [{"filename": "a.md"}]
    assert isinstance(res.json()["elapsed_ms"], int)
    assert runs == []


@pytest.mark.parametrize("st", [
    ClaimStatus.PROCESSING, ClaimStatus.THREAD_BUSY, ClaimStatus.CONFLICT,
    ClaimStatus.FAILED, ClaimStatus.RECOVERY_REQUIRED,
    ClaimStatus.THREAD_RECOVERY_REQUIRED,
])
def test_non_claimable_status_maps_to_409(wired, st):
    svc, runs = wired
    svc.result = ClaimResult(st, detail="x")
    res = _call()
    assert res.status_code == 409, res.text
    assert runs == []
    assert svc.completed == []


def test_success_calls_complete_with_result(wired):
    svc, _ = wired
    res = _call()
    assert res.status_code == 200, res.text
    kw = svc.completed[0]
    assert kw["answer"] == "固定答案"
    assert kw["model"] == "deepseek-flash"
    assert kw["sources"] == []
    assert kw["request_id"] == svc.claims[0]["request_id"]


def test_agent_exception_calls_fail_and_reraises(wired, monkeypatch):
    svc, _ = wired

    async def boom(question, user_id, thread_id, request_id=None, **kwargs):
        raise RuntimeError("上游敏感信息")

    monkeypatch.setattr(A, "run_react_agent", boom)
    res = _call()
    assert res.status_code == 500, res.text
    assert len(svc.failed) == 1
    assert svc.failed[0]["error"] == "RuntimeError"   # 只记类型，不记 message
    assert svc.completed == []
    assert svc.recovery == []


def test_client_cancel_freezes_thread(wired, monkeypatch):
    svc, _ = wired

    async def cancelled(question, user_id, thread_id, request_id=None, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(A, "run_react_agent", cancelled)

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            with pytest.raises(asyncio.CancelledError):
                await c.post(
                    "/api/v1/chat/agent",
                    json={"question": "测试", "thread_id": "u52:test"},
                )

    asyncio.run(scenario())
    assert len(svc.recovery) == 1
    assert svc.recovery[0]["reason"] == "client_cancelled"
    assert svc.failed == []          # 冻结，绝不释放 thread
    assert svc.completed == []


def test_foreign_thread_rejected_before_claim(wired):
    svc, runs = wired
    res = _call(body={"question": "测试", "thread_id": "u99:foreign"})
    assert res.status_code == 400, res.text
    assert svc.claims == []
    assert runs == []


def test_complete_false_still_returns_answer(wired):
    svc, _ = wired
    svc.complete_ok = False
    res = _call()
    assert res.status_code == 200, res.text
    assert res.json()["answer"] == "固定答案"
