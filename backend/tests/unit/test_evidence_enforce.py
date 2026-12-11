"""阶段23/24：EvidenceGate Enforce 专项测试。

核心断言：
    - 默认关闭时，RAG 行为与开启前完全一致（同一 LLM 调用、sources 不变）；
    - 开启后按证据状态拒答，四类文案区分，不调用 LLM、不引用文档；
    - 系统异常仍走错误链路，不被伪装成"知识不足"；
    - request_id / Shadow / 快照 保持一致，且不重复检索。
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

import app.services.rag_service as RS
from app.api.dependencies import get_current_user, get_rag_service
from app.rag.retrieval_status import REFUSE_TEXT
from app.core.config import settings
from app.main import app
from app.rag import evidence_enforce as EE
from app.rag.evidence_gate import (
    EvidenceAction,
    EvidenceDecision,
    EvidenceFeatures,
    EvidenceSufficiency,
)
from app.rag.evidence_snapshot import EvidenceSnapshotStore
from app.rag.retrieval_status import RetrievalError, RetrievalOutcome, RetrievalStatus
from app.schemas.rag import RagAnswer, SearchRequest


# ---------------- 辅助 ----------------

def _doc(pk=7, text="证据正文"):
    from langchain_core.documents import Document
    return Document(page_content=text, metadata={
        "pk": pk, "filename": "fastapi.md", "source": "db://documents/46",
        "file_type": "markdown", "page": -1, "h1": "H", "h2": "H2", "h3": "",
        "vector_score": 0.7, "bm25_score": None, "rerank_score": 0.98,
    })


class _LLM:
    def __init__(self, content="模型答案"):
        self.calls = 0
        self._content = content

    def invoke(self, messages):
        self.calls += 1
        class _M:
            pass
        m = _M()
        m.content = self._content
        m.response_metadata = {"model_name": "fake-model"}
        return m


def _patch(monkeypatch, docs=None, status=RetrievalStatus.SUCCESS):
    calls = {"retrieve": 0}

    def fake_retrieve(question, k, *, user_id, use_rewrite=False):
        calls["retrieve"] += 1
        return RetrievalOutcome(docs=list(docs or []), extras=[], status=status)

    monkeypatch.setattr(RS, "retrieve_with_status", fake_retrieve)
    llm = _LLM()
    monkeypatch.setattr(RS, "get_llm", lambda: llm)
    return calls, llm


def _service(tmp_path):
    return RS.RagService(snapshot_store=EvidenceSnapshotStore(tmp_path / "s.jsonl"))


def _answer(service, *, request_id="rid-enf-1"):
    return service.answer(SearchRequest(question="问题", k=3), user_id=52, request_id=request_id)


@pytest.fixture
def enforce_on(monkeypatch):
    monkeypatch.setattr(settings.evidence_gate, "enforce_rag", True)
    return True


@pytest.fixture
def enforce_off(monkeypatch):
    monkeypatch.setattr(settings.evidence_gate, "enforce_rag", False)
    return False


# ---------------- 默认关闭：行为零变化 ----------------

def test_default_is_disabled():
    assert settings.evidence_gate.enforce_rag is False
    assert settings.evidence_gate.enforce_agent is False


def test_off_uses_llm_and_keeps_sources(monkeypatch, tmp_path, enforce_off):
    calls, llm = _patch(monkeypatch, docs=[_doc()])
    res = _answer(_service(tmp_path))
    assert llm.calls == 1
    assert res.answer == "模型答案"
    assert res.model == "fake-model"
    assert len(res.sources) == 1
    assert calls["retrieve"] == 1


def test_off_no_docs_still_answers(monkeypatch, tmp_path, enforce_off):
    """🔴 RAG-02 改写：Enforce 关闭时 no_docs **仍然拒答**，不调 LLM。

    修复前这条用例断言「关闭时 no_docs 仍走原有生成链路（不拒答）」——
    那正是 RAG-02 的漏洞本身：无证据时仍然调用 LLM 生成无依据答案。

    现在的语义：确定性无证据拒答是**硬性安全不变量**，不依赖
    `enforce_rag` 开关；EvidenceGate 开关只控制「有证据但不够充分」那类裁决。
    """
    _, llm = _patch(monkeypatch, docs=[], status=RetrievalStatus.NO_DOCS)
    res = _answer(_service(tmp_path))
    assert llm.calls == 0, "无有效证据时最终答案生成 LLM 调用次数必须为 0"
    assert res.status == "no_docs"
    assert res.answer == REFUSE_TEXT
    assert res.sources == []


# ---------------- 开启：按状态拒答 ----------------

def test_on_no_docs_refuses_without_llm(monkeypatch, tmp_path, enforce_on):
    """🔴 RAG-02 改写：无证据时走**确定性拒答**，文案用项目统一的那一句。

    修复前这条断言的是 EvidenceGate 自己的变体文案
    （`根据现有资料无法回答：未检索到与问题相关的内容。`）。
    现在确定性拒答先于 Enforce 执行，且任务要求「所有入口用同一句拒答文本」，
    因此这里改为断言项目规范里的 `根据现有资料无法回答`。
    """
    _, llm = _patch(monkeypatch, docs=[], status=RetrievalStatus.NO_DOCS)
    res = _answer(_service(tmp_path))
    assert llm.calls == 0, "拒答不得调用 LLM"
    assert res.answer == REFUSE_TEXT
    assert res.sources == []
    assert res.model == EE.ENFORCE_MODEL_TAG


def test_on_insufficient_with_evidence_refuses(monkeypatch, tmp_path, enforce_on):
    """有证据但无充分性依据 → 规则 no_sufficiency_basis → 拒答（文案区分）。"""
    _, llm = _patch(monkeypatch, docs=[_doc()])
    res = _answer(_service(tmp_path))
    assert llm.calls == 0
    assert res.answer == EE.REFUSAL_INSUFFICIENT
    assert res.answer != EE.REFUSAL_NO_EVIDENCE


def test_on_does_not_retrieve_twice(monkeypatch, tmp_path, enforce_on):
    calls, _ = _patch(monkeypatch, docs=[_doc()])
    _answer(_service(tmp_path))
    assert calls["retrieve"] == 1, "Enforce 不得重复检索"


def test_on_snapshot_records_enforce(monkeypatch, tmp_path, enforce_on):
    _patch(monkeypatch, docs=[_doc()])
    _answer(_service(tmp_path))
    rows = [json.loads(l) for l in (tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(rows) == 1
    snap = rows[0]
    assert snap["answer"] == EE.REFUSAL_INSUFFICIENT
    assert snap["enforce"]["action"] == "refuse"
    assert snap["enforce"]["sufficiency"] == "insufficient"
    assert snap["request_id"] == "rid-enf-1"
    assert snap["evidence_count"] == 1  # 证据仍被记录


def test_partial_refused_by_default(monkeypatch, tmp_path, enforce_on):
    """阶段23 策略：PARTIAL 默认也拒答（无答案范围约束机制，不能当完整许可）。"""
    _, llm = _patch(monkeypatch, docs=[_doc()])
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.PARTIAL, action=EvidenceAction.PARTIAL,
        features=EvidenceFeatures(evidence_count=1), rule="declared_partial",
    )
    verdict = EE.decide(
        RetrievalOutcome(docs=[_doc()], extras=[], status=RetrievalStatus.SUCCESS), decision,
    )
    assert verdict.refused is True
    assert verdict.answer == EE.REFUSAL_PARTIAL
    assert llm.calls == 0  # 未调用（只是直接测 decide）


def test_partial_allowed_when_policy_disabled():
    """显式关闭保守策略时，PARTIAL 才放行（供未来"答案范围约束"机制使用）。"""
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.PARTIAL, action=EvidenceAction.PARTIAL,
        features=EvidenceFeatures(evidence_count=1), rule="declared_partial",
    )
    verdict = EE.decide(
        RetrievalOutcome(docs=[_doc()], extras=[], status=RetrievalStatus.SUCCESS),
        decision, refuse_on_partial=False,
    )
    assert verdict.refused is False


# ---------------- 系统异常不被伪装 ----------------

def test_on_retrieval_error_still_raises(monkeypatch, tmp_path, enforce_on):
    _patch(monkeypatch, docs=[], status=RetrievalStatus.ERROR)
    with pytest.raises(RetrievalError):
        _answer(_service(tmp_path))


def test_on_llm_error_still_raises_when_not_refused(monkeypatch, tmp_path, enforce_on):
    """若证据足够（不拒答）但生成失败，仍应抛错，不能被吞成拒答。"""
    monkeypatch.setattr(settings.evidence_gate, "enforce_rag", False)  # 不拒答，走 LLM
    _patch(monkeypatch, docs=[_doc()])

    class _Boom:
        def invoke(self, messages):
            raise RuntimeError("llm down")

    monkeypatch.setattr(RS, "get_llm", lambda: _Boom())
    with pytest.raises(RuntimeError):
        _answer(_service(tmp_path))


def test_decide_error_status_never_refuses():
    outcome = RetrievalOutcome(docs=[], extras=[], status=RetrievalStatus.ERROR, error_code="embedding_timeout")
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.ERROR, action=EvidenceAction.ERROR,
        features=EvidenceFeatures(evidence_count=0), rule="retrieval_error",
    )
    assert EE.decide(outcome, decision).refused is False


# ---------------- 文案区分 ----------------

def test_refusal_texts_are_distinct():
    assert len({EE.REFUSAL_NO_EVIDENCE, EE.REFUSAL_INSUFFICIENT,
                EE.REFUSAL_CONFLICT, EE.REFUSAL_UNKNOWN}) == 4


def test_conflict_refusal_text():
    outcome = RetrievalOutcome(docs=[_doc()], extras=[], status=RetrievalStatus.SUCCESS)
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.CONFLICT, action=EvidenceAction.REFUSE,
        features=EvidenceFeatures(evidence_count=1), rule="conflict",
    )
    verdict = EE.decide(outcome, decision)
    assert verdict.refused is True
    assert verdict.answer == EE.REFUSAL_CONFLICT


def test_no_evidence_text_selected_by_count():
    outcome = RetrievalOutcome(docs=[], extras=[], status=RetrievalStatus.NO_DOCS)
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.INSUFFICIENT, action=EvidenceAction.REFUSE,
        features=EvidenceFeatures(evidence_count=0), rule="retrieval_no_docs",
    )
    assert EE.decide(outcome, decision).answer == EE.REFUSAL_NO_EVIDENCE


# ---------------- Agent 未接入 ----------------

def test_agent_flag_exists_but_not_wired():
    """Agent Enforce 仅有开关；RAG 服务不触碰 Agent 链路。"""
    assert hasattr(settings.evidence_gate, "enforce_agent")
    assert EE.is_enabled("agent") in (True, False)
    assert not hasattr(RS, "observe_agent_shadow")


# ---------------- HTTP 契约不变（Enforce 关闭） ----------------

class _FakeUser:
    id = 52


class _FakeSvc:
    def answer(self, payload, *, user_id, request_id=None):
        return RagAnswer(question=payload.question, answer="a", sources=[], status="success",
                         model="m", elapsed_ms=1, rewritten_queries=None)


def test_api_shape_unchanged(monkeypatch, enforce_off):
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    app.dependency_overrides[get_rag_service] = lambda: _FakeSvc()

    async def go():
        t = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=t, base_url="http://test") as c:
            return await c.post("/api/v1/chat/rag", json={"question": "q", "k": 2})

    try:
        res = asyncio.run(go())
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 200
    assert set(res.json()) == {"question", "answer", "sources", "status", "model",
                               "elapsed_ms", "rewritten_queries"}


# ---------------- 并发安全 ----------------

def test_concurrent_enforce_isolated(monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(settings.evidence_gate, "enforce_rag", True)
    _patch(monkeypatch, docs=[_doc()])
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    errors: list[str] = []

    def worker(i):
        try:
            RS.RagService(snapshot_store=store).answer(
                SearchRequest(question=f"q{i}", k=3), user_id=52, request_id=f"rid-{i}",
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{i}:{exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    rows = [json.loads(l) for l in (tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(rows) == 6
    assert len({r["request_id"] for r in rows}) == 6
    for r in rows:
        assert r["answer"] == EE.REFUSAL_INSUFFICIENT


# ---------------- Shadow 仍保留 ----------------

def test_shadow_still_logs_under_enforce(monkeypatch, tmp_path, enforce_on, caplog):
    _patch(monkeypatch, docs=[_doc()])
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    _answer(_service(tmp_path))
    logs = [json.loads(r.message) for r in caplog.records
            if r.name == "evidence_gate.shadow" and r.message.startswith("{")]
    assert len(logs) == 1
    assert logs[0]["mode"] == "shadow"
    assert logs[0]["request_id"] == "rid-enf-1"
