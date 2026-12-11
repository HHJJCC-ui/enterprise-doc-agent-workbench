"""历史消息路由契约（不连库、不调 LLM）。

补上 Task 20c 的盲区：3 项纯函数单测拦不住「config key 写错」——
`aget_state({"configuration": ...})` 会让每个真实请求 500，而纯函数全绿。
这里真的打一次路由，并用断言锁住 config 必须是 `configurable`。
"""
import asyncio
import types
from contextlib import asynccontextmanager

import httpx
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.api.dependencies import get_conversation_repository, get_current_user
from app.api.routes import conversations as C
from app.main import app

THREAD_ID = "u52:history"


class _FakeUser:
    id = 52


class _FakeConv:
    id = 1
    thread_id = THREAD_ID


class _FakeRepo:
    def __init__(self, owned=True):
        self.owned = owned

    async def get_owned(self, user_id, conversation_id):
        return _FakeConv() if self.owned else None


class _FakeGraph:
    def __init__(self, messages):
        self.messages = messages

    async def aget_state(self, config):
        # 🔴 这一行就是防「configuration / configurable」写错的断言
        assert config == {"configurable": {"thread_id": THREAD_ID}}, config
        return types.SimpleNamespace(values={"messages": self.messages})


def _install(monkeypatch, messages, owned=True):
    @asynccontextmanager
    async def fake_ctx():
        yield object()

    monkeypatch.setattr(C, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(
        C, "build_react_graph", lambda uid, checkpointer=None, **kwargs: _FakeGraph(messages)
    )
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo(owned)


def _call(query=""):
    async def scenario():
        # ASGITransport 不触发 lifespan，正好验证不依赖 checkpointer 池
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.get(f"/api/v1/conversations/1/messages{query}")

    try:
        return asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()


def test_route_returns_only_displayable_messages(monkeypatch):
    msgs = [
        SystemMessage(content="sys", id="system"),
        HumanMessage(content="问题", id="h1"),
        AIMessage(content="", tool_calls=[{"name": "search_documents", "args": {}, "id": "c1"}]),
        ToolMessage(content='{"count":0}', tool_call_id="c1"),
        AIMessage(content="答案", id="a1"),
    ]
    _install(monkeypatch, msgs)
    res = _call()

    assert res.status_code == 200, res.text
    body = res.json()
    assert [(m["role"], m["content"]) for m in body] == [
        ("user", "问题"), ("assistant", "答案")
    ]
    # 契约只有三个字段：不返回 sources / time / model，前端不得伪造
    assert sorted(body[0].keys()) == ["content", "id", "role"]


def test_route_limit_takes_tail(monkeypatch):
    msgs = [HumanMessage(content=f"q{i}", id=f"h{i}") for i in range(6)]
    _install(monkeypatch, msgs)
    res = _call("?limit=2")

    assert res.status_code == 200
    assert [m["content"] for m in res.json()] == ["q4", "q5"]


def test_route_foreign_conversation_404(monkeypatch):
    _install(monkeypatch, [], owned=False)
    res = _call()

    assert res.status_code == 404
    assert res.json()["detail"] == "会话不存在"
