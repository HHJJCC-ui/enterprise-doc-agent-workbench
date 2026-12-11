"""Agent 非流式问答：SSE 断流时的降级路径（B-02 / T5a 接入幂等）。"""
import asyncio
import contextlib
import logging
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status

from app.agent.graph import run_react_agent
from app.agent.nodes import SERVICE_ERROR_TEXT
from app.agent.output import collect_sources, extract_answer, extract_model
from app.api.dependencies import (
    CurrentUser, get_conversation_repository, get_idempotency_service,
)
from app.repositories.conversation_repository import ConversationRepository
from app.schemas.agent import AgentAnswer, AgentRequest
from app.services import deletion_fence, write_gate
from app.services.conversation_guard import ensure_owned_conversation
from app.services.deletion_fence import DeletionFencedError
from app.services.idempotency_service import ClaimStatus, IdempotencyService
from app.services.task_settlement import settle_task_state
from app.utils.idempotency import (
    IdempotencyKeyError,
    compute_question_hash,
    normalize_idempotency_key,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["Chat"])

# 非流式 Agent 没有事件流可供逐事件检查，用轮询包装执行任务：
# 每 _FENCE_POLL_SECONDS 检查一次删除 fence，触发即取消图执行。
# 不这样做的话，已通过认证的在途请求会在删除期间无限继续写 checkpoint。
_FENCE_POLL_SECONDS = 0.5


class _FencedBeforeStart(DeletionFencedError):
    """写入许可在 Agent **启动之前**就被拒绝。

    🔴 AGT-01 / DEL-01：这条路径下图从未被创建 —— 没有 LLM 调用、没有 Tool
       执行、没有 checkpoint 写入、没有答案。结果是**确定的**（从未执行），
       因此可以安全地按 `fail()` 结算成终态，而不需要 `recovery_required`。

    继承 `DeletionFencedError`，调用方原有的 `except DeletionFencedError`
    分支与 409 语义保持不变。
    """


async def _run_agent_fenced(coro, user_id: int):
    """执行 Agent 协程，全程持有写入许可并轮询删除 fence。

    缺口四：写入许可能力覆盖整个 Agent 执行周期 —— 删除方 close()+drain()
    会等待本许可退出，保证"许可保持到安全退出"，而非仅在入口检查一次。
    触发隔离时取消图执行并抛 DeletionFencedError。

    🔴 AGT-01：区分两种隔离时机 —— 许可在**入口**就被拒绝（Agent 从未启动）
       与执行**中途** fence 触发（图已跑过一部分）。前者抛
       `_FencedBeforeStart`，调用方据此选择 `fail()` 而不是
       `mark_recovery_required()`，避免把"从未执行"误报成"结果不确定"。
    """
    permitted = False
    try:
        async with write_gate.acquire_async(user_id):
            permitted = True
            agent_task = asyncio.create_task(coro)
            try:
                while True:
                    done, _ = await asyncio.wait(
                        {agent_task}, timeout=_FENCE_POLL_SECONDS
                    )
                    if done:
                        return agent_task.result()
                    deletion_fence.ensure_writable(user_id)
            except DeletionFencedError:
                agent_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await agent_task
                raise
    except DeletionFencedError as exc:
        if not permitted:
            # 许可从未取得：协程未被 create_task，更不可能被执行。
            raise _FencedBeforeStart(int(user_id)) from exc
        raise


# 除 CLAIMED（继续执行）与 COMPLETED（回放）外，一律 409。
# 第一版不轮询、不自动接管：让调用方明确重试或新建会话。
_REJECT_DETAIL = {
    ClaimStatus.PROCESSING: "该请求正在执行中，请稍后重试",
    ClaimStatus.THREAD_BUSY: "同一会话已有在途请求，请稍后重试",
    ClaimStatus.CONFLICT: "同一 Idempotency-Key 的请求内容不一致",
    ClaimStatus.FAILED: "该请求已失败，请用新的 Idempotency-Key 重新提问",
    ClaimStatus.RECOVERY_REQUIRED: "结果不确定，该会话已冻结，请新建会话",
    ClaimStatus.THREAD_RECOVERY_REQUIRED: "该会话已冻结，请新建会话",
    ClaimStatus.STALE_OWNER: "执行资格已失效，请新建会话",
}


