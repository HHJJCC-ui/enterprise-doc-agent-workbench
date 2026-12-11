"""Judge 核心评估逻辑（纯逻辑 + 注入的 judge 客户端）。

纪律：
    - execution_status=system_error 时绝不调用 LLM Judge；
    - 系统异常独立结果类型，不进正常评分；
    - sources 非空 ≠ 相关 ≠ 支持答案，必须逐级判断；
    - 无法确认证据支持关系 → unjudgeable + needs_human_review。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from app.judge.prompt import PROMPT_VERSION, build_messages
from app.judge.schemas import (
    EXECUTION_SYSTEM_ERROR,
    JudgeInput,
    JudgeOutput,
    SUPPORTED_GOLD_LABELS,
)

SYSTEM_ERROR_TYPES = (
    "embedding_timeout",
    "rerank_unavailable",
    "vector_store_unavailable",
    "tool_not_found",
    "retrieval_error",
    "model_timeout",
    "model_error",
)

JudgeCallable = Callable[[list[dict[str, str]]], dict[str, Any]]

# D1：correctness -> 派生分数（仅在 Judge 未给分时使用）
DERIVED_SCORE = {
    "correct": 1.0,
    "partially_correct": 0.5,
    "incorrect": 0.0,
    "unjudgeable": None,
}

# D2：证据无法确认时必须人工复核，Judge 不可覆盖
FORCE_REVIEW_SUPPORT_STATES = ("unverifiable",)


# --------------------- 证据支持三级判断 ---------------------

def _source_texts(sources: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for s in sources:
        if not isinstance(s, dict):
            continue
        for key in ("text", "content", "preview", "page_content", "quote"):
            value = s.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
    return texts


def assess_evidence_support(gold: JudgeInput, runtime_texts: list[str] | None = None) -> str:
    """返回 absent / unverifiable / unsupported / partial / supported。

    这是证据支持关系判断，**不是**答案正确性判断（后者由 Judge 模型负责）。
    """
    raw_sources = runtime_sources(gold)
    sources = runtime_texts if runtime_texts is not None else _source_texts(raw_sources)
    if not raw_sources:
        return "absent"
    # 来源存在但没有可核对的文本内容：支持关系无法确认，不等于“无来源”。
    if not sources:
        return "unverifiable"

    blob = "\n".join(sources)
    quotes = [q for q in gold.gold.evidence_quotes if isinstance(q, str) and q.strip()]
    if not quotes:
        return "unverifiable"

    # 用 Gold 证据原文的关键片段辅助判断来源是否含有实质证据，
    # 仅作为“能否确认支持关系”的门槛，不据此判定答案对错。
    hits = sum(1 for q in quotes if _normalize(q)[:40] and _normalize(q)[:40] in _normalize(blob))
    if hits == 0:
        return "unsupported"
    if hits < len(quotes):
        return "partial"
    return "supported"


def runtime_sources(gold: JudgeInput) -> list[dict[str, Any]]:
    return gold.runtime.actual_sources


def _normalize(text: str) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", s)


def _looks_like_refusal(answer: str | None) -> bool:
    if not answer:
        return True
    text = _normalize(answer)
    markers = ("无法回答", "资料不足", "现有资料", "不知道", "无法确认", "没有相关信息")
    return any(m in text for m in markers)


# --------------------- 系统异常分支 ---------------------

def evaluate_system_error(case: JudgeInput) -> JudgeOutput:
    """不调用 LLM；系统异常独立结果。"""
    code = case.runtime.actual_error_code or "retrieval_error"
    if code not in SYSTEM_ERROR_TYPES and code != "judge_error":
        code = "retrieval_error"
    return JudgeOutput(
        question_id=case.gold.question_id,
        gold_label=case.gold.gold_label,
        result_type="system_error",
        predicted_result="system_error",
        correctness="unjudgeable",
        error_type=code,
        score=None,
        score_source="unavailable",
        reason=f"execution_status=system_error，error_code={code}；系统异常不进入 Gold 评分分母，不判 unanswerable。",
        evidence_assessment="not_applicable",
        refusal_assessment="not_applicable",
        hallucination_detected=False,
        unsupported_claims=[],
        needs_human_review=True,
        judge_model=case.config.model_name,
        judge_prompt_version=case.config.judge_prompt_version,
        evaluation_time=case.config.evaluation_time,
        system_error_type=code,
    )


def _judge_failure(case: JudgeInput, error_type: str, reason: str) -> JudgeOutput:
    """Judge 自身失败，非模型回答错误。"""
    return JudgeOutput(
        question_id=case.gold.question_id,
        gold_label=case.gold.gold_label,
        result_type="judge_error",
        predicted_result="unjudgeable",
        correctness="unjudgeable",
        error_type=error_type,
        score=None,
        score_source="unavailable",
        reason=reason,
        needs_human_review=True,
        judge_model=case.config.model_name,
        judge_prompt_version=case.config.judge_prompt_version,
        evaluation_time=case.config.evaluation_time,
    )


# --------------------- 主入口 ---------------------

def evaluate(case: JudgeInput, judge: JudgeCallable) -> JudgeOutput:
    """对单条样本评估。

    judge: 注入的可调用对象，接收 messages 返回 dict；测试用 Mock，不调用真实 LLM。
    """
    if case.gold.gold_label not in SUPPORTED_GOLD_LABELS:
        raise ValueError(f"不支持的 gold_label: {case.gold.gold_label!r}")

    if case.runtime.execution_status == EXECUTION_SYSTEM_ERROR:
        return evaluate_system_error(case)

    messages = build_messages(
        {"question": case.gold.question, "gold_answer": case.gold.gold_answer,
         "evidence_quotes": case.gold.evidence_quotes,
         "missing_information": case.gold.missing_information},
        {"actual_answer": case.runtime.actual_answer,
         "actual_sources": case.runtime.actual_sources},
        case.gold.gold_label,
    )

    try:
        raw = judge(messages)
    except TimeoutError:
        return _judge_failure(case, "judge_timeout", "Judge 调用超时；不伪造结果。")
    except Exception as exc:  # noqa: BLE001 - 统一归为 judge_error，不含异常原文
        return _judge_failure(case, "judge_error", f"Judge 调用失败（{type(exc).__name__}）；不伪造结果。")

    if not isinstance(raw, dict):
        return _judge_failure(case, "parse_error", "Judge 输出不是 JSON 对象。")

    judge_score_given = "score" in raw
    judge_score_value = raw.get("score") if judge_score_given else None
    payload = {k: v for k, v in raw.items() if k != "score"}

    try:
        out = JudgeOutput.model_validate({
            "question_id": case.gold.question_id,
            "gold_label": case.gold.gold_label,
            "judge_model": case.config.model_name,
            "judge_prompt_version": case.config.judge_prompt_version or PROMPT_VERSION,
            "evaluation_time": case.config.evaluation_time,
            **payload,
        })
    except (ValidationError, ValueError, TypeError):
        return _judge_failure(case, "parse_error", "Judge 输出字段或枚举非法。")

    # D1：Judge 未给分则按 correctness 派生；非法分数不静默接受，降级为 unavailable 并转人工。
    if judge_score_given and judge_score_value is not None:
        if judge_score_value in (0.0, 0.5, 1.0):
            out.score = float(judge_score_value)
            out.score_source = "judge"
        else:
            out.score = None
            out.score_source = "unavailable"
            out.needs_human_review = True
            out.reason = (out.reason + " | " if out.reason else "") + \
                f"Judge 返回非法 score={judge_score_value!r}，已拒绝接受并转人工复核。"
    else:
        derived = DERIVED_SCORE.get(out.correctness)
        out.score = derived
        out.score_source = "derived" if derived is not None else "unavailable"

    # 修订1：误拒答不能只看 sources 非空。
    support = assess_evidence_support(case)
    if out.error_type == "false_refusal" and support not in ("supported",):
        out.error_type = "none" if support == "unsupported" else "none"
        out.correctness = "unjudgeable"
        out.needs_human_review = True
        out.refusal_assessment = "not_applicable"
        out.score = None
        out.score_source = "unavailable"
        out.reason = (
            f"Judge 判 false_refusal，但证据支持关系为 {support}（来源存在≠相关≠支持答案），"
            "无法确认证据是否支持 Gold 核心答案，转人工复核。"
        )

    if out.correctness == "unjudgeable":
        out.needs_human_review = True
        out.score = None
        out.score_source = "unavailable"

    # D2：代码级证据判断 unverifiable 时强制人工复核，Judge 不可覆盖。
    if support in FORCE_REVIEW_SUPPORT_STATES:
        out.needs_human_review = True
        out.reason = (out.reason + " | " if out.reason else "") + \
            "代码级证据判断为 unverifiable（运行时来源无正文或无法核对），强制人工复核。"

    return out
