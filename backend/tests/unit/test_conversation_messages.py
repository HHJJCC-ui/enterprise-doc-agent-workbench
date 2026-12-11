"""历史消息过滤与契约（不连库、不调 LLM）。"""
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.api.routes.conversations import _filter_messages  # 若把过滤抽成函数


def test_filters_system_tool_and_decision_messages():
    msgs = [
        SystemMessage(content="sys", id="system"),
        HumanMessage(content="问题", id="h1"),
        AIMessage(content="", tool_calls=[{"name": "search_documents", "args": {}, "id": "c1"}]),
        ToolMessage(content='{"count":0}', tool_call_id="c1"),
        AIMessage(content="答案", id="a1"),
    ]
    out = _filter_messages(msgs)
    assert [(m.role, m.content) for m in out] == [("user", "问题"), ("assistant", "答案")]


def test_empty_state_returns_empty():
    assert _filter_messages([]) == []


def test_limit_takes_tail():
    msgs = [HumanMessage(content=f"q{i}", id=f"h{i}") for i in range(6)]
    out = _filter_messages(msgs)[-2:]
    assert [m.content for m in out] == ["q4", "q5"]
