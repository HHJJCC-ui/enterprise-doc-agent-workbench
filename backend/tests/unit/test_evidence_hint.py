"""阶段21：运行时 EvidenceHint 生成与接入专项测试。

覆盖 12 项要求：
    1 真实证据支持核心内容 / 2 检索成功但无关 / 3 只能部分支持 / 4 无证据 /
    5 检索异常 / 6 明确冲突 / 7 无法判断 / 8 request 隔离 / 9 用户隔离 /
    10 旧接口兼容 / 11 与 Snapshot 同源 / 12 生产代码不读 Gold。

全部纯本地：不调 LLM / Embedding / Reranker / 不检索 / 不读 Gold。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from langchain_core.documents import Document

import app.services.rag_service as RS
from app.rag import evidence_hint as H
from app.rag.evidence_gate import (
    EvidenceAction,
    EvidenceGate,
    EvidenceHint,
    EvidenceSufficiency,
)
from app.rag.evidence_snapshot import EvidenceSnapshotStore
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus
from app.schemas.rag import SearchRequest

GATE = EvidenceGate()
HINT_SRC = Path(H.__file__).read_text(encoding="utf-8")


# ---------------- 构造证据 ----------------

def _doc(pk, text, filename="rag.md"):
    return Document(page_content=text, metadata={
        "pk": pk, "filename": filename, "source": f"db://documents/{pk}",
        "file_type": "markdown", "page": -1, "h1": "", "h2": "", "h3": "",
        "vector_score": 0.7, "rerank_score": 0.98,
    })


def _items(docs, status=RetrievalStatus.SUCCESS):
    from app.rag.evidence_shadow import build_rag_evidence
    return build_rag_evidence(RetrievalOutcome(docs=docs, extras=[], status=status))


def _decide(question, docs, status=RetrievalStatus.SUCCESS):
    items = _items(docs, status)
    hint = H.build_rag_hint(question, items, retrieval_status=status)
    return hint, GATE.evaluate(status, items, hint=hint)


# ---------------- 1. 真实证据支持核心内容 ----------------

def test_sufficient_when_single_chunk_covers_all_terms():
    """v2_001 的真实证据：单块包含 rag/分为/阶段。"""
    docs = [_doc(32, "RAG 分为离线建库和在线检索两个阶段,两者使用的组件不同,但共享同一个嵌入模型。")]
    hint, decision = _decide("RAG 分为哪两个阶段", docs)
    assert hint.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert decision.action is EvidenceAction.ALLOW
    assert decision.rule == "declared_sufficient"
    assert hint.rule_version == H.HINT_RULE_VERSION


# ---------------- 2. 检索成功但证据无关 ----------------

def test_insufficient_when_evidence_irrelevant():
    """v2_037 的真实情形：有 3 条文档，但都不含问题内容。"""
    docs = [
        _doc(20, "切块把长文档切成适合向量化的片段。"),
        _doc(27, "第 6 节 架构说明 本节说明 RAG 链路的第 6 个环节。"),
        _doc(31, "大模型有两个固有限制。"),
    ]
    hint, decision = _decide("公司食堂午饭几点开", docs)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert decision.action is EvidenceAction.REFUSE
    assert decision.rule == "declared_insufficient"
    assert "食堂" in hint.missing_parts


# ---------------- 3. 只能部分支持 ----------------

def test_partial_when_some_terms_missing():
    """audit_C2：证据给了长度要求，但没有"生成"方式。"""
    docs = [_doc(1, "核对 .env 中的数据库连接串、JWT 密钥与模型服务密钥。JWT 密钥长度必须不少于 32 字节。")]
    hint, decision = _decide("JWT 密钥有什么要求？怎么生成？", docs)
    assert hint.sufficiency is EvidenceSufficiency.PARTIAL
    assert decision.action is EvidenceAction.PARTIAL
    assert decision.rule == "declared_partial"
    assert "生成" in hint.missing_parts


# ---------------- 4. 没有检索到证据 ----------------

def test_insufficient_on_no_docs():
    hint, decision = _decide("RAG 分为哪两个阶段", [], status=RetrievalStatus.NO_DOCS)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert decision.action is EvidenceAction.REFUSE
    assert decision.rule == "retrieval_no_docs"


# ---------------- 5. 检索系统异常 ----------------

def test_none_and_error_on_retrieval_error():
    hint, decision = _decide("RAG 分为哪两个阶段", [], status=RetrievalStatus.ERROR)
    assert hint is None, "系统异常不得产出 hint（不能伪装成证据不足）"
    assert decision.action is EvidenceAction.ERROR
    assert decision.rule == "retrieval_error"


# ---------------- 6. 明确冲突 ----------------

def test_conflict_when_same_claim_has_different_numbers():
    docs = [
        _doc(1, "块大小 500 字符，适合中文文档。"),
        _doc(2, "块大小 800 字符，适合中文文档。"),
    ]
    hint, decision = _decide("块大小取多少字符", docs)
    assert hint.sufficiency is EvidenceSufficiency.CONFLICT
    assert hint.conflicts
    assert decision.action is EvidenceAction.REFUSE
    assert decision.rule == "conflict"


def test_ordinal_numbers_do_not_trigger_conflict():
    """“第 N 个环节”是序号，不是取值声明，不得判冲突。"""
    docs = [
        _doc(1, "第 8 个环节 输入契约必须一致。"),
        _doc(2, "第 11 个环节 输入契约必须一致。"),
    ]
    hint, _ = _decide("第 11 个环节在架构里处于什么位置", docs)
    assert hint.sufficiency is not EvidenceSufficiency.CONFLICT


# ---------------- 7. 无法判断 ----------------

def test_unknown_when_no_terms():
    docs = [_doc(1, "一些正文")]
    hint, decision = _decide("？", docs)
    assert hint.sufficiency is EvidenceSufficiency.UNKNOWN
    assert decision.action is EvidenceAction.REFUSE
    assert decision.rule == "declared_unknown"


def test_unknown_when_evidence_text_empty():
    docs = [_doc(1, "")]
    hint, decision = _decide("RAG 分为哪两个阶段", docs)
    assert hint.sufficiency is EvidenceSufficiency.UNKNOWN
    assert decision.rule == "declared_unknown"


# ---------------- 8. request 之间不串用 ----------------

def test_no_cross_request_reuse():
    d1 = [_doc(32, "RAG 分为离线建库和在线检索两个阶段。")]
    d2 = [_doc(99, "完全不同的内容，讲的是部署清单。")]
    h1, _ = _decide("RAG 分为哪两个阶段", d1)
    h2, _ = _decide("RAG 分为哪两个阶段", d2)
    assert h1.evidence_ids != h2.evidence_ids
    assert h1.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert h2.sufficiency is EvidenceSufficiency.INSUFFICIENT


def test_module_has_no_hint_cache():
    """模块不得有跨请求的 hint 缓存（只允许 jieba 惰性单例）。"""
    globals_ = {k: v for k, v in vars(H).items() if not k.startswith("__")}
    # 允许：停用词表 + 中文数字映射表（都是不可变常量，不是跨请求缓存）
    allowed = {"_CJK_STOPWORDS", "_EN_STOPWORDS", "_CN_DIGITS", "_CN_UNITS"}
    cache_like = [k for k, v in globals_.items()
                  if isinstance(v, (dict, list)) and k not in allowed]
    assert cache_like == [], f"发现可疑的模块级可变容器: {cache_like}"


# ---------------- 9. 用户之间不串用 ----------------

def test_no_cross_user_reuse(monkeypatch, tmp_path):
    """两个用户各自检索到不同证据 → hint 各自独立。"""
    captured: list = []

    def fake_retrieve(question, k, *, user_id, use_rewrite=False):
        docs = [_doc(32, "RAG 分为离线建库和在线检索两个阶段。")] if user_id == 52 \
            else [_doc(7, "部署检查清单：先启动后端并确认健康检查。")]
        return RetrievalOutcome(docs=docs, extras=[], status=RetrievalStatus.SUCCESS)

    monkeypatch.setattr(RS, "retrieve_with_status", fake_retrieve)
    monkeypatch.setattr(RS, "observe_rag_shadow",
                        lambda outcome, **kw: captured.append(kw.get("hint")))

    class _LLM:
        def invoke(self, messages):
            class _M:
                content = "答"
                response_metadata = {"model_name": "fake"}
            return _M()

    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")

    RS.RagService(snapshot_store=store).answer(
        SearchRequest(question="RAG 分为哪两个阶段", k=3), user_id=52, request_id="r52")
    RS.RagService(snapshot_store=store).answer(
        SearchRequest(question="RAG 分为哪两个阶段", k=3), user_id=99, request_id="r99")

    h52, h99 = captured
    assert h52.evidence_ids != h99.evidence_ids
    assert h52.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert h99.sufficiency is EvidenceSufficiency.INSUFFICIENT


# ---------------- 10. 旧接口兼容 ----------------

def test_hint_backward_compatible():
    """不带 rule_version 的旧写法仍可用。"""
    hint = EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT)
    assert hint.rule_version == ""
    d = GATE.evaluate(RetrievalStatus.SUCCESS, _items([_doc(1, "x")]), hint=hint)
    assert d.action is EvidenceAction.ALLOW


def test_gate_without_hint_still_refuses():
    """不传 hint 时保持原行为（no_sufficiency_basis → refuse）。"""
    d = GATE.evaluate(RetrievalStatus.SUCCESS, _items([_doc(1, "RAG 分为两个阶段")]))
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "no_sufficiency_basis"


def test_unknown_enum_is_additive():
    assert EvidenceSufficiency.UNKNOWN.value == "unknown"
    # 既有成员不变
    assert {m.value for m in EvidenceSufficiency} >= {
        "sufficient", "partial", "insufficient", "conflict", "error"}


# ---------------- 11. 与 Snapshot 同源 ----------------

def test_hint_and_snapshot_share_same_docs(monkeypatch, tmp_path):
    """Hint 的 evidence_ids 必须来自同一批最终证据项；Snapshot 记录同一批 docs。"""
    captured: dict = {}

    def fake_retrieve(question, k, *, user_id, use_rewrite=False):
        return RetrievalOutcome(
            docs=[_doc(32, "RAG 分为离线建库和在线检索两个阶段。"),
                  _doc(33, "第一步是加载，把文件读成 Document 对象。")],
            extras=[], status=RetrievalStatus.SUCCESS,
        )

    monkeypatch.setattr(RS, "retrieve_with_status", fake_retrieve)
    monkeypatch.setattr(RS, "observe_rag_shadow",
                        lambda outcome, **kw: captured.setdefault("hint", kw.get("hint")))

    class _LLM:
        def invoke(self, messages):
            class _M:
                content = "答"
                response_metadata = {"model_name": "fake"}
            return _M()

    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    RS.RagService(snapshot_store=store).answer(
        SearchRequest(question="RAG 分为哪两个阶段", k=3), user_id=52, request_id="r1")

    snap = [json.loads(l) for l in (tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines() if l][0]
    from app.rag.evidence_shadow import build_rag_evidence
    items = build_rag_evidence(RetrievalOutcome(
        docs=[_doc(32, "RAG 分为离线建库和在线检索两个阶段。"),
              _doc(33, "第一步是加载，把文件读成 Document 对象。")],
        extras=[], status=RetrievalStatus.SUCCESS))

    item_ids = {i.evidence_id for i in items}
    assert set(captured["hint"].evidence_ids) <= item_ids, "hint 的 id 必须来自同一批证据项"
    assert snap["evidence_count"] == len(items)
    assert [e["chunk_id"] for e in snap["evidences"]] == ["32", "33"]


# ---------------- 12. 生产代码不读 Gold ----------------

def _code_without_docstring(src: str) -> str:
    import ast
    tree = ast.parse(src)
    doc = ast.get_docstring(tree)
    return src.replace(doc, "") if doc else src


HINT_CODE = _code_without_docstring(HINT_SRC)


@pytest.mark.parametrize("forbidden", [
    "gold", "GoldDataset", "v2_001", "v2_009", "audit_C2", "v2_037",
    "evidence_quotes", "gold_answer", "gold_label", "gold_loader",
])
def test_hint_module_does_not_touch_gold(forbidden):
    """只在代码（去掉 docstring）里检查，注释里说明"不读 Gold"不算违规。"""
    assert forbidden.lower() not in HINT_CODE.lower(), f"evidence_hint 代码中出现禁止标识: {forbidden}"


def test_hint_module_does_not_call_models():
    for token in ("get_llm(", "embed_query", "rerank_documents", "retrieve_with_status", "openai"):
        assert token not in HINT_SRC, f"evidence_hint 不得调用 {token}"


# ---------------- 附加：判定的可解释性 ----------------

def test_hint_carries_reason_and_parts():
    docs = [_doc(1, "核对 .env 中的数据库连接串、JWT 密钥与模型服务密钥。JWT 密钥长度必须不少于 32 字节。")]
    hint, _ = _decide("JWT 密钥有什么要求？怎么生成？", docs)
    assert hint.reason and "覆盖" in hint.reason
    assert hint.supported_parts and hint.missing_parts
