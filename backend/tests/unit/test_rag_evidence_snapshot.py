"""阶段16E-2：RAG EvidenceSnapshot 专项测试。

覆盖 32 项要求：
    基础采集 10 / 最终证据正确性 6 / 异常 6 / 并发一致性 5 / 兼容性 5。

全部不连真实 Milvus/MySQL/LLM（真实端到端见 06_真实HTTP验证报告）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

import httpx
import pytest

import app.services.rag_service as RS
from app.api.dependencies import get_current_user, get_rag_service
from app.main import app
from app.rag.evidence_snapshot import EvidenceSnapshotStore, build_evidence
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus
from app.schemas.rag import RagAnswer, SearchRequest, SearchResponse, SourceItem


# ---------------- 辅助 ----------------

def _doc(pk, text, filename="rag.md"):
    from langchain_core.documents import Document
    return Document(
        page_content=text,
        metadata={
            "pk": pk, "filename": filename, "source": f"db://documents/{pk}",
            "file_type": "markdown", "page": -1, "h1": "H1", "h2": "H2", "h3": "",
            "vector_score": 0.7, "bm25_score": -1.5, "rerank_score": 0.95,
        },
    )


class _LLM:
    def __init__(self, content="固定答案", model="fake-model"):
        self._content = content
        self._model = model

    def invoke(self, messages):
        class _M:
            pass
        m = _M()
        m.content = self._content
        m.response_metadata = {"model_name": self._model} if self._model else {}
        return m


class _BoomLLM:
    def invoke(self, messages):
        raise RuntimeError("llm down")


def _patch_retrieve(monkeypatch, docs, status=RetrievalStatus.SUCCESS, error_code=None):
    def fake(question, k, *, user_id, use_rewrite=False):
        return RetrievalOutcome(
            docs=list(docs), extras=[], status=status,
            error_code=error_code, public_message="服务不可用" if error_code else None,
            http_status=503 if error_code else 200,
        )
    monkeypatch.setattr(RS, "retrieve_with_status", fake)


def _store(tmp_path: Path) -> EvidenceSnapshotStore:
    return EvidenceSnapshotStore(tmp_path / "snap.jsonl")


def _answer(store, question="问题", request_id="rid-abc12345", k=3):
    return RS.RagService(snapshot_store=store).answer(
        SearchRequest(question=question, k=k), user_id=52, request_id=request_id,
    )


# ---------------- 基础采集 1-10 ----------------

def test_01_snapshot_created(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert len(store.read_all()) == 1


def test_02_snapshot_id_unique(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store, request_id="rid-1")
    _answer(store, request_id="rid-2")
    rows = store.read_all()
    assert len({r["snapshot_id"] for r in rows}) == 2


def test_03_request_id_matches(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store, request_id="my-trace-0001")
    assert store.read_all()[0]["request_id"] == "my-trace-0001"


def test_04_question_matches(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store, question="RAG 分为哪两个阶段")
    assert store.read_all()[0]["question"] == "RAG 分为哪两个阶段"


def test_05_query_matches_actual(monkeypatch, tmp_path):
    """query_rewrite 默认关闭 → query == question，且 executed_queries 只含原问题。"""
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store, question="问题X")
    row = store.read_all()[0]
    assert row["query"] == "问题X"
    assert row["executed_queries"] == ["问题X"]
    assert row["rewritten_queries"] == []


def test_06_chunk_id_from_metadata(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A"), _doc(7, "正文B", "fastapi.md")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert [e["chunk_id"] for e in store.read_all()[0]["evidences"]] == ["32", "7"]


def test_07_content_from_page_content(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "这是真实 chunk 正文")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert store.read_all()[0]["evidences"][0]["content"] == "这是真实 chunk 正文"


def test_08_rank_matches_order(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(1, "A"), _doc(2, "B"), _doc(3, "C")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert [e["rank"] for e in store.read_all()[0]["evidences"]] == [1, 2, 3]
    assert [e["chunk_id"] for e in store.read_all()[0]["evidences"]] == ["1", "2", "3"]


def test_09_evidence_count_matches(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(1, "A"), _doc(2, "B")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    row = store.read_all()[0]
    assert row["evidence_count"] == 2 == len(row["evidences"])


def test_10_answer_matches(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM(content="最终回答内容"))
    store = _store(tmp_path)
    res = _answer(store)
    assert store.read_all()[0]["answer"] == "最终回答内容" == res.answer
    assert store.read_all()[0]["model"] == "fake-model" == res.model


# ---------------- 最终证据正确性 11-16 ----------------

def test_11_to_15_only_final_docs_collected(monkeypatch, tmp_path):
    """真实走 _retrieve：5 条 dense + 3 条 BM25 候选 → rerank 后仅 2 条最终 docs。
    快照必须只有这 2 条，证明不采集 Dense/BM25/RRF 候选、不采集 rerank 之前文档。
    """
    dense = [_doc(100 + i, f"dense{i}") for i in range(5)]
    sparse = [_doc(200 + i, f"sparse{i}") for i in range(3)]
    final = [_doc(100, "dense0"), _doc(201, "sparse1")]

    monkeypatch.setattr(RS, "vector_search", lambda q, k, user_id: [(d, 0.9) for d in dense])
    monkeypatch.setattr(RS, "search_sparse", lambda q, k, user_id: [(d, -1.0) for d in sparse])

    seen_candidates: list[int] = []

    def fake_rerank(question, candidates, k):
        seen_candidates.extend(len(candidates) for _ in [0])
        return final

    monkeypatch.setattr(RS, "rerank_documents", fake_rerank)
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())

    store = _store(tmp_path)
    _answer(store, k=2)
    row = store.read_all()[0]

    assert seen_candidates and seen_candidates[0] >= 5, "rerank 应收到候选池"
    assert row["evidence_count"] == 2
    assert [e["chunk_id"] for e in row["evidences"]] == ["100", "201"]
    # 候选池里的 101/202 等绝不应出现
    assert all(e["chunk_id"] not in {"101", "102", "103", "104", "202", "200"} for e in row["evidences"])


def test_16_prompt_content_accuracy(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A"), _doc(7, "正文B", "fastapi.md")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    row = store.read_all()[0]
    assert row["prompt_consistency"]["reconstructed_equals_actual"] is True
    joined = "\n\n".join(e["prompt_content"] for e in row["evidences"])
    assert joined == f"[来源: rag.md]\n正文A\n\n[来源: fastapi.md]\n正文B"
    # content 仍是原始正文，未被包装
    assert row["evidences"][0]["content"] == "正文A"


def test_16b_prompt_content_nulled_when_mismatch():
    """若重建与真实 context 不一致，必须置空 prompt_content 并标记（不伪造）。"""
    docs = [_doc(32, "正文A")]
    evidences, consistency = build_evidence(docs, "完全不同的上下文")
    assert consistency["reconstructed_equals_actual"] is False
    assert evidences[0]["prompt_content"] is None
    assert "不伪造" in consistency["note"]


# ---------------- 异常 17-22 ----------------

def test_17_no_docs(monkeypatch, tmp_path):
    """🔴 RAG-02 改写：no_docs 时**不调 LLM**，快照记 `refused_no_evidence`。

    修复前这条断言 `generation_status == "success"` —— 那意味着
    「检索没有结果，但仍然调用了 LLM 并把它的输出当成成功生成」，
    正是 RAG-02 的漏洞。现在无有效证据时确定性拒答，不产生生成。
    """
    _patch_retrieve(monkeypatch, [], status=RetrievalStatus.NO_DOCS)
    calls = {"n": 0}
    inner = _LLM(content="根据现有资料无法回答")

    class _CountingLLM:
        def invoke(self, messages):
            calls["n"] += 1
            return inner.invoke(messages)

    monkeypatch.setattr(RS, "get_llm", lambda: _CountingLLM())
    store = _store(tmp_path)
    _answer(store)
    row = store.read_all()[0]
    assert row["status"] == "no_docs"
    assert row["evidence_count"] == 0
    assert row["evidences"] == []
    assert row["generation_status"] == "refused_no_evidence"
    assert calls["n"] == 0, "无有效证据时最终答案生成 LLM 调用次数必须为 0"


def test_18_low_relevance(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(1, "弱相关")], status=RetrievalStatus.LOW_RELEVANCE)
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert store.read_all()[0]["status"] == "low_relevance"


def test_19_retrieval_error(monkeypatch, tmp_path):
    from app.rag.retrieval_status import RetrievalError

    _patch_retrieve(monkeypatch, [], status=RetrievalStatus.ERROR, error_code="vector_store_unavailable")
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    with pytest.raises(RetrievalError):
        _answer(store)
    row = store.read_all()[0]
    assert row["status"] == "error"
    assert row["error_code"] == "vector_store_unavailable"
    assert row["evidence_count"] == 0
    assert row["generation_status"] == "not_attempted"
    # 绝不能记成 unanswerable / no_docs
    assert row["status"] != "no_docs"


def test_20_llm_failure_keeps_evidence(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A"), _doc(7, "正文B")])
    monkeypatch.setattr(RS, "get_llm", lambda: _BoomLLM())
    store = _store(tmp_path)
    with pytest.raises(RuntimeError):
        _answer(store)
    row = store.read_all()[0]
    assert row["generation_status"] == "error"
    assert row["answer"] is None
    assert row["evidence_count"] == 2, "生成失败必须保留检索证据"
    assert [e["chunk_id"] for e in row["evidences"]] == ["32", "7"]


def test_21_store_failure_does_not_break_rag(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM(content="正常答案"))

    class _BrokenStore(EvidenceSnapshotStore):
        def append(self, snapshot):
            raise OSError("disk full")

    res = _answer(_BrokenStore(tmp_path / "x.jsonl"))
    assert res.answer == "正常答案"
    assert res.status == "success"


def test_22_store_failure_logs_error(monkeypatch, tmp_path, caplog):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())

    class _BrokenStore(EvidenceSnapshotStore):
        def append(self, snapshot):
            raise OSError("disk full")

    with caplog.at_level(logging.ERROR, logger="app.rag.evidence_snapshot"):
        _answer(_BrokenStore(tmp_path / "x.jsonl"))
    assert any("EvidenceSnapshot 写入失败" in r.getMessage() for r in caplog.records)
    # 日志不含正文
    assert "正文A" not in caplog.text


# ---------------- 并发一致性 23-27 ----------------

def test_23_25_concurrent_isolation(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    errors: list[str] = []

    def worker(i: int):
        try:
            RS.RagService(snapshot_store=store).answer(
                SearchRequest(question=f"问题{i}", k=3), user_id=52, request_id=f"rid-{i:04d}",
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{i}:{exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    rows = store.read_all()
    assert len(rows) == 8
    # snapshot_id 不重复
    assert len({r["snapshot_id"] for r in rows}) == 8
    # request_id 不错配：question 与 request_id 的序号一致
    for r in rows:
        idx = r["question"].replace("问题", "")
        assert r["request_id"] == f"rid-{int(idx):04d}"


def test_26_evidence_order_stable(monkeypatch, tmp_path):
    docs = [_doc(i, f"正文{i}") for i in range(1, 6)]
    _patch_retrieve(monkeypatch, docs)
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    assert [e["chunk_id"] for e in store.read_all()[0]["evidences"]] == ["1", "2", "3", "4", "5"]


def test_27_no_cross_user_evidence(monkeypatch, tmp_path):
    """不同 user_id 的请求各自写自己的快照，不共享证据。"""
    _patch_retrieve(monkeypatch, [_doc(32, "用户52的正文")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    RS.RagService(snapshot_store=store).answer(
        SearchRequest(question="q", k=3), user_id=52, request_id="rid-u52")
    RS.RagService(snapshot_store=store).answer(
        SearchRequest(question="q", k=3), user_id=99, request_id="rid-u99")
    rows = store.read_all()
    assert len(rows) == 2
    assert {r["request_id"] for r in rows} == {"rid-u52", "rid-u99"}
    # 第五阶段 HIGH-1：快照必须带可靠 user_id 归属（用于永久删除精确清理）
    by_request = {r["request_id"]: r for r in rows}
    assert by_request["rid-u52"]["user_id"] == 52
    assert by_request["rid-u99"]["user_id"] == 99


# ---------------- 兼容性 28-32 ----------------

class _FakeUser:
    id = 52


class _FakeSvc:
    def search(self, payload, *, user_id, request_id=None):
        return SearchResponse(
            question=payload.question,
            sources=[SourceItem(filename="f.md", source="db://documents/1", file_type="markdown",
                                score=0.5, bm25_score=None, rerank_score=0.9, page=None,
                                h1="", h2="", h3="")],
            elapsed_ms=1, rewritten_queries=None, status="success",
        )

    def answer(self, payload, *, user_id, request_id=None):
        return RagAnswer(question=payload.question, answer="a", sources=[],
                         status="success", model="m", elapsed_ms=1, rewritten_queries=None)


def _post(path, body):
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_rag_service] = lambda: _FakeSvc()

    async def go():
        t = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=t, base_url="http://test") as c:
            return await c.post(path, json=body)

    try:
        return asyncio.run(go())
    finally:
        app.dependency_overrides.clear()


def test_28_api_json_unchanged():
    assert set(_post("/api/v1/search", {"question": "q", "k": 2}).json()) == {
        "question", "sources", "status", "elapsed_ms", "rewritten_queries"}
    assert set(_post("/api/v1/chat/rag", {"question": "q", "k": 2}).json()) == {
        "question", "answer", "sources", "status", "model", "elapsed_ms", "rewritten_queries"}


def test_29_status_codes_unchanged():
    assert _post("/api/v1/search", {"question": "q", "k": 2}).status_code == 200
    assert _post("/api/v1/chat/rag", {"question": "q", "k": 2}).status_code == 200


def test_30_sse_route_untouched():
    """SSE 路由仍在且未被本阶段改动（仅检查注册存在）。"""
    from app.api.routes import stream
    assert hasattr(stream, "router")


def test_31_shadow_still_observes_only(monkeypatch, tmp_path, caplog):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM(content="答案"))
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    store = _store(tmp_path)
    res = _answer(store)
    assert res.answer == "答案"
    logs = [json.loads(r.message) for r in caplog.records
            if r.name == "evidence_gate.shadow" and r.message.startswith("{")]
    assert len(logs) == 1
    assert logs[0]["action"] == "refuse"          # Shadow 仍判 refuse
    assert res.answer == "答案"                    # 但业务未被拦截


def test_32_snapshot_does_not_include_secrets(monkeypatch, tmp_path):
    _patch_retrieve(monkeypatch, [_doc(32, "正文A")])
    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = _store(tmp_path)
    _answer(store)
    raw = (tmp_path / "snap.jsonl").read_text(encoding="utf-8").lower()
    for banned in ("api_key", "authorization", "bearer ", "password", "sk-"):
        assert banned not in raw
