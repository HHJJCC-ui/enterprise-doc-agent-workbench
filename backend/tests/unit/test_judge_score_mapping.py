"""D1 评分映射修复专项测试（阶段16D）。

覆盖：correct/partial/incorrect 派生、unjudgeable 保持 null、
Judge 合法分保留、非法分拒绝、系统异常不参与映射、原始输出保留。
"""
from datetime import datetime, timezone

import pytest

from app.judge.evaluator import DERIVED_SCORE, evaluate
from app.judge.schemas import GoldRecord, JudgeConfig, JudgeInput, RuntimeRecord

QUOTE = "yield 之后的代码不能用来修改返回值。"


def _case(label="answerable", sources=None, exec_status="success", error_code=None):
    gold = GoldRecord.model_validate({
        "question_id": "q1",
        "question": "yield 之后有什么限制",
        "gold_label": label,
        "gold_answer": "yield 之后的代码不能用来修改返回值。",
        "evidence_ids": ["7"] if label != "unanswerable" else [],
        "evidence_quotes": [QUOTE] if label != "unanswerable" else [],
        "missing_information": ["缺失"] if label == "partial" else [],
    })
    return JudgeInput(
        gold=gold,
        runtime=RuntimeRecord(
            actual_answer="回答",
            actual_sources=sources or [],
            execution_status=exec_status,
            actual_error_code=error_code,
        ),
        config=JudgeConfig(
            model_name="mock-judge",
            judge_prompt_version="judge-v1.0",
            evaluation_time=datetime.now(timezone.utc),
        ),
    )


def _judge(**result):
    base = dict(correctness="correct", error_type="none", evidence_assessment="supported",
                refusal_assessment="not_applicable", hallucination_detected=False,
                unsupported_claims=[], reason="理由", needs_human_review=False)
    base.update(result)
    return lambda messages: dict(base)


def _support_source():
    return [{"filename": "fastapi.md", "preview": QUOTE}]


# --- D1-1 ~ D1-4：派生映射 ---

def test_correct_without_score_derives_1_0():
    out = evaluate(_case(sources=_support_source()), _judge(correctness="correct"))
    assert out.score == 1.0
    assert out.score_source == "derived"


def test_partially_correct_without_score_derives_0_5():
    out = evaluate(_case(sources=_support_source()), _judge(correctness="partially_correct"))
    assert out.score == 0.5
    assert out.score_source == "derived"


def test_incorrect_without_score_derives_0_0():
    out = evaluate(_case(sources=_support_source()), _judge(correctness="incorrect"))
    assert out.score == 0.0
    assert out.score_source == "derived"


def test_unjudgeable_without_score_stays_null():
    out = evaluate(_case(sources=_support_source()), _judge(correctness="unjudgeable"))
    assert out.score is None
    assert out.score_source == "unavailable"
    assert out.needs_human_review is True


# --- D1-5 ~ D1-6：Judge 给分 ---

def test_judge_valid_score_kept():
    out = evaluate(_case(sources=_support_source()), _judge(correctness="correct", score=0.5))
    assert out.score == 0.5
    assert out.score_source == "judge"


@pytest.mark.parametrize("bad", [87, -1, 0.7, "1.0"])
def test_judge_illegal_score_not_silently_accepted(bad):
    out = evaluate(_case(sources=_support_source()), _judge(correctness="correct", score=bad))
    assert out.score is None
    assert out.score_source == "unavailable"
    assert out.needs_human_review is True
    assert "非法 score" in out.reason


# --- D1-7：系统异常不参与映射 ---

@pytest.mark.parametrize("code", ["embedding_timeout", "rerank_unavailable", "vector_store_unavailable"])
def test_system_error_does_not_derive_score(code):
    out = evaluate(_case(exec_status="system_error", error_code=code), _judge())
    assert out.score is None
    assert out.score_source == "unavailable"
    assert out.correctness == "unjudgeable"
    assert out.result_type == "system_error"


def test_judge_error_does_not_derive_score():
    def fail(messages):
        raise RuntimeError("boom")
    out = evaluate(_case(sources=_support_source()), fail)
    assert out.score is None
    assert out.score_source == "unavailable"
    assert out.result_type == "judge_error"


# --- 映射表本身 ---

def test_derived_score_table_matches_spec():
    assert DERIVED_SCORE == {
        "correct": 1.0,
        "partially_correct": 0.5,
        "incorrect": 0.0,
        "unjudgeable": None,
    }
