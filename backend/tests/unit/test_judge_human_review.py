"""D2 人工复核规则修复专项测试（阶段16D）。

核心：证据 unverifiable 时强制 needs_human_review=true，Judge 不能覆盖；
且 unverifiable 不得被当作 unsupported / incorrect / hallucination / false_refusal。
"""
from datetime import datetime, timezone

import pytest

from app.judge.evaluator import assess_evidence_support, evaluate
from app.judge.schemas import GoldRecord, JudgeConfig, JudgeInput, RuntimeRecord

QUOTE = "yield 之后的代码不能用来修改返回值。"


def _case(label="answerable", sources=None, answer="回答"):
    gold = GoldRecord.model_validate({
        "question_id": "q1",
        "question": "yield 之后有什么限制",
        "gold_label": label,
        "gold_answer": "yield 之后的代码不能用来修改返回值。",
        "evidence_ids": ["7"] if label != "unanswerable" else [],
        "evidence_quotes": [QUOTE] if label != "unanswerable" else [],
        "missing_information": [],
    })
    return JudgeInput(
        gold=gold,
        runtime=RuntimeRecord(actual_answer=answer, actual_sources=sources or []),
        config=JudgeConfig(
            model_name="mock-judge",
            judge_prompt_version="judge-v1.0",
            evaluation_time=datetime.now(timezone.utc),
        ),
    )


def _judge(**result):
    base = dict(correctness="correct", error_type="none", evidence_assessment="unverifiable",
                refusal_assessment="not_applicable", hallucination_detected=False,
                unsupported_claims=[], reason="理由", needs_human_review=False)
    base.update(result)
    return lambda messages: dict(base)


# 无正文的来源 → unverifiable
def _no_text_sources():
    return [{"filename": "fastapi.md", "rerank_score": 0.98}]


# --- D2-1 ~ D2-2：强制复核 ---

def test_unverifiable_forces_review_even_if_judge_says_false():
    case = _case(sources=_no_text_sources())
    assert assess_evidence_support(case) == "unverifiable"
    out = evaluate(case, _judge(needs_human_review=False))
    assert out.needs_human_review is True
    assert "unverifiable" in out.reason


def test_unverifiable_keeps_review_true_when_judge_already_true():
    out = evaluate(_case(sources=_no_text_sources()), _judge(needs_human_review=True))
    assert out.needs_human_review is True


# --- D2-3：supported 正常逻辑 ---

def test_supported_does_not_force_review():
    sources = [{"filename": "fastapi.md", "preview": QUOTE}]
    case = _case(sources=sources)
    assert assess_evidence_support(case) == "supported"
    out = evaluate(case, _judge(needs_human_review=False))
    assert out.needs_human_review is False


# --- D2-4：unsupported 不得被当成 supported ---

def test_unsupported_not_promoted_to_supported():
    case = _case(sources=[{"filename": "x.md", "preview": "完全无关内容"}])
    assert assess_evidence_support(case) == "unsupported"
    out = evaluate(case, _judge(evidence_assessment="supported"))
    # 证据状态不改写 Judge 的 assessment 字段，但 false_refusal 必须被拦下
    out2 = evaluate(case, _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out2.correctness == "unjudgeable"
    assert out2.error_type != "false_refusal"


# --- D2-5 ~ D2-6：系统异常 / Judge 失败不被改写成普通结果 ---

@pytest.mark.parametrize("code", ["embedding_timeout", "tool_not_found"])
def test_system_error_not_rewritten_to_normal_review(code):
    gold = GoldRecord.model_validate({
        "question_id": "q1", "question": "q", "gold_label": "unanswerable",
        "gold_answer": "根据现有资料无法回答。",
    })
    case = JudgeInput(
        gold=gold,
        runtime=RuntimeRecord(execution_status="system_error", actual_error_code=code),
        config=JudgeConfig(model_name="m", judge_prompt_version="judge-v1.0",
                           evaluation_time=datetime.now(timezone.utc)),
    )
    out = evaluate(case, _judge())
    assert out.result_type == "system_error"
    assert out.error_type == code
    assert out.correctness == "unjudgeable"
    assert out.refusal_assessment == "not_applicable"


def test_judge_failure_not_rewritten_to_unjudgeable_evaluation():
    def fail(messages):
        raise RuntimeError("x")
    out = evaluate(_case(sources=_no_text_sources()), fail)
    assert out.result_type == "judge_error"
    assert out.error_type == "judge_error"


# --- D2：unverifiable 不等于其他状态 ---

def test_unverifiable_is_distinct_from_unsupported():
    unverifiable = _case(sources=[{"filename": "f.md"}])          # 有来源无正文
    unsupported = _case(sources=[{"filename": "f.md", "preview": "无关内容"}])
    assert assess_evidence_support(unverifiable) == "unverifiable"
    assert assess_evidence_support(unsupported) == "unsupported"
    assert assess_evidence_support(unverifiable) != assess_evidence_support(unsupported)


def test_unverifiable_does_not_become_incorrect_or_hallucination():
    out = evaluate(_case(sources=_no_text_sources()),
                   _judge(correctness="correct", hallucination_detected=False))
    assert out.correctness == "correct"
    assert out.hallucination_detected is False
    assert out.needs_human_review is True
