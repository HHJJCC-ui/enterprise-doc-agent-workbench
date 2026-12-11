"""Agent 侧 EvidenceGate Shadow 观察（P0-01 第二阶段）。

只读 state["messages"] 中本轮 ToolMessage，构造证据并记录判定；
不修改 Message/State/路由，不调用 LLM/工具/检索。
"""
from __future__ import annotations

import json
import time
import uuid

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.output import parse_tool_payload, parse_tool_status
from app.rag import evidence_shadow as rag_shadow
from app.rag.evidence_gate import EvidenceAction, EvidenceItem, EvidenceSufficiency
from app.rag.retrieval_status import RetrievalStatus


def observe_agent_shadow(messages: list) -> None:
    """Agent 旁路：只计算 + 记录；任何异常都不外抛。"""
    if not rag_shadow.SHADOW_ENABLED:
        return
    if not messages:
        return

    started = time.perf_counter()
    request_id = _request_id(messages)
    question = _last_human_text(messages)
    try:
        built = build_agent_evidence(messages)
        if built is None:
            return
        retrieval_status, evidence, reason = built
        decision = rag_shadow.EVIDENCE_GATE.evaluate(retrieval_status, evidence)
        rag_shadow.record_shadow(
            path="agent",
            request_id=request_id,
            retrieval_status=retrieval_status,
            reason=reason,
            decision=decision,
            gate_latency_ms=_elapsed_ms(started),
            query=question,
        )
    except Exception as exc:
        try:
            rag_shadow.record_shadow(
                path="agent",
                request_id=request_id,
                retrieval_status=RetrievalStatus.ERROR,
                reason="shadow_exception",
                sufficiency=EvidenceSufficiency.ERROR.value,
                action=EvidenceAction.ERROR.value,
                gate_rule="shadow_exception",
                gate_latency_ms=_elapsed_ms(started),
                query=question,
            )
            rag_shadow.logger.debug(
                "EvidenceGate Agent shadow 异常 | type=%s", type(exc).__name__
            )
        except Exception:
            pass


def build_agent_evidence(
        messages: list,
) -> tuple[RetrievalStatus, tuple[EvidenceItem, ...], str] | None:
    """从本轮 ToolMessage 构造 (retrieval_status, evidence, reason)。

    只取最后一条 AIMessage 之后的 ToolMessage：
        - 历史 AIMessage 绝不作为证据；
        - 上一轮 ToolMessage 也不属于本轮。
    无法可靠解析时返回空 evidence，不构造虚假证据。
    """
    tool_messages = _tool_messages_since_last_ai(messages)
    if not tool_messages:
        return None

    infos = [(msg, parse_tool_status(msg.content or "")) for msg in tool_messages]

    # 1) 系统异常 / 不可解析：按 error 处理，reason 区分
    for _, info in infos:
        if info.get("error_kind") == "system_error":
            return RetrievalStatus.ERROR, (), "tool_system_error"
    for _, info in infos:
        if info.get("error_kind") == "malformed_tool_payload":
            return RetrievalStatus.ERROR, (), "unparsed_tool_payload"

    # 2) 全部 no_docs
    if infos and all(info.get("status") == "no_docs" for _, info in infos):
        return RetrievalStatus.NO_DOCS, (), "no_docs"

    # 3) 成功结果：只从真实结构化字段构造证据
    evidence: list[EvidenceItem] = []
    for msg, info in infos:
        if info.get("status") == "success":
            evidence.extend(_evidence_from_tool_message(msg))

    if evidence:
        return RetrievalStatus.SUCCESS, tuple(evidence), "no_content_level_judgment"

    # 4) 成功但解析不出证据 / not_found / invalid_request
    kinds = {info.get("error_kind") for _, info in infos}
    if "not_found" in kinds:
        return RetrievalStatus.SUCCESS, (), "tool_not_found"
    if "invalid_request" in kinds:
        return RetrievalStatus.SUCCESS, (), "tool_invalid_request"
    return RetrievalStatus.SUCCESS, (), "unparsed_tool_payload"


def _evidence_from_tool_message(msg: ToolMessage) -> list[EvidenceItem]:
    raw = msg.content or ""
    name = getattr(msg, "name", "") or ""
    tool_call_id = getattr(msg, "tool_call_id", None)

    if name == "get_document":
        try:
            body = json.loads(raw)
        except (TypeError, ValueError):
            return []
        document = body.get("document") if isinstance(body, dict) else None
        if not isinstance(document, dict):
            return []
        content = document.get("content") or ""
        if not content:
            return []
        doc_id = document.get("id")
        return [EvidenceItem(
            evidence_id=rag_shadow.stable_hash(
                f"{tool_call_id}|get_document|{doc_id}|{content}",
                prefix="agent:",
            ),
            text=str(content),
            score=None,
            filename=str(document.get("title") or "") or None,
            doc_id=doc_id if isinstance(doc_id, int) and not isinstance(doc_id, bool) else None,
            tool_call_id=tool_call_id,
        )]

    # search_documents 或未知工具：只认 parse_tool_payload 的 results
    parsed = parse_tool_payload(raw)
    items: list[EvidenceItem] = []
    for index, source in enumerate(parsed.get("sources") or []):
        if not isinstance(source, dict):
            continue
        filename = str(source.get("filename") or "")
        page = source.get("page")
        section = source.get("section")
        preview = str(source.get("preview") or "")
        score = source.get("rerank_score")
        if score is None:
            score = source.get("vector_score")
        items.append(EvidenceItem(
            evidence_id=rag_shadow.stable_hash(
                f"{tool_call_id}|{name or 'tool'}|{index}|{filename}|{page}|{section}|{preview}",
                prefix="agent:",
            ),
            text=preview,
            score=score if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
            filename=filename or None,
            section=str(section) if section else None,
            tool_call_id=tool_call_id,
        ))
    return items


def _tool_messages_since_last_ai(messages: list) -> list[ToolMessage]:
    out: list[ToolMessage] = []
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            break
        if isinstance(msg, ToolMessage):
            out.append(msg)
    out.reverse()
    return out


def _request_id(messages: list) -> str:
    human = _last_human(messages)
    message_id = getattr(human, "id", None) if human is not None else None
    return str(message_id) if message_id else uuid.uuid4().hex[:16]


def _last_human_text(messages: list) -> str:
    human = _last_human(messages)
    return str(getattr(human, "content", "") or "") if human is not None else ""


def _last_human(messages: list) -> HumanMessage | None:
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            return msg
    return None


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))
