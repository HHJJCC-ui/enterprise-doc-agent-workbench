"""路由契约：/chat/agent 的响应字段类型（Task 20b-2 遗留 1）。

不连库、不调 LLM：用 dependency_overrides 换掉认证与仓储，
monkeypatch 掉 run_react_agent 返回固定 state。

为什么需要这条：Task 20b-2 曾出现「5 项新单测全绿，但真实请求 500」——
elapsed_ms 传了浮点，Pydantic 在函数返回后才拒绝，此时 ReAct 已经跑完并烧了额度。
纯函数单测拦不住响应模型校验，必须真的打一次路由。
"""
import asyncio

import httpx
from langchain_core.messages import AIMessage

from app.api.dependencies import (
    get_conversation_repository, get_current_user, get_idempotency_service,
)
from app.services.idempotency_service import ClaimResult, ClaimStatus

from app.api.routes import agent as A
from app.main import app


class _FakeUser:
    id = 52


class _FakeRepo:
    async def get_by_thread(self, user_id, thread_id):
        return object()  # 会话存在

    async def touch(self, conv, title=None):
        return conv

    async def commit(self):
        return None

class _FakeIdempotencyService:
    """T5a 之后路由多了这个依赖；不 override 就会真连 MySQL。"""

    async def claim(self, **kw):
        return ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1)

    async def complete(self, **kw):
        return True

    async def fail(self, **kw):
        return True

    async def mark_recovery_required(self, **kw):
        return True

def test_agent_route_returns_int_elapsed_ms(monkeypatch):
    msg = AIMessage(content="固定答案")
    msg.response_metadata = {"model_name": "deepseek-flash"}

    async def fake_run(question, user_id, thread_id, request_id=None, **kwargs):
        return {"messages": [msg], "tool_rounds": 0}

    monkeypatch.setattr(A, "run_react_agent", fake_run)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: _FakeIdempotencyService()

    async def scenario():
        # ASGITransport 不触发 lifespan，正好验证不依赖 checkpointer 池也能工作
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(
                "/api/v1/chat/agent",
                json={"question": "测试", "thread_id": "u52:test"},
            )

    try:
        res = asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "固定答案"
    assert data["model"] == "deepseek-flash"
    assert data["thread_id"] == "u52:test"
    assert data["sources"] == []
    assert isinstance(data["elapsed_ms"], int)   # 浮点会在这里被拦下


def test_agent_route_rejects_foreign_thread(monkeypatch):
    """前缀不符应在响应头发出前返回 400，且不调用 run_react_agent。"""
    called = []

    async def fake_run(question, user_id, thread_id, request_id=None, **kwargs):
        called.append(True)
        return {"messages": [], "tool_rounds": 0}

    monkeypatch.setattr(A, "run_react_agent", fake_run)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    app.dependency_overrides[get_idempotency_service] = lambda: _FakeIdempotencyService()

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(
                "/api/v1/chat/agent",
                json={"question": "测试", "thread_id": "u99:foreign"},
            )

    try:
        res = asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 400
    assert called == []
