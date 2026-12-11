"""EvidenceGate Enforce 层（阶段23）。

职责：
    把 EvidenceGate 的 `EvidenceDecision` 翻译成"是否拒答 + 拒答文案"。

边界（严格）：
    - **不重新检索**：只消费本次请求已有的 `RetrievalOutcome`；
    - **不调用 LLM / Embedding / Reranker**：纯函数；
    - **不改变证据内容、sources、request_id**；
    - 默认关闭（`settings.evidence_gate.enforce_rag=False`），开启后仍保留 Shadow；
    - 系统异常（`RetrievalStatus.ERROR`）不走拒答，由原有错误链路返回 5xx。

拒答文案按证据状态区分，不使用同一句话敷衍所有情况。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from app.core.config import settings
from app.rag.evidence_gate import (
    EvidenceAction,
    EvidenceDecision,
    EvidenceSufficiency,
)
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus

logger = logging.getLogger(__name__)

# 四类拒答文案（可解释、不编造引用）
REFUSAL_NO_EVIDENCE = "根据现有资料无法回答：未检索到与问题相关的内容。"
REFUSAL_INSUFFICIENT = "根据现有资料无法回答：检索到的资料不足以支持回答该问题。"
REFUSAL_CONFLICT = "根据现有资料无法回答：检索到的资料之间存在冲突，无法给出确定结论。"
REFUSAL_UNKNOWN = "根据现有资料无法回答。"
# 阶段23：证据只能支持一部分时的拒答文案（不给出不完整答案）
REFUSAL_PARTIAL = "根据现有资料只能部分回答该问题，为避免给出不完整或误导性的答案，暂不回答。"

# 拒答时写入 RagAnswer.model 的标识（不冒充任何真实模型）
ENFORCE_MODEL_TAG = "evidence_gate"


@dataclass(frozen=True)
class EnforceResult:
    """一次 Enforce 判定结果。"""

    refused: bool
    action: str = ""
    sufficiency: str = ""
    rule: str = ""
    answer: str = ""
    reason: str = ""

    def as_metadata(self) -> dict[str, str]:
        return {
            "action": self.action,
            "sufficiency": self.sufficiency,
            "rule": self.rule,
            "reason": self.reason,
        }


def is_enabled(path: str) -> bool:
    """该链路是否开启 Enforce。

    🔴 RAG-02：安全默认是**启用**。只有运维显式关闭才返回 False。

      * `rag` / `agent` 路径读对应配置；
      * 未知路径 / 配置读取异常 -> 一律返回 True（保护开启），
        绝不因为"认不出来"而静默放行。
    """
    try:
        if path == "rag":
            return bool(settings.evidence_gate.enforce_rag)
        if path == "agent":
            return bool(settings.evidence_gate.enforce_agent)
    except Exception:  # noqa: BLE001 - 配置读取失败时按"保护开启"处理
        logger.warning("EvidenceGate Enforce 配置读取失败，按启用处理 | path=%s", path)
        return True
    # 未知路径：安全默认启用
    return True


def _refusal_text(outcome: RetrievalOutcome, decision: EvidenceDecision) -> str:
    """按证据状态选择拒答文案（四类区分）。"""
    if decision.sufficiency is EvidenceSufficiency.CONFLICT:
        return REFUSAL_CONFLICT
    if decision.sufficiency is EvidenceSufficiency.INSUFFICIENT:
        no_evidence = (
            outcome.status is RetrievalStatus.NO_DOCS
            or decision.features.evidence_count == 0
        )
        return REFUSAL_NO_EVIDENCE if no_evidence else REFUSAL_INSUFFICIENT
    return REFUSAL_UNKNOWN


def decide(
        outcome: RetrievalOutcome,
        decision: EvidenceDecision,
        *,
        path: str = "rag",
        refuse_on_partial: bool | None = None,
) -> EnforceResult:
    """把决策翻译成拒答结果。纯函数，不产生任何外部调用。

    阶段23 的安全边界：
        - REFUSE → 拒答；
        - PARTIAL → **默认也拒答**（`refuse_on_partial=True`）。
          理由：当前没有"只回答有依据部分"的范围约束机制，放行 PARTIAL
          等于允许模型补全缺失信息（阶段22 实测 unanswerable 25% 落入 PARTIAL）。
        - ERROR → 交给原有异常链路，绝不伪装成"知识不足"。
    """
    if outcome.status is RetrievalStatus.ERROR:
        return EnforceResult(refused=False, action="error", reason="系统异常交给错误链路")

    if refuse_on_partial is None:
        refuse_on_partial = bool(settings.evidence_gate.refuse_on_partial)

    if decision.action is EvidenceAction.REFUSE:
        return EnforceResult(
            refused=True,
            action=decision.action.value,
            sufficiency=decision.sufficiency.value,
            rule=decision.rule,
            answer=_refusal_text(outcome, decision),
            reason=decision.reason,
        )

    if decision.action is EvidenceAction.PARTIAL and refuse_on_partial:
        return EnforceResult(
            refused=True,
            action=decision.action.value,
            sufficiency=decision.sufficiency.value,
            rule=decision.rule,
            answer=REFUSAL_PARTIAL,
            reason="证据只支持部分内容，且无答案范围约束机制，保守拒答",
        )

    return EnforceResult(
        refused=False,
        action=decision.action.value,
        sufficiency=decision.sufficiency.value,
        rule=decision.rule,
        reason=decision.reason,
    )
