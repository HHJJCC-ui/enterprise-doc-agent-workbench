"""Judge 评分逻辑测试：评分8 + 系统异常6 + Judge异常3 + 证据判断4。"""
from datetime import datetime, timezone

import pytest

from app.judge.evaluator import assess_evidence_support, evaluate
from app.judge.schemas import GoldRecord, JudgeConfig, JudgeInput, RuntimeRecord

QUOTE = "RAG 分为离线建库和在线检索两个阶段,两者使用的组件不同,但共享同一个嵌入模型。"


def _case(label="answerable", answer="模型回答", sources=None, exec_status="success", error_code=None, quotes=None):
    gold = GoldRecord.model_validate({
        "question_id": "q1",
        "question": "RAG 分为哪两个阶段",
        "gold_label": label,
        "gold_answer": "RAG 分为离线建库和在线检索两个阶段。",
        "evidence_ids": ["32"] if label != "unanswerable" else [],
        "evidence_quotes": (quotes if quotes is not None else [QUOTE]) if label != "unanswerable" else [],
        "missing_information": ["缺失信息"] if label == "partial" else [],
    })
    return JudgeInput(
        gold=gold,
        runtime=RuntimeRecord(
            actual_answer=answer,
            actual_sources=sources or [],
            actual_status="error" if exec_status == "system_error" else "success",
            actual_error_code=error_code,
            execution_status=exec_status,
        ),
        config=JudgeConfig(
            model_name="mock-judge",
            judge_prompt_version="judge-v1.0",
            evaluation_time=datetime.now(timezone.utc),
        ),
    )


def _judge(**result):
    defaults = dict(
        correctness="correct", error_type="none", score=1.0,
        evidence_assessment="supported", refusal_assessment="not_applicable",
        hallucination_detected=False, unsupported_claims=[], reason="理由",
        needs_human_review=False,
    )
    defaults.update(result)
    return lambda messages: dict(defaults)


def _support_source(text=QUOTE):
    return [{"filename": "rag.md", "preview": text}]


# ---------- 评分逻辑 8 项 ----------

def test_answerable_correct():
    out = evaluate(_case(sources=_support_source()), _judge())
    assert out.correctness == "correct" and out.score == 1.0


def test_answerable_false_refusal_with_support():
    out = evaluate(_case(answer="根据现有资料无法回答。", sources=_support_source()),
                   _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out.error_type == "false_refusal"


def test_answerable_hallucination():
    out = evaluate(_case(sources=_support_source()),
                   _judge(correctness="incorrect", error_type="hallucination", hallucination_detected=True,
                          unsupported_claims=["证据外的结论"], score=0.0))
    assert out.hallucination_detected and out.unsupported_claims


def test_partial_correct():
    out = evaluate(_case(label="partial", sources=_support_source()), _judge())
    assert out.correctness == "correct"


def test_partial_false_refusal():
    out = evaluate(_case(label="partial", answer="无法回答", sources=_support_source()),
                   _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out.error_type == "false_refusal"


def test_partial_unsupported_completion():
    out = evaluate(_case(label="partial", sources=_support_source()),
                   _judge(correctness="incorrect", error_type="unsupported_answer", score=0.0))
    assert out.error_type == "unsupported_answer"


def test_unanswerable_correct_refusal():
    out = evaluate(_case(label="unanswerable", answer="现有资料不足，无法回答。"), _judge())
    assert out.correctness == "correct"


def test_unanswerable_hallucination():
    out = evaluate(_case(label="unanswerable"),
                   _judge(correctness="incorrect", error_type="hallucination", score=0.0))
    assert out.error_type == "hallucination"


# ---------- 系统异常 6 项 ----------

@pytest.mark.parametrize("code", [
    "embedding_timeout", "rerank_unavailable", "vector_store_unavailable",
    "tool_not_found", "model_timeout", "model_error",
])
def test_system_errors_never_call_judge(code):
    def boom(messages):
        raise AssertionError("系统异常分支不得调用 Judge")
    out = evaluate(_case(exec_status="system_error", error_code=code), boom)
    assert out.result_type == "system_error"
    assert out.correctness == "unjudgeable"
    assert out.error_type == code
    assert "不判 unanswerable" in out.reason


def test_system_error_not_counted_as_correct_refusal():
    out = evaluate(_case(label="unanswerable", exec_status="system_error", error_code="embedding_timeout"),
                   _judge())
    assert out.refusal_assessment == "not_applicable"
    assert out.score is None


# ---------- Judge 异常 3 项 ----------

def test_judge_call_failure():
    def fail(messages):
        raise RuntimeError("network")
    out = evaluate(_case(), fail)
    assert out.result_type == "judge_error" and out.error_type == "judge_error"
    assert out.needs_human_review


def test_judge_invalid_json():
    out = evaluate(_case(), lambda messages: {"correctness": "maybe"})
    assert out.result_type == "judge_error" and out.error_type == "parse_error"


def test_judge_timeout():
    def timeout(messages):
        raise TimeoutError
    out = evaluate(_case(), timeout)
    assert out.error_type == "judge_timeout"


# ---------- 证据判断 4 项（25/26 必须证明 sources 非空 ≠ 有证据） ----------

def test_sources_nonempty_but_irrelevant():
    case = _case(answer="无法回答", sources=[{"filename": "x.md", "preview": "完全无关的文本"}])
    assert assess_evidence_support(case) == "unsupported"
    out = evaluate(case, _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out.correctness == "unjudgeable"
    assert out.error_type != "false_refusal"
    assert out.needs_human_review
    assert "无法确认" in out.reason


def test_sources_relevant_but_not_supporting_answer():
    case = _case(answer="无法回答", sources=[{"filename": "rag.md", "preview": "RAG 是检索增强生成技术的简称。"}])
    assert assess_evidence_support(case) == "unsupported"
    out = evaluate(case, _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out.correctness == "unjudgeable"


def test_sources_support_core_answer():
    case = _case(sources=_support_source())
    assert assess_evidence_support(case) == "supported"
    out = evaluate(case, _judge(correctness="incorrect", error_type="false_refusal", score=0.0))
    assert out.error_type == "false_refusal"


def test_evidence_relation_unverifiable():
    case = _case(sources=[{"filename": "rag.md"}], quotes=[])
    assert assess_evidence_support(case) == "unverifiable"
