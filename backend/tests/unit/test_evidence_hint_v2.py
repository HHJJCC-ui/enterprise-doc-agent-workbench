"""阶段23：数值 / 否定 / 条件 / UNKNOWN 日志 专项测试。

全部纯本地：不调 LLM / Embedding / Reranker / 不检索 / 不读 Gold。
"""
from __future__ import annotations

import json
import logging

import pytest
from langchain_core.documents import Document

import app.services.rag_service as RS
from app.rag import evidence_enforce as EE
from app.rag import evidence_hint as H
from app.rag.evidence_gate import EvidenceAction, EvidenceGate, EvidenceSufficiency
from app.rag.evidence_snapshot import EvidenceSnapshotStore
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus
from app.schemas.rag import SearchRequest

GATE = EvidenceGate()


def _doc(pk, text, filename="rag.md"):
    return Document(page_content=text, metadata={
        "pk": pk, "filename": filename, "source": f"db://documents/{pk}",
        "file_type": "markdown", "page": -1, "h1": "", "h2": "", "h3": "",
        "vector_score": 0.7, "rerank_score": 0.98,
    })


def _decide(question, docs):
    from app.rag.evidence_shadow import build_rag_evidence
    o = RetrievalOutcome(docs=docs, extras=[], status=RetrievalStatus.SUCCESS)
    items = build_rag_evidence(o)
    hint = H.build_rag_hint(question, items, retrieval_status=o.status)
    return hint, GATE.evaluate(o.status, items, hint=hint)


# ---------------- 数值：命中 / 缺失 / 不匹配 ----------------

def test_numeric_satisfied_supports_sufficient():
    """问数值 + 证据有该数值 → 可 SUFFICIENT（v2_013 类）。"""
    hint, decision = _decide(
        "chunk_overlap 的默认值是多少",
        [_doc(22, "| 参数 | 默认值 |\n| chunk_overlap | 150 |")],
    )
    assert hint.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert decision.action is EvidenceAction.ALLOW


