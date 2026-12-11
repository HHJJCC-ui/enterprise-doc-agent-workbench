"""Judge 输入 / 输出数据结构（Pydantic v2）。

字段来源：
    - Gold 侧：stage14 正式 Gold Dataset 实测字段（只读复制）；
    - 运行时侧：现有 API 响应 / Header / 源码可提供的字段；
    - 配置侧：版本追踪所需。

纪律：
    - extra="forbid"：字段拼错必须报错，不能被静默忽略；
    - 不伪造 actual_evidence_ids（当前 API 不提供），该字段不在此 Schema 中。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _StrictModel(BaseModel):
    """Judge 内部模型统一禁额外字段，避免静默丢失。"""

    model_config = ConfigDict(extra="forbid")


# ----------------------------- Gold 侧 -----------------------------

SUPPORTED_GOLD_LABELS = ("answerable", "partial", "unanswerable")
ALL_GOLD_LABELS = SUPPORTED_GOLD_LABELS + ("conflict", "needs_review")


class GoldRecord(_StrictModel):
    """正式 Gold 记录的最小必需投影。

    只取 Judge 评分需要的字段；其余历史字段保留在原文件，不在此重复。
    """

    question_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    gold_label: str
    gold_answer: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_quotes: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)

    # 仅两个多轮拆分样本具备；其余样本缺失属正常。
    parent_question_id: str | None = None
    conversation_context: list[str] | None = None

    @field_validator("gold_label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        if value not in ALL_GOLD_LABELS:
            raise ValueError(f"非法 gold_label: {value!r}")
        return value

    def is_supported(self) -> bool:
        return self.gold_label in SUPPORTED_GOLD_LABELS


# ----------------------------- 运行时侧 -----------------------------

EXECUTION_SUCCESS = "success"
EXECUTION_SYSTEM_ERROR = "system_error"


class RuntimeRecord(_StrictModel):
    """模型实际运行信息。

    actual_evidence_ids 刻意不设：当前 API 响应体不提供该字段，
    禁止从历史 order_based Shadow 映射伪造。
    """

    actual_answer: str | None = None
    actual_sources: list[dict[str, Any]] = Field(default_factory=list)
    actual_status: str = "success"
    actual_error_code: str | None = None
    execution_status: Literal["success", "system_error"] = EXECUTION_SUCCESS
    request_id: str | None = None
    actual_model: str | None = None
    http_status: int | None = None
    # 阶段17：关联的运行时证据快照 ID（用于结果可追溯；不参与评分计算）
    snapshot_id: str | None = None

    @field_validator("actual_error_code")
    @classmethod
    def _strip_code(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None


# ----------------------------- 配置侧 -----------------------------

class JudgeConfig(_StrictModel):
    model_name: str = Field(min_length=1)
    model_version: str = ""
    judge_prompt_version: str = Field(min_length=1)
    dataset_version: str = "GoldDataset_v2_final"
    evaluation_time: datetime


class JudgeInput(_StrictModel):
    gold: GoldRecord
    runtime: RuntimeRecord
    config: JudgeConfig


# ----------------------------- 输出侧 -----------------------------

CORRECTNESS = ("correct", "partially_correct", "incorrect", "unjudgeable")
ERROR_TYPES = (
    "none",
    "false_refusal",
    "hallucination",
    "unsupported_answer",
    "incomplete_answer",
    "incorrect_answer",
    "missed_refusal",
    "system_error",
    # 系统异常细分
    "embedding_timeout",
    "rerank_unavailable",
    "vector_store_unavailable",
    "tool_not_found",
    "retrieval_error",
    "model_timeout",
    "model_error",
    # Judge 自身异常
    "judge_error",
    "parse_error",
    "judge_timeout",
)
RESULT_TYPES = ("evaluation", "system_error", "judge_error")
SCORE_SOURCES = ("judge", "derived", "unavailable")
EVIDENCE_ASSESSMENT = ("supported", "partially_supported", "unsupported", "unverifiable", "not_applicable")
REFUSAL_ASSESSMENT = ("appropriate", "false_refusal", "missed_refusal", "not_applicable")


class JudgeOutput(_StrictModel):
    question_id: str = Field(min_length=1)
    gold_label: str
    result_type: str = "evaluation"
    predicted_result: str = "answer"
    correctness: str = "unjudgeable"
    error_type: str = "none"
    score: float | None = None
    score_source: str = "unavailable"
    reason: str = ""
    evidence_assessment: str = "not_applicable"
    refusal_assessment: str = "not_applicable"
    hallucination_detected: bool = False
    unsupported_claims: list[str] = Field(default_factory=list)
    needs_human_review: bool = False
    judge_model: str = ""
    judge_prompt_version: str = ""
    evaluation_time: datetime | None = None
    system_error_type: str | None = None

    @field_validator("correctness", "error_type", "result_type", "evidence_assessment", "refusal_assessment", "score_source")
    @classmethod
    def _check_enum(cls, value: str, info) -> str:
        field = info.field_name
        allowed = {
            "correctness": CORRECTNESS,
            "error_type": ERROR_TYPES,
            "result_type": RESULT_TYPES,
            "evidence_assessment": EVIDENCE_ASSESSMENT,
            "refusal_assessment": REFUSAL_ASSESSMENT,
            "score_source": SCORE_SOURCES,
        }[field]
        if value not in allowed:
            raise ValueError(f"非法 {field}: {value!r}")
        return value

    @field_validator("score")
    @classmethod
    def _check_score(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if value not in (0.0, 0.5, 1.0):
            raise ValueError(f"score 只允许 0/0.5/1/null，收到 {value!r}")
        return value
