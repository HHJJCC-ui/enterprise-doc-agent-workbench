"""P0-03 回归测试：系统异常与正常空结果必须分开。

覆盖：
    服务层：空结果 -> no_docs；Milvus / Embedding / Reranker / 未知异常 -> error
    工具层：search_documents / get_document 的状态载荷
    输出层：parse_tool_status 不再把坏数据归一成 count=0
    图：系统异常短路，不调第二次 LLM；no_docs 仍交给模型
    SSE：tool / answer 帧携带 status=error
    路由：RAG 503 + 安全文案；Agent 响应 status=error

不连 MySQL / Milvus / 真实 LLM。
"""
import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import openai
import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from app.agent import graph as G
from app.agent import nodes as N
from app.agent import output as O
from app.agent import tools as T
from app.api.dependencies import (
    get_conversation_repository,
    get_current_user,
    get_idempotency_service,
    get_rag_service,
)
from app.api.routes import stream as S
from app.core.rerank import RerankError
from app.main import app as fastapi_app
from app.rag.retrieval_status import (
    RetrievalError,
    RetrievalStatus,
    classify_exception,
)
from app.rag.vectorstore import VectorStoreNotReady
from app.schemas.rag import SearchRequest
from app.services import rag_service as RS
from app.services.idempotency_service import ClaimResult, ClaimStatus


def _run(coro):
    return asyncio.run(coro)


def _doc(text: str = "块大小 500") -> Document:
    return Document(
        page_content=text,
        metadata={
            "filename": "rag.md", "page": -1, "h1": "切块",
            "h2": "", "h3": "", "rerank_score": 0.9,
        },
    )


class _FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        return self.replies.pop(0)

    def invoke(self, messages):
        self.calls.append(messages)
        return self.replies.pop(0)


def _tool_call(name: str = "search_documents", args: dict | None = None):
    return AIMessage(
        content="",
        tool_calls=[{
            "name": name,
            "args": args or {"query": "q", "k": 2},
            "id": "call_1",
        }],
    )


# ==================== 1. 服务层状态 ====================

def test_outcome_empty_is_no_docs(monkeypatch):
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([], []))
    out = RS.retrieve_with_status("q", 3, user_id=52)
    assert out.status is RetrievalStatus.NO_DOCS
    assert out.docs == []
    assert out.error_code is None


def test_outcome_success(monkeypatch):
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([_doc()], []))
    out = RS.retrieve_with_status("q", 3, user_id=52)
    assert out.status is RetrievalStatus.SUCCESS
    assert len(out.docs) == 1


def test_vector_store_not_ready_is_error_without_leak(monkeypatch):
    def boom(*a, **k):
        raise VectorStoreNotReady("集合 doc_chunks_v3 不存在，路径 D:/secret/db")

    monkeypatch.setattr(RS, "_retrieve", boom)
    out = RS.retrieve_with_status("q", 3, user_id=52)

    assert out.status is RetrievalStatus.ERROR
    assert out.error_code == "vector_store_not_ready"
    assert out.http_status == 503
    assert "doc_chunks_v3" not in (out.public_message or "")
    assert "D:/secret" not in (out.public_message or "")


def test_embedding_timeout_is_error(monkeypatch):
    request = httpx.Request("POST", "http://test/v1/embeddings")

    def boom(*a, **k):
        raise openai.APITimeoutError(request=request)

    monkeypatch.setattr(RS, "_retrieve", boom)
    out = RS.retrieve_with_status("q", 3, user_id=52)

    assert out.status is RetrievalStatus.ERROR
    assert out.error_code == "embedding_timeout"
    assert out.error_type == "APITimeoutError"
    assert "APITimeoutError" not in (out.public_message or "")


def test_rerank_timeout_is_error(monkeypatch):
    def boom(*a, **k):
        raise RerankError("重排失败 at 10.0.0.5 password=secret")

    monkeypatch.setattr(RS, "_retrieve", boom)
    out = RS.retrieve_with_status("q", 3, user_id=52)

    assert out.status is RetrievalStatus.ERROR
    assert out.error_code == "rerank_unavailable"
    assert out.http_status == 503
    assert "10.0.0.5" not in (out.public_message or "")
    assert "secret" not in (out.public_message or "")