def test_numeric_missing_blocks_sufficient():
    """问数值但证据没有数字 → 不能 SUFFICIENT（v2_041 类误放行）。"""
    hint, decision = _decide(
        "生产环境的 Milvus 集群应该配几个副本",
        [_doc(42, "三、距离度量的选择。生产环境仍需部署完整的 Milvus 集群。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert "数值" in hint.reason
    assert decision.action is EvidenceAction.REFUSE


def test_numeric_mismatch_blocks_sufficient():
    """问题指定 32 字节，证据只有 64 字节 → 不得 SUFFICIENT。"""
    hint, _ = _decide(
        "JWT 密钥长度不少于 32 字节吗",
        [_doc(1, "JWT 密钥长度必须不少于 64 字节。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert "32" in hint.reason or "数值" in hint.reason


def test_chinese_numeral_normalized():
    """「三到五」与「3~5」应等价。"""
    assert H.normalize_cn_numbers("常用值是三到五") == "常用值是3到5"
    hint, _ = _decide(
        "检索返回的块数量常用值是多少",
        [_doc(37, "检索返回的块数量。数量太小可能漏掉答案,太大则会引入噪声。常用值是三到五。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.SUFFICIENT


def test_list_marker_not_treated_as_number():
    """「三、距离度量」是列表序号，不是数值。"""
    assert H.normalize_cn_numbers("三、距离度量的选择") == "三、距离度量的选择"
    assert H.extract_numbers("三、距离度量") == []


def test_identifier_digits_ignored():
    """标识符里的数字（TXT-7F3A / bge-m3 / v2_013）不算数值。"""
    assert H.extract_numbers("TXT-7F3A 这个标记") == []
    assert H.extract_numbers("bge-m3 输出 1024 维向量") == [1024.0]
    assert H.extract_numbers("top_k=5") == [5.0]


def test_ordinal_not_treated_as_number():
    assert H.extract_numbers("第 11 个环节") == []


# ---------------- 否定 ----------------

def test_negative_question_with_affirmative_evidence_is_unknown():
    """问题问"是否不支持"，证据只写"支持" → 极性无法确认 → UNKNOWN。"""
    hint, decision = _decide(
        "系统是否不支持并发写入",
        [_doc(1, "系统支持并发写入，并做了连接池优化。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.UNKNOWN
    assert decision.action is EvidenceAction.REFUSE
    assert decision.rule == "declared_unknown"


def test_negative_question_with_negative_evidence_ok():
    """问题与证据都是否定 → 极性一致，可继续按覆盖判定。"""
    hint, _ = _decide(
        "系统是否不支持并发写入",
        [_doc(1, "系统不支持并发写入，并发会串数据。")],
    )
    assert hint.sufficiency is not EvidenceSufficiency.UNKNOWN


# ---------------- 条件 / 默认值 ----------------

def test_default_value_missing_in_evidence_blocks_sufficient():
    """问题问默认值，证据只给特殊条件下的值 → 不能 SUFFICIENT。"""
    hint, decision = _decide(
        "chunk_overlap 的默认值是多少",
        [_doc(1, "在高并发情况下，chunk_overlap 可以设置为 150。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert "默认" in hint.reason
    assert decision.action is EvidenceAction.REFUSE


def test_condition_ok_when_evidence_mentions_default():
    hint, _ = _decide(
        "chunk_overlap 的默认值是多少",
        [_doc(1, "chunk_overlap 的默认值是 150。")],
    )
    assert hint.sufficiency is EvidenceSufficiency.SUFFICIENT


# ---------------- 多证据组合（已知限制） ----------------

def test_multi_chunk_answer_is_under_rated():
    """答案分散在两块时，单块口径会低估（记录限制，不是 bug）。"""
    hint, _ = _decide(
        "Milvus 的默认度量方式是什么要注意什么",
        [
            _doc(42, "Milvus 的默认度量是 L2。"),
            _doc(43, "文本检索通常用 COSINE，建集合时必须显式指定。"),
        ],
    )
    # 单块最多只能覆盖一半 → 不可能 SUFFICIENT
    assert hint.sufficiency is not EvidenceSufficiency.SUFFICIENT


# ---------------- PARTIAL 安全边界 ----------------

def test_partial_refuses_under_default_policy():
    """PARTIAL 在默认策略下必须拒答（不能被当成完整回答许可）。"""
    decision = _gate_partial()
    verdict = EE.decide(
        RetrievalOutcome(docs=[_doc(1, "x")], extras=[], status=RetrievalStatus.SUCCESS),
        decision,
    )
    assert verdict.refused is True
    assert verdict.answer == EE.REFUSAL_PARTIAL


def test_partial_text_distinct_from_insufficient():
    assert EE.REFUSAL_PARTIAL != EE.REFUSAL_INSUFFICIENT
    assert EE.REFUSAL_PARTIAL != EE.REFUSAL_NO_EVIDENCE


def _gate_partial():
    from app.rag.evidence_gate import EvidenceDecision, EvidenceFeatures
    return EvidenceDecision(
        sufficiency=EvidenceSufficiency.PARTIAL, action=EvidenceAction.PARTIAL,
        features=EvidenceFeatures(evidence_count=1), rule="declared_partial",
    )


# ---------------- UNKNOWN 日志（P1） ----------------

def _capture_shadow(monkeypatch, tmp_path, question, docs, rid):
    recs: list[str] = []

    class _H(logging.Handler):
        def emit(self, record):
            if record.name == "evidence_gate.shadow":
                recs.append(record.getMessage())

    handler = _H()
    logger = logging.getLogger("evidence_gate.shadow")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)

    monkeypatch.setattr(
        RS, "retrieve_with_status",
        lambda q, k, *, user_id, use_rewrite=False: RetrievalOutcome(
            docs=docs, extras=[], status=RetrievalStatus.SUCCESS),
    )

    class _LLM:
        def invoke(self, messages):
            class _M:
                content = "答"
                response_metadata = {"model_name": "fake"}
            return _M()

    monkeypatch.setattr(RS, "get_llm", lambda: _LLM())
    try:
        RS.RagService(
            snapshot_store=EvidenceSnapshotStore(tmp_path / "s.jsonl")
        ).answer(SearchRequest(question=question, k=3), user_id=52, request_id=rid)
    finally:
        logger.removeHandler(handler)
    return [json.loads(r) for r in recs]


def test_shadow_logs_hint_sufficiency_unknown(monkeypatch, tmp_path):
    """UNKNOWN 必须作为独立字段出现，不能只靠 gate_rule 推测。"""
    logs = _capture_shadow(monkeypatch, tmp_path, "？", [_doc(1, "一些正文")], "rid-unk")
    assert len(logs) == 1
    log = logs[0]
    assert log["hint_sufficiency"] == "unknown"
    assert log["hint_rule_version"] == H.HINT_RULE_VERSION
    # Gate 的裁决仍是 insufficient（保守拒答），两者并存不矛盾
    assert log["sufficiency"] == "insufficient"
    assert log["gate_rule"] == "declared_unknown"


def test_shadow_logs_hint_sufficiency_sufficient(monkeypatch, tmp_path):
    logs = _capture_shadow(
        monkeypatch, tmp_path, "RAG 分为哪两个阶段",
        [_doc(32, "RAG 分为离线建库和在线检索两个阶段。")], "rid-suf",
    )
    assert logs[0]["hint_sufficiency"] == "sufficient"
    assert logs[0]["sufficiency"] == "sufficient"
    assert logs[0]["action"] == "allow"


def test_shadow_fields_backward_compatible(monkeypatch, tmp_path):
    """没有 hint 时两个新字段为 null，旧读取方按缺省处理即可。"""
    from app.rag.evidence_shadow import record_shadow
    recs: list[str] = []

    class _H(logging.Handler):
        def emit(self, record):
            if record.name == "evidence_gate.shadow":
                recs.append(record.getMessage())

    handler = _H()
    logger = logging.getLogger("evidence_gate.shadow")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        record_shadow(
            path="rag", request_id="rid-legacy",
            retrieval_status=RetrievalStatus.SUCCESS, reason="legacy",
            sufficiency="insufficient", action="refuse",
        )
    finally:
        logger.removeHandler(handler)
    log = json.loads(recs[0])
    assert log["hint_sufficiency"] is None
    assert log["hint_rule_version"] is None
