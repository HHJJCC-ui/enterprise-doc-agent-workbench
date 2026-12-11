"""T4：本轮用户消息身份固定 + add_messages 能力边界。

不连库、不调真实 LLM：get_llm 换 FakeLLM，_checkpointer_ctx 换 MemorySaver。
🔴 本文件最重要的一条是最后那个测试：同 id 能去重消息，但挡不住图重复执行。
"""
import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, TypedDict

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph
from langgraph.graph.message import add_messages

from app.agent import graph as G
from app.agent import nodes as N
from app.agent.messages import build_initial_messages
from app.api.routes import stream as S


def _run(coro):
    return asyncio.run(coro)


class FakeLLM:
    """只提供一个不带 tool_calls 的回答，让图直接走到 END。"""

    def __init__(self, replies):
        self._replies = list(replies)

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return self._replies.pop(0)


class _BoundaryState(TypedDict):
    messages: Annotated[list, add_messages]


def test_same_request_id_gives_same_message_id():
    a = build_initial_messages("问题", "req-1")
    b = build_initial_messages("问题", "req-1")
    assert a[1].id == b[1].id == "req-1"


def test_different_request_id_gives_different_message_id():
    a = build_initial_messages("问题", "req-1")
    b = build_initial_messages("问题", "req-2")
    assert a[1].id != b[1].id


def test_none_request_id_is_random_uuid4():
    a = build_initial_messages("问题")
    b = build_initial_messages("问题")
    assert a[1].id != b[1].id
    assert uuid.UUID(a[1].id).version == 4
    assert uuid.UUID(b[1].id).version == 4


@pytest.mark.parametrize("bad", ["", "   ", 123, object()])
def test_invalid_request_id_rejected(bad):
    with pytest.raises(ValueError, match="request_id"):
        build_initial_messages("问题", bad)


def test_system_message_identity_unchanged():
    msgs = build_initial_messages("问题", "req-1")
    assert len(msgs) == 2
    assert isinstance(msgs[0], SystemMessage)
    assert msgs[0].id == "system"
    assert msgs[0].content == N.SYSTEM_PROMPT
    assert isinstance(msgs[1], HumanMessage)
    assert msgs[1].content == "问题"


def test_run_react_agent_uses_request_id(monkeypatch):
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(N, "get_llm", lambda: FakeLLM([AIMessage(content="答")]))

    state = _run(G.run_react_agent("问题", 52, "u52:t4a", request_id="req-rest"))
    humans = [m for m in state["messages"] if isinstance(m, HumanMessage)]
    assert [m.id for m in humans] == ["req-rest"]


def test_stream_events_uses_request_id(monkeypatch):
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(S, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(N, "get_llm", lambda: FakeLLM([AIMessage(content="答")]))

    async def collect():
        return [f async for f in S._events("问题", 52, "u52:t4b", request_id="req-sse")]

    frames = _run(collect())
    names = [f.split(chr(10))[0].replace("event: ", "") for f in frames]
    # _events 会吞异常；不先断言这一句，后面的失败可能只是"生成失败"的假象
    assert "error" not in names, names
    assert "done" in names, names

    cfg = {"configurable": {"thread_id": "u52:t4b"}}
    cp = saver.get(cfg)
    assert cp is not None
    humans = [m for m in cp["channel_values"]["messages"] if isinstance(m, HumanMessage)]
    assert [m.id for m in humans] == ["req-sse"]


def test_same_id_deduplicates_but_does_not_skip_execution():
    """🔴 架构裁决：add_messages 只合并消息，不阻止图被再次执行。"""
    calls = []

    async def node(state: _BoundaryState):
        calls.append(1)
        return {"messages": [AIMessage(content="ok", id="ai-fixed")]}

    g = StateGraph(_BoundaryState)
    g.add_node("n", node)
    g.add_edge(START, "n")
    app = g.compile(checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": "boundary"}}

    for _ in range(2):
        out = _run(app.ainvoke(
            {"messages": build_initial_messages("问题", "req-1")}, cfg,
        ))
    humans = [m for m in out["messages"] if isinstance(m, HumanMessage)]
    assert [m.id for m in humans] == ["req-1"]  # 覆盖生效，只有一条
    assert len(calls) == 2                      # 但图跑了两遍 → 幂等层仍必需

    out2 = _run(app.ainvoke(
        {"messages": build_initial_messages("问题", "req-2")}, cfg,
    ))
    humans2 = [m for m in out2["messages"] if isinstance(m, HumanMessage)]
    assert [m.id for m in humans2] == ["req-1", "req-2"]
def test_stream_events_rejects_invalid_request_id(monkeypatch):
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(S, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(N, "get_llm", lambda: FakeLLM([AIMessage(content="答")]))

    async def collect():
        return [f async for f in S._events("问题", 52, "u52:t4bad", request_id="")]

    with pytest.raises(ValueError, match="request_id"):
        _run(collect())
