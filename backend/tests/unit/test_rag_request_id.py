"""阶段16E-1：RAG 请求追踪 ID（G1）测试。

覆盖：
    1. /api/v1/search 正常响应含 X-Request-ID
    2. /api/v1/chat/rag 正常响应含 X-Request-ID
    3. 服务端生成的 request_id 传递到 RagService
    4. Shadow 日志使用同一 request_id
    5. 并发请求获得不同 request_id
    6. 异常响应仍可追踪
    7. 未传时服务端自动生成
    8. 客户端合法 request_id 被采用
    9. 非法 request_id 被拒绝并重新生成（不污染日志）
    10. 不同请求不串用
    11. JSON 响应结构保持兼容
    12. Shadow 仍只观察（不改变业务结果）

全部使用 ASGI 传输 + dependency_overrides，不连真实 Milvus/LLM。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx

from app.api.dependencies import get_current_user, get_rag_service
from app.api.request_id import REQUEST_ID_HEADER, is_valid_request_id, new_request_id
from app.main import app
from app.rag.retrieval_status import RetrievalError
from app.schemas.rag import RagAnswer, SearchResponse, SourceItem

_UID_RE = re.compile(r"^[0-9a-f]{32}$")


class _FakeUser:
    id = 52


def _run(coro):
    return asyncio.run(coro)


def _source():
    return SourceItem(
        filename="rag.md", source="db://documents/51", file_type="markdown",
        score=0.7, bm25_score=None, rerank_score=0.99, page=None, h1="", h2="", h3="",
    )


class _RecordingSvc:
    """记录 route 传进来的 request_id；返回合法响应。"""

    def __init__(self):
        self.seen: list[str | None] = []

    def search(self, payload, *, user_id, request_id=None):
        self.seen.append(request_id)
        return SearchResponse(
            question=payload.question, sources=[_source()],
            elapsed_ms=1, rewritten_queries=None, status="success",
        )

    def answer(self, payload, *, user_id, request_id=None):
        self.seen.append(request_id)
        return RagAnswer(
            question=payload.question, answer="固定答案", sources=[_source()],
            status="success", model="fake-model", elapsed_ms=1, rewritten_queries=None,
        )


class _ErrorSvc:
    def search(self, payload, *, user_id, request_id=None):
        raise RetrievalError(
            code="vector_store_unavailable",
            public_message="知识库暂时不可用，请稍后重试",
            http_status=503,
        )

    def answer(self, payload, *, user_id, request_id=None):
        raise RetrievalError(
            code="rerank_unavailable",
            public_message="检索重排服务暂时不可用，请稍后重试",
            http_status=503,
        )


def _post(path: str, body: dict, *, headers: dict | None = None, svc=None):
    if svc is not None:
        app.dependency_overrides[get_rag_service] = lambda: svc
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(path, json=body, headers=headers or {})

    try:
        return _run(scenario())
    finally:
        app.dependency_overrides.clear()


# ---------- 1 / 2：两个接口都带 Header ----------

def test_search_returns_request_id_header():
    svc = _RecordingSvc()
    res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=svc)
    assert res.status_code == 200
    rid = res.headers.get(REQUEST_ID_HEADER)
    assert rid and _UID_RE.match(rid), f"非法 request_id: {rid!r}"


def test_rag_chat_returns_request_id_header():
    svc = _RecordingSvc()
    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=svc)
    assert res.status_code == 200
    rid = res.headers.get(REQUEST_ID_HEADER)
    assert rid and _UID_RE.match(rid)


# ---------- 3：Header 与 Service 收到的值完全一致 ----------

def test_header_equals_service_request_id_search():
    svc = _RecordingSvc()
    res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=svc)
    assert svc.seen == [res.headers[REQUEST_ID_HEADER]]


def test_header_equals_service_request_id_chat():
    svc = _RecordingSvc()
    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=svc)
    assert svc.seen == [res.headers[REQUEST_ID_HEADER]]


# ---------- 4：Shadow 日志使用同一 request_id ----------

def test_shadow_uses_same_request_id(monkeypatch, caplog):
    import app.services.rag_service as RS
    import app.rag.evidence_shadow as SH

    captured: dict = {}

    def fake_observe(outcome, *, user_id, question, request_id, hint=None):
        captured["request_id"] = request_id
        captured["hint"] = hint

    monkeypatch.setattr(RS, "observe_rag_shadow", fake_observe)
    monkeypatch.setattr(RS, "retrieve_with_status", lambda *a, **k: _fake_outcome())
    monkeypatch.setattr(RS, "format_docs", lambda docs: "ctx")
    monkeypatch.setattr(RS, "_to_source_items", lambda docs: [])
    monkeypatch.setattr(RS, "get_llm", lambda: _FakeLLM())

    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=None)
    # 上面用了真实 RagService，但依赖被 patch；Header 与 shadow 参数必须一致
    assert captured.get("request_id") == res.headers[REQUEST_ID_HEADER]


# ---------- 4b：真实 Shadow 日志行与 Header 逐字比对 ----------

def test_shadow_log_request_id_equals_header(monkeypatch, caplog):
    """走真实 RagService → 真实 observe_rag_shadow → 捕获 Shadow 日志行。"""
    import app.services.rag_service as RS

    class _Doc:
        page_content = "文档正文"
        metadata = {
            "filename": "rag.md", "source": "db://documents/51", "file_type": "markdown",
            "pk": 32, "h1": "", "h2": "", "h3": "", "page": -1,
            "vector_score": 0.7, "rerank_score": 0.99,
        }

    def fake_retrieve(question, k, *, user_id, use_rewrite=False):
        from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus
        return RetrievalOutcome(docs=[_Doc()], extras=[], status=RetrievalStatus.SUCCESS)

    monkeypatch.setattr(RS, "retrieve_with_status", fake_retrieve)
    monkeypatch.setattr(RS, "get_llm", lambda: _FakeLLM())
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")

    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=None)
    assert res.status_code == 200

    logs = []
    for record in caplog.records:
        if record.name != "evidence_gate.shadow":
            continue
        try:
            logs.append(json.loads(record.message))
        except (TypeError, ValueError):
            continue
    assert len(logs) == 1, f"Shadow 日志条数异常: {len(logs)}"
    assert logs[0]["path"] == "rag"
    assert logs[0]["request_id"] == res.headers[REQUEST_ID_HEADER], (
        f"Shadow request_id={logs[0]['request_id']!r} 与 Header="
        f"{res.headers[REQUEST_ID_HEADER]!r} 不一致"
    )


# ---------- 5 / 10：并发隔离 ----------

def test_concurrent_requests_get_distinct_ids():
    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await asyncio.gather(*[
                c.post("/api/v1/search", json={"question": f"q{i}", "k": 3})
                for i in range(5)
            ])

    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_rag_service] = lambda: _RecordingSvc()
    try:
        responses = _run(scenario())
    finally:
        app.dependency_overrides.clear()

    ids = [r.headers[REQUEST_ID_HEADER] for r in responses]
    assert len(set(ids)) == 5, f"并发出现 ID 串用: {ids}"


def test_sequential_requests_get_distinct_ids():
    a = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_RecordingSvc())
    b = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_RecordingSvc())
    assert a.headers[REQUEST_ID_HEADER] != b.headers[REQUEST_ID_HEADER]


# ---------- 6：异常响应仍可追踪 ----------

def test_error_response_keeps_request_id():
    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=_ErrorSvc())
    assert res.status_code == 503
    rid = res.headers.get(REQUEST_ID_HEADER)
    assert rid and _UID_RE.match(rid)
    # 原有错误 Header 不被破坏
    assert res.headers["X-Error-Code"] == "rerank_unavailable"
    assert res.headers["X-Retrieval-Status"] == "error"


def test_search_error_response_keeps_request_id():
    res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_ErrorSvc())
    assert res.status_code == 503
    assert _UID_RE.match(res.headers[REQUEST_ID_HEADER])


def test_validation_error_response_has_request_id():
    # 空 question -> 422（FastAPI 校验错误），仍应带 Header
    res = _post("/api/v1/search", {"question": "", "k": 3}, svc=_RecordingSvc())
    assert res.status_code == 422
    assert _UID_RE.match(res.headers[REQUEST_ID_HEADER])


# ---------- 7：未传时自动生成 ----------

def test_generates_id_when_absent():
    res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_RecordingSvc())
    assert _UID_RE.match(res.headers[REQUEST_ID_HEADER])


# ---------- 8：合法客户端 ID 被采用 ----------

def test_client_supplied_valid_id_is_used():
    svc = _RecordingSvc()
    client_id = "abc123def456abcd"
    res = _post("/api/v1/search", {"question": "q", "k": 3},
                headers={REQUEST_ID_HEADER: client_id}, svc=svc)
    assert res.headers[REQUEST_ID_HEADER] == client_id
    assert svc.seen == [client_id]


# ---------- 9：非法客户端 ID 被拒绝 ----------

def test_invalid_client_id_rejected_and_regenerated():
    svc = _RecordingSvc()
    bad = "bad id with spaces\n"
    res = _post("/api/v1/search", {"question": "q", "k": 3},
                headers={REQUEST_ID_HEADER: bad}, svc=svc)
    rid = res.headers[REQUEST_ID_HEADER]
    assert rid != bad
    assert _UID_RE.match(rid)
    assert svc.seen == [rid]


def test_is_valid_request_id_rules():
    assert is_valid_request_id("abc12345") is True
    assert is_valid_request_id("A-b_c.d:123") is True
    assert is_valid_request_id("short") is False          # <8
    assert is_valid_request_id("a" * 129) is False        # >128
    assert is_valid_request_id("has space") is False
    assert is_valid_request_id("inj\nection") is False
    assert is_valid_request_id(None) is False


# ---------- 已知限制：未处理异常 500 无法带 Header ----------

class _BoomSvc:
    def search(self, payload, *, user_id, request_id=None):
        raise RuntimeError("boom")

    def answer(self, payload, *, user_id, request_id=None):
        raise RuntimeError("boom")


def test_unhandled_500_has_no_header_but_is_logged(caplog):
    """文档化的已知限制：Starlette ServerErrorMiddleware 在中间件外层生成 500，
    该响应无法追加 Header；但 request_id 已写入日志，仍可追踪。"""
    with caplog.at_level(logging.ERROR, logger="app.api.request_id"):
        res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_BoomSvc())
    assert res.status_code == 500
    assert res.headers.get(REQUEST_ID_HEADER) is None
    assert any("request_id=" in r.getMessage() for r in caplog.records)


# ---------- 11：JSON 结构兼容 ----------

def test_search_json_shape_unchanged():
    res = _post("/api/v1/search", {"question": "q", "k": 3}, svc=_RecordingSvc())
    body = res.json()
    assert set(body) == {"question", "sources", "status", "elapsed_ms", "rewritten_queries"}
    assert set(body["sources"][0]) == {
        "filename", "source", "file_type", "score", "bm25_score",
        "rerank_score", "page", "h1", "h2", "h3",
    }


def test_chat_json_shape_unchanged():
    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=_RecordingSvc())
    body = res.json()
    assert set(body) == {
        "question", "answer", "sources", "status", "model", "elapsed_ms", "rewritten_queries",
    }


# ---------- 12：Shadow 只观察 ----------

def test_service_result_not_altered_by_request_id():
    svc = _RecordingSvc()
    res = _post("/api/v1/chat/rag", {"question": "q", "k": 3}, svc=svc)
    body = res.json()
    assert body["answer"] == "固定答案"
    assert body["status"] == "success"


# ---------- 辅助：真实 RagService 分支用 ----------

class _FakeLLM:
    def invoke(self, messages):
        class _M:
            content = "答案"
            response_metadata = {"model_name": "fake-model"}
        return _M()


def _fake_outcome():
    from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus

    class _Outcome(RetrievalOutcome):
        pass

    return RetrievalOutcome(docs=[], extras=[], status=RetrievalStatus.SUCCESS)
