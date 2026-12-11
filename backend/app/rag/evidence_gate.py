"""EvidenceGate 基础模块（P0-01 第一阶段）。

只做纯规则判定，不接 RAG/Agent，不做任何 IO：
    - 不查数据库、不访问 Milvus/Redis、不调 LLM、不发网络请求；
    - 不修改传入证据；
    - 相同输入得到相同输出。

两个维度严格分开：
    RetrievalStatus     检索过程状态（success/no_docs/low_relevance/error，沿用 P0-03）
    EvidenceSufficiency 证据是否足以回答（sufficient/partial/insufficient/conflict/error，本模块新增）

第一阶段只认「显式标记」：
    - 有证据但没有充分性依据 -> insufficient/refuse；
    - 不凭「有文档 / 检索成功 / 分数高」自动放行；
    - 未来 EvidenceJudge 产出 EvidenceHint，再交给本模块做最终裁决。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Sequence

from app.rag.retrieval_status import RetrievalStatus


class EvidenceSufficiency(str, Enum):
    """证据充分性（与 RetrievalStatus 严格分离）。"""

    SUFFICIENT = "sufficient"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"
    CONFLICT = "conflict"
    ERROR = "error"
    # 阶段21：规则无法可靠判断（例如证据正文为空、问题无可匹配内容词）。
    # 语义上等同于"不提供放行依据"，Gate 一律保守拒答。
    UNKNOWN = "unknown"


class EvidenceAction(str, Enum):
    """服务端最终动作。"""

    ALLOW = "allow"
    PARTIAL = "partial"
    REFUSE = "refuse"
    ERROR = "error"


@dataclass(frozen=True)
class EvidenceItem:
    """一条可供判定的证据。

    只保存判定/追溯需要的字段；正文仅在内存中使用，不写日志。
    """

    evidence_id: str
    text: str = ""
    score: float | None = None
    filename: str | None = None
    section: str | None = None
    doc_id: int | None = None
    chunk_id: int | None = None
    turn: int = 0
    tool_call_id: str | None = None


@dataclass(frozen=True)
class EvidenceConflict:
    """一条明确的证据冲突。"""

    part: str
    evidence_ids: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class EvidenceHint:
    """上游（规则/Judge）给出的显式判定依据。

    第一阶段不做内容级识别；只有带 hint 且 sufficiency 明确时才可能放行。
    """

    sufficiency: EvidenceSufficiency | None = None
    supported_parts: tuple[str, ...] = ()
    missing_parts: tuple[str, ...] = ()
    conflicts: tuple[EvidenceConflict, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    reason: str = ""
    # 阶段21：产出该 hint 的规则版本，便于回溯"这条判定是哪版规则给的"
    rule_version: str = ""
    # 阶段26：答案槽位（见 app/rag/answer_slot.py）。
    # 用裸 tuple 而不是具体类型，避免 evidence_gate ← answer_slot 的循环导入。
    answer_type: str = ""
    answer_slots: tuple = ()


@dataclass(frozen=True)
class EvidenceFeatures:
    """可解释特征；本阶段只记录，不参与 sufficient 判定。"""

    retrieval_status: RetrievalStatus | None = None
    evidence_count: int = 0
    has_scores: bool = False
    top1: float | None = None
    top2: float | None = None
    mean_score: float | None = None
    score_margin: float | None = None


@dataclass(frozen=True)
class EvidenceDecision:
    """一次证据判定的完整结果。"""

    sufficiency: EvidenceSufficiency
    action: EvidenceAction
    supported_parts: tuple[str, ...] = ()
    missing_parts: tuple[str, ...] = ()
    conflicts: tuple[EvidenceConflict, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    reason: str = ""
    features: EvidenceFeatures = field(default_factory=EvidenceFeatures)
    rule: str = ""


class EvidenceGate:
    """纯规则证据门控。

    无状态、无 IO、确定性；不依赖 EvidenceJudge。
    未来接入 Judge 时，由调用方把 Judge 输出转换成 EvidenceHint，
    不要在本类里直接调用模型。
    """

    def evaluate(
            self,
            retrieval_status: RetrievalStatus,
            evidence: Sequence[EvidenceItem] | None,
            *,
            hint: EvidenceHint | None = None,
            required_parts: Sequence[str] = (),
    ) -> EvidenceDecision:
        """执行规则判定。

        Args:
            retrieval_status: 检索状态（P0-03）。
            evidence: 证据列表；允许为空。
            hint: 显式判定依据；None 表示「没有充分性依据」。
            required_parts: 问题要求的关键信息；用于校验 sufficient 的一致性。
        """
        # 1) 非法检索状态：不能静默放行
        if not isinstance(retrieval_status, RetrievalStatus):
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=_features(None, ()),
                reason="非法检索状态，拒绝判定",
                rule="invalid_retrieval_status",
            )

        # 2) 证据对象校验（不做任何修改）
        raw_items = tuple(evidence or ())
        for item in raw_items:
            if not isinstance(item, EvidenceItem) or not isinstance(item.evidence_id, str) \
                    or not item.evidence_id.strip():
                return _decision(
                    sufficiency=EvidenceSufficiency.ERROR,
                    action=EvidenceAction.ERROR,
                    features=_features(retrieval_status, ()),
                    reason="证据对象非法或缺少 evidence_id",
                    rule="invalid_evidence_item",
                )

        items = _unique_items(raw_items)
        features = _features(retrieval_status, items)
        known_ids = {item.evidence_id for item in items}

        # 3) 检索系统异常优先级最高
        if retrieval_status is RetrievalStatus.ERROR:
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                reason="检索过程发生系统异常",
                rule="retrieval_error",
            )

        # 4) hint 自身合法性；非法 hint 不能静默放行
        if hint is not None and not isinstance(hint, EvidenceHint):
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, None),
                reason="hint 类型非法",
                rule="invalid_hint",
            )

        if hint is not None and hint.sufficiency is not None \
                and not isinstance(hint.sufficiency, EvidenceSufficiency):
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, None),
                reason="hint.sufficiency 非法",
                rule="invalid_sufficiency",
            )

        supported_parts = _normalize_parts(hint.supported_parts if hint else ())
        missing_parts = _normalize_parts(hint.missing_parts if hint else ())

        # conflicts 必须是 EvidenceConflict 且 part 非空；非法冲突不能被静默忽略
        raw_conflicts = hint.conflicts if hint else ()
        if raw_conflicts and not isinstance(raw_conflicts, (tuple, list)):
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, None),
                reason="hint.conflicts 类型非法",
                rule="invalid_conflict",
            )
        for conflict in raw_conflicts:
            if not isinstance(conflict, EvidenceConflict) \
                    or not isinstance(conflict.part, str) or not conflict.part.strip():
                return _decision(
                    sufficiency=EvidenceSufficiency.ERROR,
                    action=EvidenceAction.ERROR,
                    features=features,
                    evidence_ids=_evidence_ids(items, None),
                    reason="conflict 对象非法或 part 为空",
                    rule="invalid_conflict",
                )
        conflicts = _normalize_conflicts(raw_conflicts)

        # 5) 引用了不存在的 evidence id：不能静默放行
        unknown_ids = _unknown_ids(
            hint.evidence_ids if hint else (),
            conflicts,
            known_ids,
        )
        if unknown_ids:
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, None),
                conflicts=conflicts,
                reason=f"引用了不存在的证据 ID: {', '.join(sorted(unknown_ids))}",
                rule="unknown_evidence_id",
            )

        # 6) supported / missing 不能同时包含同一 part
        overlap = set(supported_parts) & set(missing_parts)
        if overlap:
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=f"同一 part 同时被标记为支持与缺失: {', '.join(sorted(overlap))}",
                rule="part_both_supported_and_missing",
            )

        # 7) 显式 error 优先于其他证据判定
        if hint is not None and hint.sufficiency is EvidenceSufficiency.ERROR:
            return _decision(
                sufficiency=EvidenceSufficiency.ERROR,
                action=EvidenceAction.ERROR,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=hint.reason or "证据判定过程发生系统异常",
                rule="declared_error",
            )

        # 8) 正常空结果：不是异常，但没有证据
        if retrieval_status is RetrievalStatus.NO_DOCS:
            return _decision(
                sufficiency=EvidenceSufficiency.INSUFFICIENT,
                action=EvidenceAction.REFUSE,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts or _normalize_parts(required_parts),
                conflicts=conflicts,
                reason="检索正常完成，但没有文档",
                rule="retrieval_no_docs",
            )

        # 9) 没有证据列表：不能因为 status=success 就放行
        if not items:
            return _decision(
                sufficiency=EvidenceSufficiency.INSUFFICIENT,
                action=EvidenceAction.REFUSE,
                features=features,
                evidence_ids=(),
                supported_parts=supported_parts,
                missing_parts=missing_parts or _normalize_parts(required_parts),
                conflicts=conflicts,
                reason="没有证据列表，无法判定",
                rule="no_evidence",
            )

        # 10) 冲突优先级高于 sufficient/partial
        if conflicts or (hint is not None and hint.sufficiency is EvidenceSufficiency.CONFLICT):
            return _decision(
                sufficiency=EvidenceSufficiency.CONFLICT,
                action=EvidenceAction.REFUSE,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=hint.reason if hint and hint.reason else "证据存在明确冲突",
                rule="conflict",
            )

        # 11) 显式 insufficient
        if hint is not None and hint.sufficiency is EvidenceSufficiency.INSUFFICIENT:
            return _decision(
                sufficiency=EvidenceSufficiency.INSUFFICIENT,
                action=EvidenceAction.REFUSE,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=hint.reason or "证据不足",
                rule="declared_insufficient",
            )

        # 12) 显式 partial
        if hint is not None and hint.sufficiency is EvidenceSufficiency.PARTIAL:
            return _decision(
                sufficiency=EvidenceSufficiency.PARTIAL,
                action=EvidenceAction.PARTIAL,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=hint.reason or "证据只能支持部分问题",
                rule="declared_partial",
            )

        # 13) 显式 sufficient：做一致性校验，矛盾时保守降级
        if hint is not None and hint.sufficiency is EvidenceSufficiency.SUFFICIENT:
            required = _normalize_parts(required_parts)
            uncovered = tuple(part for part in required if part not in set(supported_parts))
            if missing_parts or uncovered:
                combined_missing = _normalize_parts((*missing_parts, *uncovered))
                return _decision(
                    sufficiency=EvidenceSufficiency.PARTIAL,
                    action=EvidenceAction.PARTIAL,
                    features=features,
                    evidence_ids=_evidence_ids(items, hint),
                    supported_parts=supported_parts,
                    missing_parts=combined_missing,
                    conflicts=conflicts,
                    reason="显式 sufficient 但存在缺失/未覆盖的 required part，降级为 partial",
                    rule="sufficient_downgraded_partial",
                )
            return _decision(
                sufficiency=EvidenceSufficiency.SUFFICIENT,
                action=EvidenceAction.ALLOW,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts,
                conflicts=conflicts,
                reason=hint.reason or "显式标记为证据充分",
                rule="declared_sufficient",
            )

        # 14) 规则无法判断（UNKNOWN）：保守拒答，且原因明确写"无法判断"，
        #     不伪装成"证据不足"，便于运维区分"规则没判"与"规则判了不足"。
        if hint is not None and hint.sufficiency is EvidenceSufficiency.UNKNOWN:
            return _decision(
                sufficiency=EvidenceSufficiency.INSUFFICIENT,
                action=EvidenceAction.REFUSE,
                features=features,
                evidence_ids=_evidence_ids(items, hint),
                supported_parts=supported_parts,
                missing_parts=missing_parts or _normalize_parts(required_parts),
                conflicts=conflicts,
                reason=hint.reason or "规则无法可靠判断证据是否充分",
                rule="declared_unknown",
            )

        # 15) 有证据但没有充分性依据：保守拒答
        return _decision(
            sufficiency=EvidenceSufficiency.INSUFFICIENT,
            action=EvidenceAction.REFUSE,
            features=features,
            evidence_ids=_evidence_ids(items, hint),
            supported_parts=supported_parts,
            missing_parts=missing_parts or _normalize_parts(required_parts),
            conflicts=conflicts,
            reason="有证据，但没有充分性判定依据",
            rule="no_sufficiency_basis",
        )


def _decision(
        *,
        sufficiency: EvidenceSufficiency,
        action: EvidenceAction,
        features: EvidenceFeatures,
        evidence_ids: tuple[str, ...] = (),
        supported_parts: tuple[str, ...] = (),
        missing_parts: tuple[str, ...] = (),
        conflicts: tuple[EvidenceConflict, ...] = (),
        reason: str = "",
        rule: str = "",
) -> EvidenceDecision:
    return EvidenceDecision(
        sufficiency=sufficiency,
        action=action,
        supported_parts=supported_parts,
        missing_parts=missing_parts,
        conflicts=conflicts,
        evidence_ids=_dedupe(evidence_ids),
        reason=reason,
        features=features,
        rule=rule,
    )


def _unique_items(items: tuple[EvidenceItem, ...]) -> tuple[EvidenceItem, ...]:
    """按 evidence_id 去重，保留首次出现顺序。"""
    out: list[EvidenceItem] = []
    seen: set[str] = set()
    for item in items:
        if item.evidence_id in seen:
            continue
        seen.add(item.evidence_id)
        out.append(item)
    return tuple(out)


def _dedupe(values: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return tuple(out)


def _normalize_parts(parts: Sequence[str] | None) -> tuple[str, ...]:
    if not parts:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not isinstance(part, str):
            continue
        clean = part.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return tuple(out)


def _normalize_conflicts(conflicts: Sequence[EvidenceConflict] | None) -> tuple[EvidenceConflict, ...]:
    if not conflicts:
        return ()
    out: list[EvidenceConflict] = []
    for conflict in conflicts:
        if not isinstance(conflict, EvidenceConflict):
            continue
        part = conflict.part.strip() if isinstance(conflict.part, str) else ""
        if not part:
            continue
        out.append(EvidenceConflict(
            part=part,
            evidence_ids=_dedupe(conflict.evidence_ids or ()),
            description=conflict.description,
        ))
    return tuple(out)


def _unknown_ids(
        evidence_ids: Sequence[str],
        conflicts: tuple[EvidenceConflict, ...],
        known_ids: set[str],
) -> set[str]:
    referenced: list[str] = list(evidence_ids or ())
    for conflict in conflicts:
        referenced.extend(conflict.evidence_ids)
    return {value for value in referenced if value not in known_ids}


def _evidence_ids(items: tuple[EvidenceItem, ...], hint: EvidenceHint | None) -> tuple[str, ...]:
    if hint is not None and hint.evidence_ids:
        return _dedupe(hint.evidence_ids)
    return _dedupe([item.evidence_id for item in items])


def _features(
        retrieval_status: RetrievalStatus | None,
        items: tuple[EvidenceItem, ...],
) -> EvidenceFeatures:
    scores: list[float] = []
    for item in items:
        score = _finite_score(item.score)
        if score is not None:
            scores.append(score)
    scores.sort(reverse=True)
    count = len(scores)
    return EvidenceFeatures(
        retrieval_status=retrieval_status if isinstance(retrieval_status, RetrievalStatus) else None,
        evidence_count=len(items),
        has_scores=count > 0,
        top1=round(scores[0], 4) if count >= 1 else None,
        top2=round(scores[1], 4) if count >= 2 else None,
        mean_score=round(sum(scores) / count, 4) if count else None,
        score_margin=round(scores[0] - scores[1], 4) if count >= 2 else None,
    )


def _finite_score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None