def test_unknown_retrieval_error_is_500(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("milvus down at 10.0.0.5 password=secret")

    monkeypatch.setattr(RS, "_retrieve", boom)
    out = RS.retrieve_with_status("q", 3, user_id=52)

    assert out.status is RetrievalStatus.ERROR
    assert out.error_code == "retrieval_failed"
    assert out.http_status == 500
    assert "10.0.0.5" not in (out.public_message or "")
    assert "secret" not in (out.public_message or "")


def test_generic_milvus_error_is_503():
    """pymilvus 的查询异常（非 VectorStoreNotReady）也要归为知识库不可用。"""
    class FakeMilvusError(Exception):
        pass

    FakeMilvusError.__module__ = "pymilvus.exceptions"
    code, message, http_status = classify_exception(FakeMilvusError("query failed"))

    assert code == "vector_store_unavailable"
    assert http_status == 503
    assert "query failed" not in message


def test_rag_service_no_docs_status(monkeypatch):
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([], []))
    fake = _FakeLLM([AIMessage(content=N.REFUSE_TEXT)])
    monkeypatch.setattr(RS, "get_llm", lambda: fake)

    service = RS.RagService()
    answer = service.answer(SearchRequest(question="q", k=3), user_id=52)
    search = service.search(SearchRequest(question="q", k=3), user_id=52)

    assert answer.status == "no_docs"
    assert answer.sources == []
    assert search.status == "no_docs"
    assert search.sources == []


def test_rag_service_error_raises_before_llm(monkeypatch):
    def boom(*a, **k):
        raise RerankError("fail")

    monkeypatch.setattr(RS, "_retrieve", boom)
    fake = _FakeLLM([AIMessage(content="不应调用")])
    monkeypatch.setattr(RS, "get_llm", lambda: fake)

    with pytest.raises(RetrievalError) as exc_info:
        RS.RagService().answer(SearchRequest(question="q", k=3), user_id=52)

    assert exc_info.value.code == "rerank_unavailable"
    assert exc_info.value.http_status == 503
    assert fake.calls == []


def test_rag_service_success_status(monkeypatch):
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([_doc()], []))
    search = RS.RagService().search(SearchRequest(question="q", k=3), user_id=52)
    assert search.status == "success"
    assert len(search.sources) == 1


def test_rag_answer_success_status(monkeypatch):
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([_doc()], []))
    fake = _FakeLLM([AIMessage(content="块大小 500")])
    monkeypatch.setattr(RS, "get_llm", lambda: fake)

    answer = RS.RagService().answer(SearchRequest(question="q", k=3), user_id=52)
    assert answer.status == "success"
    assert answer.answer == "块大小 500"


def test_low_relevance_is_defined_but_not_emitted(monkeypatch):
    """P0-03 只建立状态通道；低相关门控属于 P0-01，本阶段不改变行为。"""
    doc = _doc()
    doc.metadata["rerank_score"] = 0.01
    monkeypatch.setattr(RS, "_retrieve", lambda *a, **k: ([doc], []))

    out = RS.retrieve_with_status("q", 3, user_id=52)
    assert out.status is RetrievalStatus.SUCCESS  # 未做 P0-01 门控

    # 契约已支持 low_relevance，P0-01 可直接赋值，不需要再改 API
    from app.schemas.rag import SearchResponse
    resp = SearchResponse(question="q", sources=[], elapsed_ms=1, status="low_relevance")
    assert resp.status == "low_relevance"


# ==================== 2. 工具层载荷 ====================

def test_tool_empty_is_no_docs(monkeypatch):
    monkeypatch.setattr(T.rs, "_retrieve", lambda *a, **k: ([], []))
    body = json.loads(_run(T._search_documents_impl(52, "q", 3)))

    assert body["ok"] is True
    assert body["status"] == "no_docs"
    assert body["count"] == 0
    assert body["results"] == []
    assert body["note"]


def test_tool_system_error_is_explicit(monkeypatch):
    def boom(*a, **k):
        raise RerankError("重排失败 at 10.0.0.5 password=secret")

    monkeypatch.setattr(T.rs, "_retrieve", boom)
    body = json.loads(_run(T._search_documents_impl(52, "q", 3)))

    assert body["ok"] is False
    assert body["status"] == "error"
    assert body["error_kind"] == "system_error"
    assert body["error_code"] == "rerank_unavailable"
    assert "暂时不可用" in body["error"]
    assert "10.0.0.5" not in body["error"]
    assert "secret" not in body["error"]


def test_tool_invalid_query_is_not_system_error(monkeypatch):
    body = json.loads(_run(T._search_documents_impl(52, "   ", 3)))
    assert body["ok"] is False
    assert body["error_kind"] == "invalid_request"
    assert body["error_code"] == "invalid_query"


