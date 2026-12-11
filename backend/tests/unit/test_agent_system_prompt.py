"""P0-02 回归测试：System Prompt 在多轮对话中必须始终保留。

覆盖：
    1~5 轮、6 轮、7 轮、10 轮；
    超出 MAX_HISTORY_TURNS 后只裁剪历史对话，不裁剪 System；
    Prompt 中恰好一条 SystemMessage，且永远在第一位；
    用户历史消息顺序正确；
    工具调用轮次中 System 仍然存在；
    旧 checkpoint 缺 System / 有多条 System / System 在中间时能恢复。

不连 MySQL / Milvus：checkpointer 用 MemorySaver，LLM 用 FakeLLM。
"""
import asyncio
from contextlib import asynccontextmanager

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver

from app.agent import graph as G
from app.agent import nodes as N
from app.agent import tools as T


def _run(coro):
    return asyncio.run(coro)


class FakeLLM:
    """记录每次 LLM 调用收到的完整消息列表，按预设返回。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        return self._replies.pop(0)


def _install(monkeypatch, replies):
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    fake = FakeLLM(replies)
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    return fake


def _run_turns(monkeypatch, turns: int, thread: str):
    fake = _install(
        monkeypatch,
        [AIMessage(content=f"答{i}") for i in range(1, turns + 1)],
    )
    states = []
    for i in range(1, turns + 1):
        states.append(_run(G.run_react_agent(f"问题{i}", 52, thread)))
    return fake, states


def _assert_single_system_first(call: list):
    assert isinstance(call[0], SystemMessage), [type(m).__name__ for m in call]
    assert call[0].content == N.SYSTEM_PROMPT
    assert sum(1 for m in call if isinstance(m, SystemMessage)) == 1


# ---------- 1~5 轮 / 6 轮 / 7 轮 / 10 轮 ----------

@pytest.mark.parametrize("turns", [1, 5, 6, 7, 10])
def test_system_prompt_survives_each_turn(monkeypatch, turns):
    fake, states = _run_turns(monkeypatch, turns, f"u52:p0-{turns}")

    # 每一次 LLM 调用（含同一轮的多次工具循环）都必须有且只有一条 System，且在首位
    for call in fake.calls:
        _assert_single_system_first(call)

    # checkpoint 里也只有一条 System，且位于首位（全新会话）
    for state in states:
        assert isinstance(state["messages"][0], SystemMessage)
        assert sum(
            1 for m in state["messages"] if isinstance(m, SystemMessage)
        ) == 1


def test_turn_6_keeps_system_when_history_is_trimmed(monkeypatch):
    fake, states = _run_turns(monkeypatch, 6, "u52:p0-trim6")

    call = fake.calls[-1]
    _assert_single_system_first(call)
    humans = [m.content for m in call if isinstance(m, HumanMessage)]
    assert humans == ["问题2", "问题3", "问题4", "问题5", "问题6"]
    assert "问题1" not in humans
    assert isinstance(states[-1]["messages"][0], SystemMessage)


def test_turn_10_keeps_system_and_window(monkeypatch):
    fake, _ = _run_turns(monkeypatch, 10, "u52:p0-trim10")

    call = fake.calls[-1]
    _assert_single_system_first(call)
    humans = [m.content for m in call if isinstance(m, HumanMessage)]
    assert humans == ["问题6", "问题7", "问题8", "问题9", "问题10"]
    assert len(humans) == N.MAX_HISTORY_TURNS


# ---------- 历史顺序 / 无重复 ----------

@pytest.mark.parametrize("turns", [1, 5, 6, 7, 10])
def test_user_history_order_is_preserved(monkeypatch, turns):
    fake, _ = _run_turns(monkeypatch, turns, f"u52:p0-order-{turns}")

    for turn, call in enumerate(fake.calls, start=1):
        humans = [m.content for m in call if isinstance(m, HumanMessage)]
        start = max(1, turn - N.MAX_HISTORY_TURNS + 1)
        assert humans == [f"问题{i}" for i in range(start, turn + 1)]


def test_no_duplicate_system_message(monkeypatch):
    fake, states = _run_turns(monkeypatch, 10, "u52:p0-dup")

    for call in fake.calls:
        assert sum(1 for m in call if isinstance(m, SystemMessage)) == 1
    assert sum(
        1 for m in states[-1]["messages"] if isinstance(m, SystemMessage)
    ) == 1


# ---------- 原有功能不被破坏 ----------

def test_multi_turn_memory_still_works(monkeypatch):
    fake, states = _run_turns(monkeypatch, 3, "u52:p0-memory")

    assert [s["messages"][-1].content for s in states] == ["答1", "答2", "答3"]
    assert "问题1" in [m.content for m in fake.calls[1]]
    assert "答1" in [m.content for m in fake.calls[1]]
    assert "答2" in [m.content for m in fake.calls[2]]


def test_tool_round_keeps_single_system(monkeypatch):
    """同一轮里 tools → agent 的第二次 LLM 调用也必须带 System。"""
    fake = _install(
        monkeypatch,
        [
            AIMessage(
                content="",
                tool_calls=[{
                    "name": "search_documents",
                    "args": {"query": "块大小", "k": 2},
                    "id": "call_1",
                }],
            ),
            AIMessage(content="块大小 500"),
        ],
    )
    monkeypatch.setattr(
        T.rs,
        "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: (
            [Document(
                page_content="块大小 500，重叠 150",
                metadata={
                    "filename": "rag.md", "page": -1, "h1": "切块",
                    "h2": "", "h3": "", "rerank_score": 0.9,
                },
            )],
            [],
        ),
    )

    out = _run(G.run_react_agent("块大小", 52, "u52:p0-tool"))

    assert len(fake.calls) == 2
    for call in fake.calls:
        _assert_single_system_first(call)
    assert out["messages"][-1].content == "块大小 500"
    assert sum(
        1 for m in out["messages"] if isinstance(m, SystemMessage)
    ) == 1


def test_tool_round_at_turn_6_keeps_system_and_window(monkeypatch):
    """第 6 轮触发裁剪后再走 tools → agent，System 仍然只能有一条且在首位。"""
    replies = [AIMessage(content=f"答{i}") for i in range(1, 6)]
    replies += [
        AIMessage(
            content="",
            tool_calls=[{
                "name": "search_documents",
                "args": {"query": "块大小", "k": 2},
                "id": "call_6",
            }],
        ),
        AIMessage(content="第 6 轮答案"),
    ]
    fake = _install(monkeypatch, replies)
    monkeypatch.setattr(
        T.rs,
        "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: (
            [Document(
                page_content="块大小 500，重叠 150",
                metadata={
                    "filename": "rag.md", "page": -1, "h1": "切块",
                    "h2": "", "h3": "", "rerank_score": 0.9,
                },
            )],
            [],
        ),
    )

    states = []
    for i in range(1, 7):
        states.append(_run(G.run_react_agent(f"问题{i}", 52, "u52:p0-tool6")))

    # 第 6 轮有两次 LLM 调用（tool 前 / tool 后），两次都必须满足约束
    assert len(fake.calls) == 7
    for call in fake.calls[5:7]:
        _assert_single_system_first(call)

    second = fake.calls[6]
    humans = [m.content for m in second if isinstance(m, HumanMessage)]
    assert humans == ["问题2", "问题3", "问题4", "问题5", "问题6"]
    assert any(m.type == "tool" for m in second)
    assert states[-1]["messages"][-1].content == "第 6 轮答案"


# ---------- 旧 checkpoint 的三种坏形态 ----------

def test_split_history_recovers_when_system_missing():
    msgs = [
        HumanMessage(content="h1", id="h1"),
        AIMessage(content="a1", id="a1"),
        HumanMessage(content="h2", id="h2"),
    ]
    history, remove = N._split_history(msgs)

    assert isinstance(history[0], SystemMessage)
    assert history[0].content == N.SYSTEM_PROMPT
    assert [m.content for m in history[1:]] == ["h1", "a1", "h2"]
    assert remove == []


def test_split_history_dedupes_multiple_system_messages():
    msgs = [
        SystemMessage(content="旧提示 A", id="s1"),
        HumanMessage(content="h1", id="h1"),
        SystemMessage(content="旧提示 B", id="s2"),
        HumanMessage(content="h2", id="h2"),
    ]
    history, _ = N._split_history(msgs)

    assert sum(1 for m in history if isinstance(m, SystemMessage)) == 1
    assert history[0].content == N.SYSTEM_PROMPT
    assert [m.content for m in history[1:]] == ["h1", "h2"]


def test_split_history_never_removes_system_when_over_window():
    msgs = [SystemMessage(content="旧提示", id="system")]
    for i in range(1, 7):
        msgs.append(HumanMessage(content=f"h{i}", id=f"h{i}"))
        msgs.append(AIMessage(content=f"a{i}", id=f"a{i}"))

    history, remove = N._split_history(msgs)

    assert history[0].content == N.SYSTEM_PROMPT
    assert [m.content for m in history if isinstance(m, HumanMessage)] == [
        "h2", "h3", "h4", "h5", "h6",
    ]
    removed_ids = [r.id for r in remove]
    assert "system" not in removed_ids
    assert "h1" in removed_ids


def test_graph_recovers_when_legacy_checkpoint_has_no_system(monkeypatch):
    """升级前已经丢掉 System 的会话，下一次提问也必须重新带上 System。"""
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    fake = FakeLLM([AIMessage(content="新答案")])
    monkeypatch.setattr(N, "get_llm", lambda: fake)

    cfg = {"configurable": {"thread_id": "u52:p0-legacy"}}
    seed_graph = G.build_react_graph(52, checkpointer=saver)
    _run(seed_graph.aupdate_state(cfg, {
        "messages": [
            HumanMessage(content="旧问题", id="old-h"),
            AIMessage(content="旧答案", id="old-a"),
        ]
    }))

    out = _run(G.run_react_agent("新问题", 52, "u52:p0-legacy"))

    call = fake.calls[0]
    _assert_single_system_first(call)
    assert [m.content for m in call if isinstance(m, HumanMessage)] == [
        "旧问题", "新问题",
    ]
    # 历史里没有 System 的旧会话，本轮结束后 state 里会补回一条，且只有一条
    assert sum(
        1 for m in out["messages"] if isinstance(m, SystemMessage)
    ) == 1
