"""SSE 帧格式与工具结果解析（不连库、不调 LLM）。"""
import asyncio
import json

from app.api.routes import stream as S
import asyncio
from contextlib import asynccontextmanager
from langchain_core.documents import Document
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver

from app.agent import nodes as N
from app.agent import tools as T
from app.api.routes import stream as S


def test_sse_frame_shape():
    frame = S.sse("stage", {"name": "检索中", "n": 1})
    assert frame.startswith("event: stage\ndata: ")
    assert frame.endswith("\n\n")
    data = json.loads(frame.split("data: ", 1)[1].strip())
    assert data == {"name": "检索中", "n": 1}
    assert "\n" not in frame.split("data: ", 1)[1].strip()


def test_parse_tool_payload_ok():
    raw = json.dumps({"ok": True, "count": 2, "results": [
        {"filename": "a.md", "preview": "x"},
        {"filename": "b.pdf", "preview": "y"},
    ]}, ensure_ascii=False)
    out = S._parse_tool_payload(raw)
    assert out["count"] == 2
    assert out["filenames"] == ["a.md", "b.pdf"]
    assert len(out["sources"]) == 2


def test_parse_tool_payload_bad_json():
    assert S._parse_tool_payload("not json") == {
        "count": 0, "filenames": [], "sources": []
    }


def test_parse_tool_payload_empty_result():
    out = S._parse_tool_payload('{"ok": true, "count": 0, "results": [], "note": "无结果"}')
    assert out["count"] == 0
    assert out["sources"] == []


def test_events_frame_sequence(monkeypatch):
    """不连库、不调 LLM，只验帧名与顺序 —— 单测必须真的调用 _events。"""

    class FakeLLM:
        def __init__(self):
            self._r = [
                AIMessage(content="", tool_calls=[
                    {"name": "search_documents", "args": {"query": "q", "k": 2}, "id": "c1"}
                ]),
                AIMessage(content="答案"),
            ]

        def bind_tools(self, tools): return self

        async def ainvoke(self, messages): return self._r.pop(0)

    fake = FakeLLM()
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    monkeypatch.setattr(T.rs, "_retrieve", lambda q, k, *, user_id, use_rewrite=False: (
        [Document(page_content="x", metadata={
            "filename": "a.md", "page": -1, "h1": "h", "rerank_score": 0.9,
        })], []
    ))

    @asynccontextmanager
    async def fake_ctx():
        yield MemorySaver()

    monkeypatch.setattr(S, "_checkpointer_ctx", fake_ctx)

    async def collect():
        out = []
        async for frame in S._events("问题", 52, "u52:test"):
            out.append(frame.split("\n")[0].replace("event: ", ""))
        return out

    assert asyncio.run(collect()) == [
        "stage", "stage", "tool", "stage", "answer", "done"
    ]