def test_tool_error_message_is_json_system_error():
    info = O.parse_tool_status(T.TOOL_ERROR_MESSAGE)
    assert info["ok"] is False
    assert info["error_kind"] == "system_error"
    assert info["error_code"] == "tool_execution_failed"


def test_tool_malformed_payload_is_error_not_empty():
    info = O.parse_tool_status("not json")
    assert info["ok"] is False
    assert info["status"] == "error"
    assert info["error_kind"] == "malformed_tool_payload"


def test_tool_legacy_error_payload_is_system_error():
    info = O.parse_tool_status('{"ok": false, "error": "旧格式错误"}')
    assert info["error_kind"] == "system_error"


def test_get_document_not_found_is_not_system_error(monkeypatch):
    async def fake_fetch(user_id, document_id):
        return None

    monkeypatch.setattr(T, "_fetch_document", fake_fetch)
    body = json.loads(_run(T._get_document_impl(52, 999)))

    assert body["ok"] is False
    assert body["error_kind"] == "not_found"
    assert body["error_code"] == "document_not_found"


def test_get_document_db_error_is_system_error(monkeypatch):
    async def boom(user_id, document_id):
        raise RuntimeError("db down password=secret")

    monkeypatch.setattr(T, "_fetch_document", boom)
    body = json.loads(_run(T._get_document_impl(52, 7)))

    assert body["error_kind"] == "system_error"
    assert body["error_code"] == "document_store_unavailable"
    assert "secret" not in body["error"]


# ==================== 3. Agent 图分支 ====================

def _invoke_graph(monkeypatch, replies, retrieve):
    fake = _FakeLLM(replies)
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    monkeypatch.setattr(T.rs, "_retrieve", retrieve)
    graph = G.build_react_graph(52)
    out = _run(graph.ainvoke({
        "messages": [HumanMessage(content="q")],
        "tool_rounds": 0,
        "service_error": False,
    }))
    return fake, out


def test_agent_no_docs_still_goes_to_llm(monkeypatch):
    """🔴 RAG-02 改写：Agent 检索无证据时**不再回 agent 生成答案**。

    用例名保留（历史契约），但语义已反转：修复前断言 `len(fake.calls) == 2`
    —— 工具返回 no_docs 后还回 agent 再调一次模型，让模型用自身知识
    编一个看似有依据的答案，正是 RAG-02 的漏洞。

    现在 `after_tools` 判定「本轮只调用了知识库工具且全部没拿到证据」
    → 走 `knowledge_refuse` 节点，**不调 LLM**，直接返回固定拒答文本。
    唯一的一次 LLM 调用是「决定要不要检索」的决策调用，不是答案生成。
    """
    fake, out = _invoke_graph(
        monkeypatch,
        [_tool_call(), AIMessage(content=N.REFUSE_TEXT)],
        lambda *a, **k: ([], []),
    )

    assert len(fake.calls) == 1, "无有效证据时不得再回 agent 生成答案"
    assert out["service_error"] is False
    assert out["messages"][-1].content == N.REFUSE_TEXT


def test_agent_system_error_short_circuits_without_second_llm(monkeypatch):
    def boom(*a, **k):
        raise RerankError("重排失败 at 10.0.0.5 password=secret")

    fake, out = _invoke_graph(monkeypatch, [_tool_call()], boom)

    assert len(fake.calls) == 1
    assert out["service_error"] is True
    assert out["messages"][-1].content == N.SERVICE_ERROR_TEXT
    assert out["messages"][-1].content != N.REFUSE_TEXT