@router.post("/agent", response_model=AgentAnswer, summary="非流式问答")
async def agent_chat(
        payload: AgentRequest,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
        svc: IdempotencyService = Depends(get_idempotency_service),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AgentAnswer:
    t0 = time.perf_counter()

    # ① 归属校验永远在最前：不合法的 thread_id 不该在幂等表里留下任何行
    await ensure_owned_conversation(
        repo, current_user.id, payload.thread_id, payload.question
    )
    # HIGH-3 删除隔离前置检查：在途请求在删除开始后于此获得明确 409。
    deletion_fence.ensure_writable(current_user.id)

    # ② Header 可选：缺失时服务端生成 UUIDv4，仍完整走幂等链路（不跳过 Service）
    if idempotency_key is None:
        request_id = str(uuid.uuid4())
    else:
        try:
            request_id = normalize_idempotency_key(idempotency_key)
        except IdempotencyKeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

    question_hash = compute_question_hash(payload.question)

    # ③ 申请执行资格：MySQL 是唯一权威
    claim = await svc.claim(
        user_id=current_user.id,
        request_id=request_id,
        thread_id=payload.thread_id,
        question_hash=question_hash,
    )

    # ④ 已完成 → 直接回放历史结果，绝不再跑一次 Agent
    if claim.status == ClaimStatus.COMPLETED:
        replay = claim.replay or {}
        return AgentAnswer(
            question=payload.question,
            answer=replay.get("answer", ""),
            sources=replay.get("sources", []),
            model=replay.get("model", ""),
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            thread_id=payload.thread_id,
            status=(
                "error" if replay.get("answer", "") == SERVICE_ERROR_TEXT else "success"
            ),
        )
    # 5 只在 PROCESSING（同 key 仍在执行）时有限等待。
    # 等完一律回查 MySQL —— Redis 终态不是结果，也不是执行资格。
    if claim.status == ClaimStatus.PROCESSING and svc.coordinator is not None:
        outcome = await svc.coordinator.wait_for_terminal(
            user_id=current_user.id, request_id=request_id
        )
        if outcome in ("completed", "lost", "timeout"):
            claim = await svc.replay(
                user_id=current_user.id, request_id=request_id,
                thread_id=payload.thread_id, question_hash=question_hash,
            )
            if claim.status == ClaimStatus.COMPLETED:
                replay = claim.replay or {}
                return AgentAnswer(
                    question=payload.question,
                    answer=replay.get("answer", ""),
                    sources=replay.get("sources", []),
                    model=replay.get("model", ""),
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    thread_id=payload.thread_id,
                    status=(
                        "error" if replay.get("answer", "") == SERVICE_ERROR_TEXT else "success"
                    ),
                )

    # ⑤ 拿不到执行资格 → 409，不执行 Agent
    if claim.status != ClaimStatus.CLAIMED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_REJECT_DETAIL.get(claim.status, claim.detail or "请求冲突，请稍后重试"),
        )

    # ⑥ 唯一允许执行 Agent 的分支；把 request_id 传给 T4 的消息身份层
    #    缺口二：长任务执行期间持续续租，避免租约过期被 quiesce 误判。
    from app.services.lease_heartbeat import lease_heartbeat
    try:
        async with lease_heartbeat(
            record_id=claim.record_id, owner_id=claim.owner_id, version=claim.version
        ):
            state = await _run_agent_fenced(
                run_react_agent(
                    payload.question, current_user.id, payload.thread_id, request_id,
                    skill_name=getattr(payload, "skill_name", None),
                ),
                current_user.id,
            )
    except DeletionFencedError as exc:
        # 🔴 HIGH-3：用户正在被永久删除。返回明确 409，不吞异常、不伪装成功。
        #
        # 🔴 AGT-01 / DEL-01：这里必须**真正结算**已经 claim 的幂等记录。
        #    旧实现把结算包在 `_settle_permitted` 里，门已关闭时结算被直接丢弃，
        #    记录永久停在 processing → 租约过期后被判 unknown →
        #    quiesce 永久 fail closed，该账号再也删不掉。
        #
        #    方法选择按"是否执行过"区分：
        #      - `_FencedBeforeStart`：许可在入口就被拒，图从未创建，
        #        没有任何外部副作用 → `fail()`（终态、会话释放、不冻结）；
        #      - 执行中途 fence 触发：图已跑过一部分，结果不确定 →
        #        `mark_recovery_required()`（冻结，绝不回 idle）。
        if isinstance(exc, _FencedBeforeStart):
            await settle_task_state(
                svc=svc, method="fail", claim=claim,
                user_id=current_user.id, thread_id=payload.thread_id,
                request_id=request_id, context="agent_fenced_before_start",
                error="deletion_fenced_before_start",
            )
        else:
            await settle_task_state(
                svc=svc, method="mark_recovery_required", claim=claim,
                user_id=current_user.id, thread_id=payload.thread_id,
                request_id=request_id, context="agent_fenced_mid_run",
                reason="deletion_fenced",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该账号正在被删除，本次请求已终止",
        )
    except asyncio.CancelledError:
        # 前端取消 HTTP 请求 ≠ 后端 Agent 已停止：冻结 thread，不释放、不自动接管
        await settle_task_state(
            svc=svc, method="mark_recovery_required", claim=claim,
            user_id=current_user.id, thread_id=payload.thread_id,
            request_id=request_id, context="agent_client_cancelled",
            reason="client_cancelled",
        )
        raise
    except Exception as exc:
        # 明确失败终止 → 释放 thread；只记异常类型，不记 message（可能含上游敏感片段）
        await settle_task_state(
            svc=svc, method="fail", claim=claim,
            user_id=current_user.id, thread_id=payload.thread_id,
            request_id=request_id, context="agent_exception",
            error=type(exc).__name__,
        )
        raise

    messages = state.get("messages", [])
    answer = extract_answer(messages)
    # 系统异常没有可用证据，不能返回 sources
    sources = [] if state.get("service_error") else collect_sources(messages)
    model = extract_model(messages)

    # ⑦ 回填结果。返回 False 说明执行资格已被别的写者改动，
    # 答案已经生成，仍返回给用户，只记告警（不伪造、不吞掉结果）。
    ok = await settle_task_state(
        svc=svc, method="complete", claim=claim,
        user_id=current_user.id, thread_id=payload.thread_id,
        request_id=request_id, context="agent_complete",
        answer=answer, sources=sources, model=model,
    )
    if ok is False:
        logger.warning("幂等结果回填未生效 | request_id=%s", request_id)

    return AgentAnswer(
        question=payload.question,
        answer=answer,
        sources=sources,
        model=model,
        elapsed_ms=int((time.perf_counter() - t0) * 1000),
        thread_id=payload.thread_id,
        status="error" if state.get("service_error") else "success",
    )
