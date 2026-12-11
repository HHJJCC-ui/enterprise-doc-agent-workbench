"""Judge Schema 单元测试（Pydantic v2）。"""
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.judge.schemas import (
    GoldRecord,
    JudgeConfig,
    JudgeInput,
    JudgeOutput,
    RuntimeRecord,
)


def _gold(**overrides):
    base = dict(
        question_id="q1",
        question="RAG 分为哪两个阶段",
        gold_label="answerable",
        gold_answer="RAG 分为离线建库和在线检索两个阶段。",
        evidence_ids=["32"],
        evidence_quotes=["RAG 分为离线建库和在线检索两个阶段,两者使用的组件不同,但共享同一个嵌入模型。"],
        missing_information=[],
    )
    base.update(overrides)
    return GoldRecord.model_validate(base)


def _runtime(**overrides):
    base = dict(actual_answer="离线建库和在线检索。", actual_sources=[])
    base.update(overrides)
    return RuntimeRecord.model_validate(base)


def _case(gold=None, runtime=None):
    return JudgeInput(
        gold=gold or _gold(),
        runtime=runtime or _runtime(),
        config=JudgeConfig(
            model_name="test-model",
            judge_prompt_version="judge-v1.0",
            evaluation_time=datetime.now(timezone.utc),
        ),
    )


def test_gold_record_three_labels_supported():
    for label in ("answerable", "partial", "unanswerable"):
        assert _gold(gold_label=label).is_supported() is True


def test_gold_record_conflict_is_not_supported():
    g = _gold(gold_label="conflict")
    assert g.is_supported() is False


def test_gold_record_forbids_extra_fields():
    with pytest.raises(ValidationError):
        GoldRecord.model_validate({
            "question_id": "q", "question": "q", "gold_label": "answerable",
            "gold_answer": "a", "typo_field": "x",
        })


def test_runtime_has_no_actual_evidence_ids_field():
    # 当前 API 不提供 actual_evidence_ids，Schema 不得声明它。
    with pytest.raises(ValidationError):
        RuntimeRecord.model_validate({"actual_evidence_ids": ["fake"]})


def test_runtime_system_error_literal():
    r = _runtime(execution_status="system_error", actual_error_code=" embedding_timeout ")
    assert r.execution_status == "system_error"
    assert r.actual_error_code == "embedding_timeout"


def test_judge_output_enum_validation():
    with pytest.raises(ValidationError):
        JudgeOutput(question_id="q", gold_label="answerable", correctness="maybe")
    with pytest.raises(ValidationError):
        JudgeOutput(question_id="q", gold_label="answerable", error_type="unknown_error")


def test_judge_output_score_only_three_values():
    assert JudgeOutput(question_id="q", gold_label="answerable", score=0.5).score == 0.5
    with pytest.raises(ValidationError):
        JudgeOutput(question_id="q", gold_label="answerable", score=87)


def test_judge_input_round_trip():
    case = _case()
    assert case.gold.question_id == "q1"
    assert case.config.dataset_version == "GoldDataset_v2_final"
