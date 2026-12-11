"""EvidenceGate 基础模块单元测试（P0-01 第一阶段）。

只测纯规则，不连 DB/Milvus/Redis、不调 LLM、不发网络请求。
"""
import pytest

from app.rag.evidence_gate import (
    EvidenceAction,
    EvidenceConflict,
    EvidenceDecision,
    EvidenceFeatures,
    EvidenceGate,
    EvidenceHint,
    EvidenceItem,
    EvidenceSufficiency,
)
from app.rag.retrieval_status import RetrievalStatus


def _item(
        evidence_id: str = "e1",
        text: str = "生产环境仍需部署完整的 Milvus 集群",
        score: float | None = None,
) -> EvidenceItem:
    return EvidenceItem(evidence_id=evidence_id, text=text, score=score)


def _gate() -> EvidenceGate:
    return EvidenceGate()


def test_retrieval_error_returns_error():
    d = _gate().evaluate(RetrievalStatus.ERROR, [_item()])
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "retrieval_error"


def test_no_docs_refuses():
    d = _gate().evaluate(RetrievalStatus.NO_DOCS, [])
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "retrieval_no_docs"


def test_empty_evidence_refuses_even_if_status_success():
    d = _gate().evaluate(RetrievalStatus.SUCCESS, [])
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "no_evidence"


def test_evidence_without_hint_refuses():
    """检索成功 + 有文档，但没有充分性依据，不能自动放行。"""
    d = _gate().evaluate(RetrievalStatus.SUCCESS, [_item(score=0.99)])
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "no_sufficiency_basis"


def test_explicit_sufficient_allows():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT),
    )
    assert d.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert d.action is EvidenceAction.ALLOW
    assert d.rule == "declared_sufficient"


def test_explicit_partial_returns_partial():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.PARTIAL,
            supported_parts=("集群部署",),
            missing_parts=("副本数",),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.PARTIAL
    assert d.action is EvidenceAction.PARTIAL
    assert d.supported_parts == ("集群部署",)
    assert d.missing_parts == ("副本数",)


def test_conflict_refuses():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1"), _item("e2")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            conflicts=(EvidenceConflict(part="块重叠", evidence_ids=("e1", "e2")),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.CONFLICT
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "conflict"
    assert d.conflicts[0].part == "块重叠"


