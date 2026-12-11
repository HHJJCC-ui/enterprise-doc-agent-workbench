"""EvidenceGate Shadow Mode（P0-01 第二阶段）。

只观察、只记录，不执行 action：
    - 不提前 return、不改 Prompt、不改 sources/answer；
    - 不额外调用 LLM / 检索 / Reranker / DB；
    - 不改 API/SSE/图结构；
    - 任何 Shadow 异常都被吞掉，不影响主业务。

日志为结构化 JSON；不记录文档全文、完整 query、完整 answer、原始 user_id。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

from app.core.config import settings
from app.rag.evidence_gate import (
    EvidenceAction,
    EvidenceDecision,
    EvidenceGate,
    EvidenceHint,
    EvidenceItem,
    EvidenceSufficiency,
)
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus

GATE_VERSION = "v1"
MODE = "shadow"

# 默认开启；显式设置为 0/false/off/no 时关闭。关闭后 observe_* 直接返回。
SHADOW_ENABLED = os.getenv("EVIDENCE_GATE_SHADOW_ENABLED", "1").strip().lower() not in {
    "0", "false", "off", "no",
}

logger = logging.getLogger("evidence_gate.shadow")
# 只影响本 logger；不改变应用其他日志配置，也不修改 root logger。
# 生产环境由独立 handler 输出到 stderr；由 uvicorn/systemd/容器日志采集。
logger.setLevel(logging.INFO)


def configure_shadow_logger() -> logging.Logger:
    """给 Shadow logger 配置独立 handler（幂等）。

    为什么必须独立 handler：
        项目没有 root handler；uvicorn 默认只配置 uvicorn 自己的 logger。
        Shadow logger 只设 INFO 级别、没有 handler 时，INFO 会传播到 root
        然后被 logging.lastResort（仅 WARNING+）丢弃。

    约束：
        - 只动 evidence_gate.shadow，不改 root，不改其他 logger；
        - propagate=False，避免未来 root 配置 handler 时重复输出；
        - 用 marker 判断，重复 import / 重复调用不会重复添加；
        - 输出到 stderr，单行 JSON 由 record_shadow 负责。
    """
    lg = logging.getLogger("evidence_gate.shadow")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    try:
        has_handler = any(
            getattr(handler, "_evidence_gate_shadow_handler", False)
            for handler in lg.handlers
        )
        if not has_handler:
            handler = logging.StreamHandler()  # 默认 stderr
            handler.setLevel(logging.INFO)
            handler.setFormatter(logging.Formatter("%(message)s"))
            setattr(handler, "_evidence_gate_shadow_handler", True)
            lg.addHandler(handler)
    except Exception:
        # 日志配置失败不能影响应用启动/业务；record_shadow 仍会吞掉输出异常。
        pass
    return lg


logger = configure_shadow_logger()

# RAG 与 Agent 共用同一个无状态 Gate 实例。
EVIDENCE_GATE = EvidenceGate()


def stable_hash(value: str, *, prefix: str = "") -> str:
    """短哈希，用于证据/消息 id 等非隐私字段；不可逆，但无密钥。"""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}{digest}" if prefix else digest


def _hmac_key() -> bytes | None:
    """读取 Shadow HMAC 密钥。

    密钥缺失/为空 -> None：
        - 不回退到无盐 SHA256；
        - 不使用默认密钥；
        - 调用方跳过敏感哈希生成，业务不受影响。
    """
    secret = settings.evidence_gate.shadow_hmac_key
    if secret is None:
        return None
    raw = secret.get_secret_value()
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip().encode("utf-8")


def privacy_hash(value: str | None, *, domain: str) -> str | None:
    """HMAC-SHA256 隐私哈希（query / user_id）。

    - 域前缀隔离，query 与 user 同值也不会得到相同哈希；
    - 密钥缺失 -> None（跳过敏感哈希，不回退 SHA256）；
    - 空值/非字符串 -> None。
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    key = _hmac_key()
    if not key:
        return None
    digest = hmac.new(
        key,
        f"{domain}:{value}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]
    return f"{domain[0]}:{digest}"


def privacy_hashes(query: str | None, user_id: int | None) -> dict[str, Any]:
    """生成 query_hash / user_id_hash / hash_key_present。"""
    key = _hmac_key()
    return {
        "query_hash": privacy_hash(query, domain="query"),
        "user_id_hash": (
            privacy_hash(str(user_id), domain="user")
            if user_id is not None and isinstance(user_id, int) and not isinstance(user_id, bool)
            else None
        ),
        "hash_key_present": key is not None,
    }


def record_shadow(
        *,
        path: str,
        request_id: str,
        retrieval_status: RetrievalStatus,
        reason: str,
        decision: EvidenceDecision | None = None,
        sufficiency: str = "error",
        action: str = "error",
        evidence_count: int = 0,
        evidence_ids: tuple[str, ...] = (),
        features: dict[str, Any] | None = None,
        gate_rule: str = "",
        gate_latency_ms: int = 0,
        query: str | None = None,
        user_id: int | None = None,
        hint_sufficiency: str | None = None,
        hint_rule_version: str | None = None,
        answer_type: str | None = None,
        answer_slots: list[dict[str, Any]] | None = None,
        slot_rule_version: str | None = None,
) -> None:
    """写一条 Shadow 日志；任何异常都不外抛。

    阶段23：新增 hint_sufficiency / hint_rule_version。
    - 这两项记录"规则视角"的原始判定（如 unknown），与 Gate 的裁决（sufficiency）分开；
    - 旧日志没有这两个字段，读取方按"缺省即 None"处理即可，向后兼容；
    - 不批量改写历史日志。

    阶段26：新增 answer_type / answer_slots / slot_rule_version。
    - 记录"用户要的答案类型"与"每个槽位在本次证据里的状态"；
    - 同样只增不改，旧日志缺字段按 None 处理。
    """
    if not SHADOW_ENABLED:
        return
    try:
        if decision is not None:
            sufficiency = decision.sufficiency.value
            action = decision.action.value
            evidence_count = decision.features.evidence_count
            evidence_ids = decision.evidence_ids
            features = {
                "top1": decision.features.top1,
                "top2": decision.features.top2,
                "mean": decision.features.mean_score,
                "margin": decision.features.score_margin,
            }
            gate_rule = decision.rule
        payload = {
            "event": "evidence_gate_shadow",
            "request_id": request_id,
            "path": path,
            "retrieval_status": retrieval_status.value,
            "sufficiency": sufficiency,
            "action": action,
            "reason": reason,
            "evidence_count": evidence_count,
            "evidence_ids": list(evidence_ids),
            "features": features or {"top1": None, "top2": None, "mean": None, "margin": None},
            "gate_version": GATE_VERSION,
            "mode": MODE,
            "gate_rule": gate_rule,
            "gate_latency_ms": gate_latency_ms,
            "hint_sufficiency": hint_sufficiency,
            "hint_rule_version": hint_rule_version,
            "answer_type": answer_type,
            "answer_slots": answer_slots or [],
            "slot_rule_version": slot_rule_version,
            **privacy_hashes(query, user_id),
        }
        logger.info(json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        # 日志失败不能影响主业务；这里连日志都不要再打，避免二次失败。
        pass


def build_rag_evidence(outcome: RetrievalOutcome) -> tuple[EvidenceItem, ...]:
    """把已检索/已重排的 Document 转成 EvidenceItem；不重新检索、不改 outcome。"""
    items: list[EvidenceItem] = []
    for doc in outcome.docs:
        meta = doc.metadata or {}
        text = doc.page_content or ""
        filename = str(meta.get("filename") or "")
        page = meta.get("page")
        page_int = page if isinstance(page, int) and page >= 0 else None
        section = "/".join(
            str(meta[key]) for key in ("h1", "h2", "h3") if meta.get(key)
        ) or None
        score = meta.get("rerank_score")
        if score is None:
            score = meta.get("vector_score")
        doc_id = meta.get("document_id")
        chunk_id = meta.get("pk")
        if chunk_id is None:
            chunk_id = meta.get("chunk_index")
        items.append(EvidenceItem(
            evidence_id=stable_hash(
                f"{filename}|{page_int}|{section}|{text}",
                prefix="rag:",
            ),
            text=text,
            score=score if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
            filename=filename or None,
            section=section,
            doc_id=doc_id if isinstance(doc_id, int) and not isinstance(doc_id, bool) else None,
            chunk_id=chunk_id if isinstance(chunk_id, int) and not isinstance(chunk_id, bool) else None,
        ))
    return tuple(items)


def observe_rag_shadow(
        outcome: RetrievalOutcome,
        *,
        user_id: int,
        question: str,
        request_id: str,
        hint: EvidenceHint | None = None,
) -> None:
    """RAG 旁路：只计算 + 记录，不返回 decision、不改任何业务对象。

    request_id 必须由调用方（路由/Service）传入当前请求的追踪 ID；
    本函数**不再自行生成**，避免日志中的 ID 与客户端请求无法关联（G1）。

    hint（阶段21）：由调用方用**本次请求的最终 docs** 生成的 EvidenceHint。
    传入后 Shadow 日志会记录"新规则会怎么判"，便于在 Enforce 关闭时观察规则效果。
    """
    if not SHADOW_ENABLED:
        return
    started = time.perf_counter()
    rid = request_id
    try:
        items = build_rag_evidence(outcome)
        decision = EVIDENCE_GATE.evaluate(outcome.status, items, hint=hint)
        record_shadow(
            path="rag",
            request_id=rid,
            retrieval_status=outcome.status,
            reason=_rag_reason(outcome, items),
            decision=decision,
            gate_latency_ms=_elapsed_ms(started),
            query=question,
            user_id=user_id,
            hint_sufficiency=(hint.sufficiency.value if hint and hint.sufficiency else None),
            hint_rule_version=(hint.rule_version or None) if hint else None,
            answer_type=(hint.answer_type or None) if hint else None,
            answer_slots=_slot_summary(hint),
            slot_rule_version=_slot_rule_version(hint),
        )
    except Exception as exc:
        # Gate/构造异常：记录一条 error 日志，但不影响原流程。
        try:
            record_shadow(
                path="rag",
                request_id=rid,
                retrieval_status=outcome.status,
                reason="shadow_exception",
                sufficiency=EvidenceSufficiency.ERROR.value,
                action=EvidenceAction.ERROR.value,
                evidence_count=0,
                gate_rule="shadow_exception",
                gate_latency_ms=_elapsed_ms(started),
                query=question,
                user_id=user_id,
            )
            logger.debug("EvidenceGate RAG shadow 异常 | type=%s", type(exc).__name__)
        except Exception:
            pass


def _slot_summary(hint: EvidenceHint | None) -> list[dict[str, Any]]:
    """槽位的精简快照：只保留状态与结论，不含证据正文。"""
    if not hint or not getattr(hint, "answer_slots", None):
        return []
    out: list[dict[str, Any]] = []
    for slot in hint.answer_slots:
        try:
            out.append({
                "slot_id": getattr(slot, "slot_id", ""),
                "slot_type": getattr(slot, "slot_type", ""),
                "required": bool(getattr(slot, "required", False)),
                "status": getattr(slot, "status", ""),
                # 🔴 不再记录 extracted_value：它是从用户问题/证据中抽取的
                #    文本片段，属于用户业务内容；日志只保留结构与统计。
                "evidence_ids": list(getattr(slot, "evidence_ids", ()))[:3],
            })
        except Exception:
            continue
    return out


def _slot_rule_version(hint: EvidenceHint | None) -> str | None:
    if not hint or not getattr(hint, "answer_slots", None):
        return None
    return getattr(hint.answer_slots[0], "rule_version", None) or None


def _rag_reason(outcome: RetrievalOutcome, items: tuple[EvidenceItem, ...]) -> str:
    if outcome.status is RetrievalStatus.ERROR:
        return "retrieval_error"
    if outcome.status is RetrievalStatus.NO_DOCS:
        return "no_docs"
    if not items:
        return "no_evidence"
    # 本阶段没有 Judge；有文档也不能假装 sufficient。
    return "no_content_level_judgment"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))
