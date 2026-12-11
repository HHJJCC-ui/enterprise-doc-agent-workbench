"""多轮记忆（Task 18）。

单测不连 MySQL：把 _checkpointer_ctx 换成进程内 MemorySaver。
真实持久化由 integration 测试覆盖。
"""
import asyncio
from contextlib import asynccontextmanager

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from app.agent import graph as G
from app.agent import nodes as N
from app.agent import tools as T


def _run(coro):
    return asyncio.run(coro)


class FakeLLM:
    """记录每次调用收到的消息与是否绑了工具。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.seen = []
        self.bound = []
        self._next_bound = False

    def bind_tools(self, tools):
        self._next_bound = True
        return self

    async def ainvoke(self, messages):
        self.seen.append([m.content for m in messages])
        self.bound.append(self._next_bound)
        self._next_bound = False
        return self._replies.pop(0)


def _use_llm(monkeypatch, fake):
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    return fake


@pytest.fixture
def memory_cp(monkeypatch):
    saver = MemorySaver()            # 只创建一次

    @asynccontextmanager
    async def fake_ctx():
        yield saver                  # 每次返回同一个

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    return fake_ctx



def test_same_thread_remembers_history(monkeypatch, memory_cp):
    fake = _use_llm(monkeypatch, FakeLLM([AIMessage(content="第一答"), AIMessage(content="第二答")]))

    _run(G.run_react_agent("第一问", 52, "u52:c1"))
    _run(G.run_react_agent("第二问", 52, "u52:c1"))

    assert "第一问" in fake.seen[1]
    assert "第一答" in fake.seen[1]
    assert "第二问" in fake.seen[1]
    # SystemMessage 不会重复
    assert sum(1 for c in fake.seen[1] if c.startswith("你是企业知识库助手")) == 1


def test_different_threads_isolated(monkeypatch, memory_cp):
    fake = _use_llm(monkeypatch, FakeLLM([AIMessage(content="答A"), AIMessage(content="答B")]))

    _run(G.run_react_agent("A 的问题", 52, "u52:a"))
    _run(G.run_react_agent("B 的问题", 52, "u52:b"))

    assert "A 的问题" in fake.seen[0]
    assert "A 的问题" not in fake.seen[1]


def test_tool_rounds_reset_each_turn(monkeypatch, memory_cp):
    """不重置的话第 5 轮起不再绑工具 —— 接 checkpointer 后最危险的退化。"""
    replies = []
    for _ in range(6):
        replies.append(AIMessage(content="", tool_calls=[
            {"name": "search_documents", "args": {"query": "q", "k": 1}, "id": "c"}
        ]))
        replies.append(AIMessage(content="答"))
    fake = _use_llm(monkeypatch, FakeLLM(replies))

    monkeypatch.setattr(T.rs, "_retrieve", lambda q, k, *, user_id, use_rewrite=False: (
        [Document(page_content="x", metadata={"filename": "a.md", "page": -1, "h1": "h", "rerank_score": 0.9})], []
    ))

    for i in range(6):
        _run(G.run_react_agent("问题" + str(i), 52, "u52:rounds"))

    # 每轮第一次调用都应绑工具
    assert fake.bound[0::2] == [True] * 6


def test_history_is_trimmed(monkeypatch, memory_cp):
    fake = _use_llm(monkeypatch, FakeLLM([AIMessage(content="答" + str(i)) for i in range(10)]))

    counts = []
    for i in range(10):
        out = _run(G.run_react_agent("问题" + str(i), 52, "u52:trim"))
        counts.append(len(out["messages"]))

    assert counts[-1] == counts[-2] == counts[-3], counts
    assert counts[-1] <= 4 * N.MAX_HISTORY_TURNS + 2, counts


def test_thread_id_must_belong_to_user():
    with pytest.raises(ValueError, match="thread_id"):
        _run(G.run_react_agent("问题", 52, "u77:c1"))


def test_without_checkpointer_behaves_like_before():
    """Task 17 的 8 项测试依赖 checkpointer=None 的默认行为。"""
    assert G.build_react_graph(52) is not None