def test_conflict_priority_over_sufficient():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1"), _item("e2")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            supported_parts=("全部",),
            conflicts=(EvidenceConflict(part="副本数"),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.CONFLICT
    assert d.action is EvidenceAction.REFUSE


def test_error_priority_over_conflict_and_sufficient():
    d = _gate().evaluate(
        RetrievalStatus.ERROR,
        [_item("e1"), _item("e2")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            conflicts=(EvidenceConflict(part="x"),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR


def test_input_evidence_is_not_modified():
    evidence = [_item("e1", "原文", 0.5), _item("e2", "另一段", 0.2)]
    snapshot = list(evidence)
    _gate().evaluate(
        RetrievalStatus.SUCCESS,
        evidence,
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT),
    )
    assert evidence == snapshot
    assert [e.evidence_id for e in evidence] == ["e1", "e2"]
    assert evidence[0].text == "原文"


def test_same_input_returns_same_decision():
    evidence = [_item("e1", score=0.7)]
    hint = EvidenceHint(
        sufficiency=EvidenceSufficiency.PARTIAL,
        supported_parts=("A",),
        missing_parts=("B",),
    )
    gate = _gate()
    a = gate.evaluate(RetrievalStatus.SUCCESS, evidence, hint=hint)
    b = gate.evaluate(RetrievalStatus.SUCCESS, evidence, hint=hint)
    assert a == b


def test_missing_fields_have_reasonable_defaults():
    decision = EvidenceDecision(
        sufficiency=EvidenceSufficiency.INSUFFICIENT,
        action=EvidenceAction.REFUSE,
    )
    assert decision.supported_parts == ()
    assert decision.missing_parts == ()
    assert decision.conflicts == ()
    assert decision.evidence_ids == ()
    assert decision.reason == ""
    assert decision.rule == ""
    assert isinstance(decision.features, EvidenceFeatures)
    assert decision.features.evidence_count == 0

    item = EvidenceItem(evidence_id="e1")
    assert item.text == ""
    assert item.score is None
    assert item.turn == 0

    hint = EvidenceHint()
    assert hint.sufficiency is None
    assert hint.supported_parts == ()


def test_invalid_retrieval_status_is_not_allowed():
    d = _gate().evaluate("success", [_item()])  # type: ignore[arg-type]
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "invalid_retrieval_status"


def test_duplicate_evidence_ids_are_deduplicated():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1"), _item("e1"), _item("e2")],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT),
    )
    assert d.evidence_ids == ("e1", "e2")
    assert d.features.evidence_count == 2


def test_unknown_evidence_id_is_not_referenced():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            evidence_ids=("e1", "ghost"),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert "ghost" not in d.evidence_ids
    assert d.evidence_ids == ("e1",)


def test_unknown_conflict_evidence_id_is_error():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            conflicts=(EvidenceConflict(part="x", evidence_ids=("e1", "ghost")),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "unknown_evidence_id"


def test_supported_and_missing_overlap_is_error():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.PARTIAL,
            supported_parts=("A",),
            missing_parts=("A",),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "part_both_supported_and_missing"


def test_sufficient_with_missing_parts_downgrades_to_partial():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            supported_parts=("集群部署",),
            missing_parts=("副本数",),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.PARTIAL
    assert d.action is EvidenceAction.PARTIAL
    assert d.missing_parts == ("副本数",)
    assert d.rule == "sufficient_downgraded_partial"


def test_sufficient_with_uncovered_required_parts_downgrades():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            supported_parts=("A",),
        ),
        required_parts=("A", "B"),
    )
    assert d.sufficiency is EvidenceSufficiency.PARTIAL
    assert d.action is EvidenceAction.PARTIAL
    assert d.missing_parts == ("B",)


def test_partial_with_conflict_is_conflict():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1")],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.PARTIAL,
            supported_parts=("A",),
            missing_parts=("B",),
            conflicts=(EvidenceConflict(part="B"),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.CONFLICT
    assert d.action is EvidenceAction.REFUSE


def test_low_relevance_without_hint_refuses():
    d = _gate().evaluate(RetrievalStatus.LOW_RELEVANCE, [_item(score=0.01)])
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE


def test_features_compute_scores_without_mutating():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item("e1", score=0.2), _item("e2", score=0.5)],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT),
    )
    assert d.features.has_scores is True
    assert d.features.top1 == 0.5
    assert d.features.top2 == 0.2
    assert d.features.mean_score == 0.35
    assert d.features.score_margin == 0.3


def test_no_docs_with_sufficient_hint_still_refuses():
    d = _gate().evaluate(
        RetrievalStatus.NO_DOCS,
        [],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.SUFFICIENT),
    )
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE


def test_explicit_insufficient_refuses():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.INSUFFICIENT),
    )
    assert d.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert d.action is EvidenceAction.REFUSE
    assert d.rule == "declared_insufficient"


def test_explicit_error_hint_returns_error():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(sufficiency=EvidenceSufficiency.ERROR),
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "declared_error"


def test_invalid_evidence_item_is_error():
    d = _gate().evaluate(RetrievalStatus.SUCCESS, [object()])  # type: ignore[list-item]
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "invalid_evidence_item"


def test_invalid_hint_type_is_error():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint={"sufficiency": "sufficient"},  # type: ignore[arg-type]
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "invalid_hint"


def test_invalid_sufficiency_is_error():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(sufficiency="sufficient"),  # type: ignore[arg-type]
    )
    assert d.sufficiency is EvidenceSufficiency.ERROR
    assert d.action is EvidenceAction.ERROR
    assert d.rule == "invalid_sufficiency"


def test_conflict_without_evidence_ids_is_still_conflict():
    d = _gate().evaluate(
        RetrievalStatus.SUCCESS,
        [_item()],
        hint=EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            conflicts=(EvidenceConflict(part="块重叠"),),
        ),
    )
    assert d.sufficiency is EvidenceSufficiency.CONFLICT
    assert d.action is EvidenceAction.REFUSE


def test_decision_is_frozen():
    decision = _gate().evaluate(RetrievalStatus.NO_DOCS, [])
    with pytest.raises(Exception):
        decision.sufficiency = EvidenceSufficiency.SUFFICIENT  # type: ignore[misc]