def test_agent_tool_unexpected_exception_short_circuits(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("unexpected tool crash")

    monkeypatch.setattr(T, "_search_documents_impl", boom)
    fake, out = _invoke_graph(monkeypatch, [_tool_call()], lambda *a, **k: ([_doc()], []))

    assert len(fake.calls) == 1
    assert out["service_error"] is True
    assert out["messages"][-1].content == N.SERVICE_ERROR_TEXT


def test_agent_not_found_tool_error_does_not_short_circuit(monkeypatch):
    async def fake_fetch(user_id, document_id):
        return None

    monkeypatch.setattr(T, "_fetch_document", fake_fetch)
    fake, out = _invoke_graph(
        monkeypatch,
        [
            _tool_call("get_document", {"document_id": 999}),
            AIMessage(content="文档不存在"),
        ],
        lambda *a, **k: ([_doc()], []),
    )

    assert len(fake.calls) == 2
    assert out["service_error"] is False
    assert out["messages"][-1].content == "文档不存在"


# ==================== 4. SSE 输出层 ====================

def test_sse_error_tool_and_answer_status(monkeypatch):
    fake = _FakeLLM([_tool_call()])
    monkeypatch.setattr(N, "get_llm", lambda: fake)

    def boom(*a, **k):
        raise RerankError("重排失败 at 10.0.0.5 password=secret")

    monkeypatch.setattr(T.rs, "_retrieve", boom)

    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(S, "_checkpointer_ctx", fake_ctx)

    async def collect():
        return [f async for f in S._events("q", 52, "u52:p0-03")]

    frames = _run(collect())
    events = [f.split("\n")[0].replace("event: ", "") for f in frames]

    assert events == ["stage", "stage", "tool", "answer", "done"]

    tool_data = json.loads(
        next(f for f in frames if f.startswith("event: tool")).split("data: ", 1)[1]
    )
    assert tool_data["ok"] is False
    assert tool_data["status"] == "error"
    assert tool_data["error_kind"] == "system_error"
    assert tool_data["error_code"] == "rerank_unavailable"
    assert "10.0.0.5" not in tool_data["message"]

    answer_data = json.loads(
        next(f for f in frames if f.startswith("event: answer")).split("data: ", 1)[1]
    )
    assert answer_data["status"] == "error"
    assert answer_data["answer"] == N.SERVICE_ERROR_TEXT
    assert answer_data["sources"] == []


# ==================== 5. 路由映射 ====================

class _FakeUser:
    id = 52


class _FakeSvc:
    def answer(self, payload, *, user_id, request_id=None):
        raise RetrievalError(
            code="rerank_unavailable",
            public_message="检索重排服务暂时不可用，请稍后重试",
            http_status=503,
            internal_detail="secret 10.0.0.5",
        )

    def search(self, payload, *, user_id, request_id=None):
        raise RetrievalError(
            code="vector_store_unavailable",
            public_message="知识库暂时不可用，请稍后重试",
            http_status=503,
            internal_detail="secret 10.0.0.5",
        )


def _post(path: str, body: dict):
    async def scenario():
        transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(path, json=body)

    return _run(scenario())


def test_rag_route_maps_error_to_503_with_safe_body():
    fastapi_app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    fastapi_app.dependency_overrides[get_rag_service] = lambda: _FakeSvc()
    try:
        res = _post("/api/v1/chat/rag", {"question": "q", "k": 3})
    finally:
        fastapi_app.dependency_overrides.clear()

    assert res.status_code == 503
    assert res.json()["detail"] == "检索重排服务暂时不可用，请稍后重试"
    assert res.headers["X-Retrieval-Status"] == "error"
    assert res.headers["X-Error-Code"] == "rerank_unavailable"
    assert "secret" not in res.text
    assert "10.0.0.5" not in res.text


def test_search_route_maps_error_to_503_with_safe_body():
    fastapi_app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    fastapi_app.dependency_overrides[get_rag_service] = lambda: _FakeSvc()
    try:
        res = _post("/api/v1/search", {"question": "q", "k": 3})
    finally:
        fastapi_app.dependency_overrides.clear()

    assert res.status_code == 503
    assert res.json()["detail"] == "知识库暂时不可用，请稍后重试"
    assert res.headers["X-Retrieval-Status"] == "error"
    assert res.headers["X-Error-Code"] == "vector_store_unavailable"
    assert "secret" not in res.text


class _FakeRepo:
    async def get_by_thread(self, user_id, thread_id):
        return object()

    async def touch(self, conv, title=None):
        return conv

    async def commit(self):
        return None


class _FakeIdempotency:
    async def claim(self, **kw):
        return ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1)

    async def complete(self, **kw):
        return True

    async def fail(self, **kw):
        return True


def test_agent_route_returns_error_status(monkeypatch):
    async def fake_run(question, user_id, thread_id, request_id=None, **kwargs):
        return {
            "messages": [AIMessage(content=N.SERVICE_ERROR_TEXT)],
            "service_error": True,
        }

    monkeypatch.setattr(
        "app.api.routes.agent.run_react_agent", fake_run
    )
    fastapi_app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    fastapi_app.dependency_overrides[get_conversation_repository] = lambda: _FakeRepo()
    fastapi_app.dependency_overrides[get_idempotency_service] = lambda: _FakeIdempotency()
    try:
        res = _post("/api/v1/chat/agent", {"question": "q", "thread_id": "u52:t"})
    finally:
        fastapi_app.dependency_overrides.clear()

    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "error"
    assert data["answer"] == N.SERVICE_ERROR_TEXT
    assert data["sources"] == []
