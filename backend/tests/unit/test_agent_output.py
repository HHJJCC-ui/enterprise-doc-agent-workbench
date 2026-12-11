"""输出提取：本轮边界、去重、答案、模型名（不连库不调 LLM）。"""
import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent import output as O


def _tool(name, preview):
    return ToolMessage(
        content=json.dumps({"ok": True, "count": 1, "results": [{
            "filename": name, "page": 1, "section": "切块",
            "preview": preview, "rerank_score": 0.9,
        }]}, ensure_ascii=False),
        tool_call_id="c1",
    )


def test_collect_sources_only_current_turn():
    msgs = [
        SystemMessage(content="sys", id="system"),
        HumanMessage(content="第一问", id="h1"),
        _tool("old.md", "旧内容"),
        AIMessage(content="第一轮答案"),
        HumanMessage(content="第二问", id="h2"),
        _tool("new.md", "新内容"),
        AIMessage(content="第二轮答案"),
    ]
    out = O.collect_sources(msgs)
    assert [x["filename"] for x in out] == ["new.md"]   # 不含 old.md


def test_dedupe_sources_same_file_twice():
    items = [
        {"filename": "rag.md", "page": 1, "section": "s", "preview": "p"},
        {"filename": "rag.md", "page": 1, "section": "s", "preview": "p"},
        {"filename": "rag.md", "page": 2, "section": "s", "preview": "p"},
    ]
    assert len(O.dedupe_sources(items)) == 2


def test_parse_bad_json_and_empty():
    assert O.parse_tool_payload("not json") == {"count": 0, "filenames": [], "sources": []}
    assert O.parse_tool_payload('{"count":0,"results":[]}')["sources"] == []


def test_extract_answer_skips_tool_call_message():
    msgs = [
        AIMessage(content="", tool_calls=[{"name": "search_documents", "args": {}, "id": "c1"}]),
        HumanMessage(content="q", id="h"),
        AIMessage(content="最终答案"),
    ]
    assert O.extract_answer(msgs) == "最终答案"
    assert O.extract_answer([]) == ""


def test_extract_model_from_response_metadata():
    m = AIMessage(content="ok")
    m.response_metadata = {"model_name": "deepseek-flash"}
    assert O.extract_model([AIMessage(content=""), m]) == "deepseek-flash"
    assert O.extract_model([]) == ""
