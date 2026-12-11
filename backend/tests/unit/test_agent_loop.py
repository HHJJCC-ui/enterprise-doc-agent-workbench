"""Agent Loop（ReAct）单元测试（Task 17）。

不依赖 LLM / Milvus / MySQL：
    get_llm 用 FakeLLM 替换（monkeypatch nodes.get_llm）
    _retrieve 用假数据替换
异步用 asyncio.run（未装 pytest-asyncio，不新增依赖）。
"""
import asyncio

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage

from app.agent import graph as G
from app.agent import nodes as N
from app.agent import tools as T


def _run(coro):
    return asyncio.run(coro)


class FakeLLM:
    """按预设序列返回 AIMessage，并记录每次调用是否绑了工具。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = []          # [(是否绑工具, messages), ...]
        self._pending = False

    def bind_tools(self, tools):
        self._pending = True
        return self

    async def ainvoke(self, messages):
        self.calls.append((self._pending, list(messages)))
        self._pending = False
        return self._replies.pop(0)


def _tool_call(i=0, query="块大小", k=2):
    return AIMessage(
        content="",
        tool_calls=[{"name": "search_documents", "args": {"query": query, "k": k}, "id": f"call_{i}"}],
    )


@pytest.fixture
def fake_retrieve(monkeypatch):
    def fake(q, k, *, user_id, use_rewrite=False):
        return [Document(
            page_content="块大小 500，重叠 150",
            metadata={"filename": "rag.md", "page": -1, "h1": "切块", "h2": "", "h3": "", "rerank_score": 0.9},
        )], []

    monkeypatch.setattr(T.rs, "_retrieve", fake)
    return fake


def _use_llm(monkeypatch, fake):
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    return fake


def test_plain_answer_no_tool(monkeypatch):
    """闲聊：工具已绑定，但模型选择不用。"""
    fake = _use_llm(monkeypatch, FakeLLM([AIMessage(content="你好")]))
    out = _run(G.build_react_graph(52).ainvoke({"messages": [HumanMessage(content="你好")]}))
    assert len(out["messages"]) == 2
    assert out["messages"][-1].content == "你好"
    assert fake.calls[0][0] is True


def test_one_tool_round(monkeypatch, fake_retrieve):
    _use_llm(monkeypatch, FakeLLM([_tool_call(), AIMessage(content="块大小 500")]))
    out = _run(G.build_react_graph(52).ainvoke({"messages": [HumanMessage(content="块大小")]}))
    assert [type(m).__name__ for m in out["messages"]] == [
        "HumanMessage", "AIMessage", "ToolMessage", "AIMessage",
    ]
    assert out["messages"][-1].content == "块大小 500"
    assert out["tool_rounds"] == 1


def test_two_rounds_accumulate(monkeypatch, fake_retrieve):
    _use_llm(monkeypatch, FakeLLM([_tool_call(0), _tool_call(1), AIMessage(content="ok")]))
    out = _run(G.build_react_graph(52).ainvoke({"messages": [HumanMessage(content="q")]}))
    assert out["tool_rounds"] == 2
    assert len([m for m in out["messages"] if type(m).__name__ == "ToolMessage"]) == 2


def test_soft_limit_stops_binding(monkeypatch, fake_retrieve):
    """达上限后最后一次调用不绑工具 —— 这是优雅降级的关键证据。"""
    replies = [_tool_call(i) for i in range(N.MAX_TOOL_ROUNDS)]
    replies.append(AIMessage(content="只能答到这里。"))
    fake = _use_llm(monkeypatch, FakeLLM(replies))

    out = _run(G.build_react_graph(52).ainvoke({"messages": [HumanMessage(content="q")]}))

    assert len(fake.calls) == N.MAX_TOOL_ROUNDS + 1
    assert fake.calls[-1][0] is False
    assert out["messages"][-1].content == "只能答到这里。"
    assert out["tool_rounds"] == N.MAX_TOOL_ROUNDS


def test_should_continue_reads_last_message():
    assert N.should_continue({"messages": [AIMessage(content="x")]}) == "__end__"
    assert N.should_continue({"messages": [_tool_call()]}) == "tools"


def test_tools_bound_to_given_user(monkeypatch):
    """state 里的 user_id 无效：工具只用 build_react_graph 传入的那个。"""
    seen = {}

    def fake(q, k, *, user_id, use_rewrite=False):
        seen["user_id"] = user_id
        return [], []

    monkeypatch.setattr(T.rs, "_retrieve", fake)
    _use_llm(monkeypatch, FakeLLM([_tool_call(), AIMessage(content="ok")]))

    _run(G.build_react_graph(52).ainvoke({
        "messages": [HumanMessage(content="q")],
        "user_id": 9999,
    }))
    assert seen["user_id"] == 52


def test_recursion_limit_covers_soft_limit():
    assert G.RECURSION_LIMIT >= 1 + 2 * N.MAX_TOOL_ROUNDS + 1


def test_old_graph_still_builds():
    """Task 13 的图不能被这次改动破坏。"""
    assert G.build_graph() is not None
