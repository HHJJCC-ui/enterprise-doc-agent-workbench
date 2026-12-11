import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, ToolMessage
from app.api.dependencies import (
    CurrentUser,
    get_conversation_repository,
    get_idempotency_service,
)
from app.repositories.conversation_repository import ConversationRepository
from app.agent.graph import _checkpointer_ctx, build_react_graph
from app.agent.messages import build_initial_messages
from app.schemas.stream import StreamRequest
from app.core.config import settings

from app.agent.output import (
    dedupe_sources,
    parse_tool_payload as _parse_tool_payload,
    parse_tool_status as _parse_tool_status,
)
from app.agent.nodes import SERVICE_ERROR_TEXT
from app.agent.pending import pending_public_payload, read_pending_confirmation
from app.agent.turn_context import prepare_turn
from app.schemas.stream import ConfirmRequest
from app.services.idempotency_service import CONFIRM_SECONDS
from langgraph.types import Command
from app.services import deletion_fence, write_gate
from app.services.user_activity import UserInactiveError, ensure_user_active
from app.services.conversation_guard import ensure_owned_conversation
from app.services.deletion_fence import DeletionFencedError
from app.services.idempotency_service import ClaimResult, ClaimStatus, IdempotencyService
from app.services.task_settlement import settle_task_state
from app.utils.idempotency import (
    IdempotencyKeyError,
    compute_question_hash,
    normalize_idempotency_key,
)

# 创建一个日志记录器
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])

# 与 routes/agent.py 的 _REJECT_DETAIL 逐字一致；T8 再统一抽公共模块。
_REJECT_DETAIL = {
    ClaimStatus.PROCESSING: "该请求正在执行中，请稍后重试",
    ClaimStatus.THREAD_BUSY: "同一会话已有在途请求，请稍后重试",
    ClaimStatus.CONFLICT: "同一 Idempotency-Key 的请求内容不一致",
    ClaimStatus.FAILED: "该请求已失败，请用新的 Idempotency-Key 重新提问",
    ClaimStatus.RECOVERY_REQUIRED: "结果不确定，该会话已冻结，请新建会话",
    ClaimStatus.THREAD_RECOVERY_REQUIRED: "该会话已冻结，请新建会话",
    ClaimStatus.STALE_OWNER: "执行资格已失效，请新建会话",
    ClaimStatus.AWAITING_CONFIRMATION: "该请求正在等待用户确认工具调用",
    ClaimStatus.CANCELLED: "该请求已被取消",
}

# 确认接口的冲突提示。与上面的 _REJECT_DETAIL 分开：
# 那边的语义是"不能开始执行"，这边是"确认没成功"。
_CONFIRM_REJECT = {
    ClaimStatus.CONFLICT: "确认对应的请求不存在，或不属于当前用户/会话",
    ClaimStatus.THREAD_BUSY: "该确认已被处理，请勿重复提交",
    ClaimStatus.AWAITING_CONFIRMATION: "该请求仍在等待确认",
    ClaimStatus.CANCELLED: "该请求已被取消",
    ClaimStatus.FAILED: "确认已超时或请求已失败，请重新提问",
    ClaimStatus.RECOVERY_REQUIRED: "该会话已冻结，请新建会话",
}

# 暂停时回给前端的提示。它**不是**模型的回答，只是一个 UI 提示。
CONFIRM_NOTICE = "该操作需要你确认后才能执行。请在确认卡片中批准或拒绝，确认后我会继续。"

# 流式响应头
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def sse(event: str, data: dict):
    """将事件名称和事件数据转换为标准 SSE 格式。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# AGT-05：心跳周期（秒）。可配置，默认 15s；必须小于网关 idle timeout。
SSE_HEARTBEAT_SECONDS = settings.stream.heartbeat_seconds


def sse_comment(text: str = "ping") -> str:
    """SSE 注释帧。

    🔴 SSE 规范：以 ':' 开头的行是注释，浏览器 / 前端 parser **不会**把它
       当成 message 事件，也不进入 event/data 结构。因此它既能保活连接，
       又不会污染业务事件、不会制造虚假回答内容。
    """
    return f": {text}\n\n"


async def _with_heartbeat(source, interval: float | None = None):
    """在业务事件之间插入 SSE 心跳（AGT-05）。

    🔴 为什么需要独立协程：单次 LLM 调用可能长达约 180 秒没有任何字节，
       网关 / 代理的 idle timeout 会断开连接。业务生成器在 await LLM 时
       无法自己发心跳，只能由旁路线程按固定间隔补 comment 帧。

    🔴 为什么用队列而不是 timeout 包住 __anext__：包装 __anext__ 会在超时时
       取消并**丢失**一次取事件的操作，可能吞掉正在生成的 token。
       这里用生产者协程把业务事件放进队列，消费者超时只补心跳，
       事件本身永远不丢、顺序不变。

    🔴 清理：无论正常结束、业务异常还是客户端断开，finally 都会取消生产协程，
       让下游生成器的 finally / except CancelledError 正常执行（结算、释放 permit）。
    """
    interval = SSE_HEARTBEAT_SECONDS if interval is None else interval
    queue: asyncio.Queue = asyncio.Queue()
    _END = object()

    async def _pump() -> None:
        try:
            async for item in source:
                queue.put_nowait((False, item))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 交给消费端重新抛出
            queue.put_nowait((True, exc))
        finally:
            queue.put_nowait((False, _END))

    task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                is_error, payload = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                # 没有业务事件 → 补一个注释帧保活，不改变任何业务结构。
                yield sse_comment()
                continue
            if payload is _END:
                return
            if is_error:
                raise payload
            yield payload
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# 统一SSE响应头
def _stream(generator):
    """统一 SSE 响应头 + 心跳，避免三条返回路径各写一份。"""
    return StreamingResponse(
        _with_heartbeat(generator),  # 事件流生成器（带心跳）
        media_type="text/event-stream",  # SSE 响应类型
        headers=_SSE_HEADERS,  # 流式响应头
    )


# 对已经完成的请求进行处理，生成事件流响应
async def _replay_events(replay: dict):
    """已完成请求的回放：只发真实存过的结果帧，不伪造 stage / tool。"""
    # 开始时间
    start_time = time.perf_counter()
    # 从回放中提取事件
    answer = replay.get("answer", "")
    payload = {
        "answer": answer,
        "sources": replay.get("sources", []),
        "model": replay.get("model", ""),
    }
    # 只在服务异常时追加 status，保持成功回放的既有契约逐字不变
    if answer == SERVICE_ERROR_TEXT:
        payload["status"] = "error"
    yield sse("answer", payload)
    # 总耗时,单位毫秒
    yield sse("done", {"elapsed_ms": int((time.perf_counter() - start_time) * 1000)})


async def _events(
        question: str,
        user_id: int,
        thread_id: str,
        request_id: str | None = None,
        svc: IdempotencyService | None = None,
        claim: ClaimResult | None = None,
        skill_name: str | None = None,
):
    """生成事件流（缺口四：全程持有写入许可，保证安全退出）。

    svc / claim 同时为 None 时是「纯生成模式」：不读写幂等状态，
    仅供 T4 的旧测试直接调用。路由永远同时传这两个参数。
    """
    from app.services.lease_heartbeat import lease_heartbeat
    permitted = False
    try:
        async with write_gate.acquire_async(user_id):
            permitted = True
            async with lease_heartbeat(
                record_id=getattr(claim, "record_id", None) if claim else None,
                owner_id=getattr(claim, "owner_id", None) if claim else None,
                version=getattr(claim, "version", None) if claim else None,
            ):
                async for event in _events_impl(
                    question, user_id, thread_id, request_id, svc, claim, skill_name
                ):
                    yield event
    except DeletionFencedError:
        # 🔴 缺口四：许可申请被拒（删除已开始）时，响应头已经发出 200，
        #    不能再改成 409。必须给出明确的 error 帧并结束，不能断流让
        #    客户端把"连接中断"误当成网络故障。
        #
        # 🔴 AGT-01：许可在**入口**就被拒绝 → `_events_impl` 从未被进入，
        #    图从未创建，没有 LLM / Tool / checkpoint 写入。结果是确定的，
        #    因此必须把已 claim 的幂等记录结算成 `failed` 终态。
        #    旧实现这里完全不做结算，记录永久停在 processing →
        #    租约过期后被判 unknown → quiesce 永久 fail closed。
        #    `permitted` 为 False 才走这条路径；已获许可后由
        #    `_events_impl` 自己的 except 分支按原有语义结算。
        if not permitted and svc is not None and claim is not None and request_id:
            await settle_task_state(
                svc=svc, method="fail", claim=claim,
                user_id=user_id, thread_id=thread_id, request_id=request_id,
                context="sse_fenced_before_start",
                error="deletion_fenced_before_start",
            )
        logger.info("SSE 写入许可被拒（账号删除中）| user_id=%s", user_id)
        yield sse("error", {"message": "该账号正在被删除，本次请求已终止"})
        yield sse("done", {"elapsed_ms": 0, "fenced": True})


async def _events_impl(
        question: str,
        user_id: int,
        thread_id: str,
        request_id: str | None = None,
        svc: IdempotencyService | None = None,
        claim: ClaimResult | None = None,
        skill_name: str | None = None,
):
    """生成事件流的实际实现。"""
    # 记录开始时间
    start_time = time.perf_counter()
    # 初始化一个空列表，用于存储工具调用的原始字符串
    raw_sources = []
    # 初始化最终结果字典
    # 包含回答、来源、模型名称、状态
    final = {"answer": "", "sources": [], "model": "", "status": "success"}
    # 创建一个变量。用于判断是否开启了幂等性
    guarded = svc is not None and claim is not None
    # 构建初始消息列表
    messages = build_initial_messages(question, request_id)
    # 本轮上下文：选中的 Skill + MCP 工具（失败降级为空，不抛）
    # 🔴 传 request_id：允许 MCP 工具在需要确认时调用 interrupt 暂停图
    skill_block, mcp_tools = await prepare_turn(skill_name, request_id, user_id=user_id)

    # 创建一个辅助函数，在 Agent 执行结束后，统一处理幂等请求的收尾工作，将执行结果回写到数据库，并通过 Service 完成执行权释放。
    async def _settle(method: str, **kwargs):
        """回写幂等终态。回写失败只记日志，绝不用它掩盖原异常。"""
        # 如果没有开启幂等性，直接返回
        if not guarded:
            return
        # 动态调用Service的方法
        try:
            # 返回 True/False：暂停路径需要知道 pause_for_confirmation 是否 CAS 成功
            return await getattr(svc, method)(
                record_id=claim.record_id,
                owner_id=claim.owner_id,
                version=claim.version,
                user_id=user_id,
                thread_id=thread_id,
                request_id=request_id,
                **kwargs,
            )
        except Exception as cleanup_exc:
            # 记录回写失败的日志
            logger.warning("幂等状态回写失败 | method=%s type=%s",
                           method, type(cleanup_exc).__name__)

    try:
        # 创建一个异步上下文管理器
        async with _checkpointer_ctx() as saver:
            # 创建一个 React 图
            graph = build_react_graph(user_id, checkpointer=saver, extra_tools=mcp_tools)
            yield sse("stage", {"name": "thinking", "label": "正在理解问题…"})
            # 异步调用图
            async for ev in graph.astream(
                    {
                        "messages": messages,
                        "tool_rounds": 0,
                        # 每轮重置；避免上一轮服务异常污染本轮
                        "service_error": False,
                        # 本轮选中的 Skill 上下文（只影响本次 LLM 调用，不写回 checkpoint）
                        "skill_block": skill_block,
                    },
                    {"configurable": {"thread_id": thread_id}},
                    stream_mode="updates"
            ):
                # 🔴 HIGH-3 删除隔离：本请求可能是在用户被发起永久删除**之前**
                #    已通过认证的在途长请求。每个图事件（=每个 superstep 产出）
                #    都重新检查删除 fence；触发即中止整个 astream，
                #    后续 superstep 不再执行，checkpointer 不会再写新 checkpoint。
                #    不能只在请求开始时验证一次然后让长任务无限继续。
                deletion_fence.ensure_writable(user_id)
                for node, payload in ev.items():
                    # 🔴 interrupt 的 update 值是 Interrupt **元组**，不是 dict。
                    #    不加这个判断，暂停时会抛 AttributeError，
                    #    被外层 except 吞成"生成失败"，用户永远看不到确认卡片。
                    if not isinstance(payload, dict):
                        continue
                    for msg in payload.get("messages", []):
                        if isinstance(msg, AIMessage):
                            if getattr(msg, "tool_calls", None):
                                # 决定是否需要解析工具调用
                                yield sse("stage", {"name": "retrieving", "label": "正在检索信息....",
                                                    "calls": len(msg.tool_calls)})
                            elif msg.content:
                                final["answer"] = msg.content
                                final["sources"] = dedupe_sources(raw_sources)
                                final["model"] = (
                                        getattr(msg, "response_metadata", None) or {}
                                ).get("model_name", "")
                                # service_error 节点的固定话术：不再伪造「正在生成」
                                if payload.get("service_error"):
                                    final["status"] = "error"
                                    # 系统异常没有可用证据，不能带 sources
                                    final["sources"] = []
                                    yield sse("answer", dict(final))
                                else:
                                    final["status"] = "success"
                                    yield sse("stage", {"name": "generating", "label": "正在生成回答...."})
                                    yield sse("answer", dict(final))

                        elif isinstance(msg, ToolMessage):
                            # 解析工具调用的原始字符串
                            parsed = _parse_tool_payload(msg.content or "")
                            status_info = _parse_tool_status(msg.content or "")
                            raw_sources.extend(parsed["sources"])
                            yield sse("tool", {
                                "name": getattr(msg, "name", "") or "tool",
                                "count": parsed["count"],
                                "filenames": parsed["filenames"],
                                # 显式状态：UI 不再把 error 显示成「命中 0 条」
                                "ok": status_info["ok"],
                                "status": status_info["status"],
                                "error_kind": status_info.get("error_kind"),
                                "error_code": status_info.get("error_code"),
                                "message": (
                                    status_info.get("message") if not status_info["ok"] else ""
                                ),
                            })
            # ---- 暂停检测：图是不是停在"等待用户确认"上？ ----
            # 必须放在 astream 结束之后、settle("complete") 之前：
            # 暂停不是完成，绝不能把提示文案当成答案写进幂等记录。
            pending = await read_pending_confirmation(graph, thread_id)
            if pending is not None:
                paused = await _settle("pause_for_confirmation")
                if not paused:
                    # CAS 失败：状态已经被别人改了（例如刚好超时被清理）。
                    # 不发 confirm，让前端看到明确的失败，而不是一个无法确认的卡片。
                    await _settle("fail", error="confirmation_pause_conflict")
                    yield sse("error", {"message": "该请求状态已变化，请重新提问"})
                    return

                expires_at = (
                    datetime.now() + timedelta(seconds=CONFIRM_SECONDS)
                ).isoformat(timespec="seconds")
                yield sse("confirm", pending_public_payload(
                    pending, thread_id=thread_id, request_id=request_id or "",
                    expires_at=expires_at,
                ))
                # 🔴 仍然发一个 answer 帧：前端 streamChat 以"有没有有效 answer 帧"
                #    判断本轮成败，没有它会走降级重试（而此刻记录是 awaiting_confirmation，
                #    降级只会拿到 409）。这条文案是**服务端提示**，不是模型回答，
                #    所以用 status=confirmation_required 与正常回答区分。
                final["answer"] = CONFIRM_NOTICE
                final["sources"] = []
                final["model"] = ""
                final["status"] = "confirmation_required"
                yield sse("answer", dict(final))
                yield sse("done", {
                    "elapsed_ms": int((time.perf_counter() - start_time) * 1000),
                    "confirmation_required": True,
                })
                return

        # 先回填、再发 done：看到 done 时记录必然已是 completed。
        # checkpointer 已退出 → checkpoint（事实）落定 → MySQL 回填结果。
        await _settle("complete", answer=final["answer"],
                      sources=final["sources"], model=final["model"])
        yield sse("done", {"elapsed_ms": int((time.perf_counter() - start_time) * 1000)})
    except asyncio.CancelledError:
        # ASGI 断连：实测 generator 收到 CancelledError，分支内 await 可执行
        await _settle("mark_recovery_required", reason="client_cancelled")
        raise
    except GeneratorExit:
        # 流被关闭：实测收到 GeneratorExit，分支内 await 可执行
        await _settle("mark_recovery_required", reason="generator_closed")
        raise
    except DeletionFencedError:
        # 🔴 HIGH-3：用户正在被永久删除。明确终止并结算失败，
        #    不伪造成功；错误信息不含内部路径 / SQL。
        await _settle("fail", error=type(DeletionFencedError).__name__.lower())
        logger.info("SSE 流因账号删除隔离中止 | user_id=%s", user_id)
        yield sse("error", {"message": "该账号正在被删除，本次请求已终止"})
    except Exception as exc:
        # 明确失败终止 → 释放 thread；只记异常类型，不记 message
        await _settle("fail", error=type(exc).__name__)
        logger.warning("SSE 流失败 | type=%s", type(exc).__name__)
        yield sse("error", {"message": "生成失败，请稍后重试"})


async def _cancelled_events() -> "AsyncIterator[str]":
    """用户拒绝：不恢复图，直接给一句结论。

    为什么不去 resume 一次再让模型说"已取消"：
        resume=False 会让工具返回"被拒绝"，模型可能据此继续推理甚至换一个工具再试。
        拒绝的语义是"到此为止"，服务端直接终止更明确，也少一次 LLM 调用。
    """
    yield sse("answer", {
        "answer": "已取消该工具调用。你可以继续提问。",
        "sources": [],
        "model": "",
        "status": "cancelled",
    })
    yield sse("done", {"elapsed_ms": 0, "cancelled": True})


async def _resume_events(*, claim, request_id: str, thread_id: str, user_id: int, svc,
                         approved: bool = True):
    """确认后的恢复流（缺口四：全程持有写入许可）。"""
    from app.services.lease_heartbeat import lease_heartbeat
    permitted = False
    try:
        async with write_gate.acquire_async(user_id):
            permitted = True
            async with lease_heartbeat(
                record_id=getattr(claim, "record_id", None),
                owner_id=getattr(claim, "owner_id", None),
                version=getattr(claim, "version", None),
            ):
                async for event in _resume_events_impl(
                    claim=claim, request_id=request_id, thread_id=thread_id,
                    user_id=user_id, svc=svc, approved=approved,
                ):
                    yield event
    except DeletionFencedError:
        # 与 _events 相同：许可被拒时给明确 error 帧，不断流。
        #
        # 🔴 AGT-01：许可在**入口**就被拒绝 → `_resume_events_impl` 从未被进入，
        #    图从未恢复执行，没有新的 LLM / Tool / checkpoint 写入。
        #    必须结算已经 claim_resume 成功的记录，否则它永久停在 processing。
        #
        #    方法选择与 _events 不同：这里用 `mark_recovery_required()` 而不是
        #    `fail()`。暂停时 checkpoint 里已经写下了一条
        #    `AIMessage(tool_calls=[...])` 且**没有对应的 ToolMessage**；
        #    若用 `fail()` 把会话放回 idle，下一轮把这条历史发给模型会直接 400
        #    （见 IdempotencyService.cancel_after_resume 的说明）。
        #    冻结会话可避免这个悬挂调用被再次使用。
        if not permitted and svc is not None and claim is not None and request_id:
            await settle_task_state(
                svc=svc, method="mark_recovery_required", claim=claim,
                user_id=user_id, thread_id=thread_id, request_id=request_id,
                context="sse_resume_fenced_before_start",
                reason="deletion_fenced_before_resume",
            )
        logger.info("确认恢复流写入许可被拒（账号删除中）| user_id=%s", user_id)
        yield sse("error", {"message": "该账号正在被删除，本次请求已终止"})
        yield sse("done", {"elapsed_ms": 0, "fenced": True})


async def _resume_events_impl(*, claim, request_id: str, thread_id: str, user_id: int, svc,
                              approved: bool = True):
    """确认后恢复流的实际实现。

    🔴 与 _events 的差别只有一处：输入是 `Command(resume=True)` 而不是新消息。
       其余事件映射保持一致，前端不需要区分两条路径。
    """
    start_time = time.perf_counter()
    final = {"answer": "", "sources": [], "model": "", "status": "success"}
    raw_sources: list = []
    config = {"configurable": {"thread_id": thread_id}}

    async def _settle(method: str, **kwargs):
        try:
            return await getattr(svc, method)(
                record_id=claim.record_id, owner_id=claim.owner_id,
                version=claim.version, user_id=user_id,
                thread_id=thread_id, request_id=request_id, **kwargs,
            )
        except Exception as cleanup_exc:  # noqa: BLE001 - 回写失败不掩盖原异常
            logger.warning("确认恢复后回写失败 | method=%s type=%s",
                           method, type(cleanup_exc).__name__)
            return None

    try:
        async with _checkpointer_ctx() as saver:
            # 🔴 必须用同一个 request_id 重建工具：工具恢复时要能再次 interrupt
            _, mcp_tools = await prepare_turn(None, request_id, user_id=user_id)
            graph = build_react_graph(user_id, checkpointer=saver, extra_tools=mcp_tools)

            yield sse("stage", {"name": "thinking", "label": "正在恢复执行…"})
            async for ev in graph.astream(
                    Command(resume=approved), config, stream_mode="updates"):
                # HIGH-3 删除隔离：与 _events 相同，每个图事件重新检查 fence。
                deletion_fence.ensure_writable(user_id)
                for node, payload in ev.items():
                    # 同 _events：interrupt 的 update 值是元组，跳过
                    if not isinstance(payload, dict):
                        continue
                    for msg in payload.get("messages", []):
                        if isinstance(msg, AIMessage):
                            if getattr(msg, "tool_calls", None):
                                yield sse("stage", {
                                    "name": "retrieving",
                                    "label": "正在检索信息....",
                                    "calls": len(msg.tool_calls),
                                })
                            elif msg.content:
                                final["answer"] = msg.content
                                final["sources"] = dedupe_sources(raw_sources)
                                final["model"] = (
                                    getattr(msg, "response_metadata", None) or {}
                                ).get("model_name", "")
                                yield sse("answer", dict(final))
                        elif isinstance(msg, ToolMessage):
                            parsed = _parse_tool_payload(msg.content or "")
                            status_info = _parse_tool_status(msg.content or "")
                            raw_sources.extend(parsed["sources"])
                            yield sse("tool", {
                                "name": getattr(msg, "name", "") or "tool",
                                "count": parsed["count"],
                                "filenames": parsed["filenames"],
                                "ok": status_info["ok"],
                                "status": status_info["status"],
                                "error_kind": status_info.get("error_kind"),
                                "error_code": status_info.get("error_code"),
                                "message": (
                                    status_info.get("message") if not status_info["ok"] else ""
                                ),
                            })

        if not final["answer"]:
            if approved:
                # 恢复跑完却没有正文：不能当成功，否则幂等记录会存一个空答案
                await _settle("fail", error="empty_answer_after_resume")
                yield sse("error", {"message": "恢复执行未产生回答，请重新提问"})
                return
            # 拒绝路径允许没有正文（模型可能只说了一个空串），给一句固定话术
            final["answer"] = "已取消该工具调用。你可以继续提问。"
            final["status"] = "cancelled"

        if approved:
            await _settle("complete", answer=final["answer"],
                          sources=final["sources"], model=final["model"])
        else:
            # 🔴 拒绝也要结算，但状态是 cancelled：
            #    这一轮确实"跑完"了（历史已闭合），但用户的选择是不执行。
            await _settle("cancel_after_resume", answer=final["answer"],
                          sources=final["sources"], model=final["model"])
        yield sse("done", {"elapsed_ms": int((time.perf_counter() - start_time) * 1000)})
    except asyncio.CancelledError:
        await _settle("mark_recovery_required", reason="client_cancelled")
        raise
    except GeneratorExit:
        await _settle("mark_recovery_required", reason="generator_closed")
        raise
    except DeletionFencedError:
        await _settle("fail", error="deletionfencederror")
        logger.info("确认恢复流因账号删除隔离中止 | user_id=%s", user_id)
        yield sse("error", {"message": "该账号正在被删除，本次请求已终止"})
    except Exception as exc:
        await _settle("fail", error=type(exc).__name__)
        logger.warning("确认恢复失败 | type=%s", type(exc).__name__)
        yield sse("error", {"message": "恢复执行失败，请重新提问"})


@router.post("/stream", summary="SSE 流式 Agent 问答")
async def chat_stream(
        payload: StreamRequest,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
        svc: IdempotencyService = Depends(get_idempotency_service),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")
):
    # 校验当前用户是否拥有指定会话，并根据需要更新会话信息
    await ensure_owned_conversation(
        repo, current_user.id, payload.thread_id, payload.question
    )
    # HIGH-3 删除隔离前置检查：在途请求在删除开始后于此获得明确 409，
    # 而不是先领取执行资格再被事件循环中止。
    deletion_fence.ensure_writable(current_user.id)
    # 检查是否有Idempotency-Key
    if idempotency_key is None:
        request_id = str(uuid.uuid4())
    else:
        try:
            # 如果idempotency_key存在则先校验并规范化
            request_id = normalize_idempotency_key(idempotency_key)
        except IdempotencyKeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
    # 获取执行权
    claim = await svc.claim(
        user_id=current_user.id,
        request_id=request_id,
        thread_id=payload.thread_id,
        question_hash=compute_question_hash(payload.question),
    )
    # 如果请求已经完成，直接返回结果
    if claim.status == ClaimStatus.COMPLETED:
        # 调用流式函数和传入replay事件流再传入业务层的回放函数
        return _stream(_replay_events(claim.replay or {}))

    # 与 agent.py 同一套等待 / 回查规则，SSE 回放只发 answer + done。
    if claim.status == ClaimStatus.PROCESSING and svc.coordinator is not None:
        outcome = await svc.coordinator.wait_for_terminal(
            user_id=current_user.id, request_id=request_id
        )
        if outcome in ("completed", "lost", "timeout"):
            claim = await svc.replay(
                user_id=current_user.id, request_id=request_id,
                thread_id=payload.thread_id,
                question_hash=compute_question_hash(payload.question),
            )
            if claim.status == ClaimStatus.COMPLETED:
                return _stream(_replay_events(claim.replay or {}))

    # 拿不到执行资格 → 409（此时仍是普通 JSON 错误响应）
    if claim.status != ClaimStatus.CLAIMED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_REJECT_DETAIL.get(claim.status, claim.detail or "请求冲突，请稍后重试"),
        )
    # 唯一允许执行 Agent 的分支；把 request_id 真正传给 T4 的消息身份层
    return _stream(
        _events(
            payload.question, current_user.id, payload.thread_id,
            request_id=request_id, svc=svc, claim=claim,
            skill_name=getattr(payload, "skill_name", None),
        )
    )


def _current_definition_fingerprint(mcp_tools, pending: dict) -> str | None:
    """从本轮重新构建的 MCP 工具里，取出 `pending` 那个工具的**当前**定义指纹。

    🔴 MCP-03：`prepare_turn` 会重新 `tools/list`，所以 `mcp_tools` 反映的是
       Server **现在**返回的定义；`pending` 里存的是**暂停那一刻**的指纹。
       两者不一致 = 定义漂移，必须重新确认。

    🔴 找不到该工具（已被禁用 / 重新注册后换了名字）时返回 None，
       调用方据此**不**误判 —— 工具已不在图里，恢复执行时不会真的调到它。
       只有"工具还在、但定义变了"才需要拦。
    """
    qualified = str(pending.get("qualified_name") or "")
    if not qualified:
        return None
    for tool in mcp_tools or []:
        meta = getattr(tool, "metadata", None) or {}
        if meta.get("qualified_name") == qualified:
            value = str(meta.get("definition_fingerprint") or "")
            return value or None
    return None


@router.post("/confirm", summary="确认或拒绝待执行的 MCP 工具调用")
async def chat_confirm(
        payload: ConfirmRequest,
        current_user: CurrentUser,
        svc: IdempotencyService = Depends(get_idempotency_service),
):
    """确认 / 拒绝一次被安全策略拦下、等待用户确认的工具调用。

    🔴 安全边界（缺一不可）：
        1. user_id 只来自认证上下文，前端传什么都不看；
        2. 只认 request_id + thread_id，**不接受 tool_name 作为执行依据** ——
           要执行什么由服务端从 checkpoint 里读，前端改不了；
        3. 批准必须经过 claim_resume 的 CAS，重复/并发只有一个能成功；
        4. 拒绝走 cancel_pending，请求进 cancelled 终态，不执行、不算完成。
    """
    user_id = current_user.id

    # 🔴 AGT-03 / AUTH-06：校验 thread_id 归属。
    #    `/chat/stream` 走 `ensure_owned_conversation`，本端点原先**完全没有**归属校验：
    #    攻击者可用他人 thread_id 读到 checkpoint 里的挂起状态，
    #    并通过 409 文案差异探测「该会话是否有等待确认的工具调用」。
    #    thread_id 由服务端生成、恒以 `u{owner_id}:` 开头，
    #    前缀校验即可阻断跨用户探测，且不要求 conversations 表存在对应行
    #    （确认流程可能先于会话落库）。
    if not str(payload.thread_id or "").startswith(f"u{user_id}:"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"thread_id 必须以 u{user_id}: 开头",
        )

    # 🔴 AGT-04：恢复入口同样必须确认用户当前有效。
    #    挂起的确认可能在用户被停用之后才到达；工具对象与 checkpoint 都还在，
    #    但用户已无权继续执行。校验在**读取 checkpoint / 恢复图之前**完成。
    try:
        await ensure_user_active(user_id)
    except UserInactiveError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号当前不可执行该操作",
        )

    # HIGH-3 删除隔离前置检查（确认恢复会继续写 checkpoint，必须拦住）
    deletion_fence.ensure_writable(user_id)

    # ---- 先只读验证：批准和拒绝都要确认"确实有一个挂起的调用" ----
    # 顺序很重要：验证失败时**不能**改任何状态，用户还有机会重试。
    async with _checkpointer_ctx() as saver:
        _, mcp_tools = await prepare_turn(None, payload.request_id, user_id=user_id)
        graph = build_react_graph(user_id, checkpointer=saver, extra_tools=mcp_tools)
        pending = await read_pending_confirmation(graph, payload.thread_id)
    # ---- 拒绝且已经找不到挂起任务：只清理状态，没有图可恢复 ----
    # 这种情况通常是确认超时后被 claim() 清理掉了，checkpoint 里的挂起也失效了。
    if not payload.approved and pending is None:
        cancelled = await svc.cancel_pending(
            user_id=user_id, request_id=payload.request_id,
            thread_id=payload.thread_id, reason="用户拒绝",
        )
        if not cancelled:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="确认已失效或已被处理（可能已超时、已取消或不属于当前会话）",
            )
        return _stream(_cancelled_events())

    if pending is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="找不到等待确认的工具调用（可能已超时、已处理，或 thread 不匹配）",
        )
    expected_hash = str(pending.get("arguments_hash") or "")
    if payload.arguments_hash and payload.arguments_hash != expected_hash:
        # 确认后偷换参数：拒绝，且不改状态
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="待确认的工具参数与本次确认不一致",
        )

    # 🔴 MCP-03：工具**定义**指纹校验（批准路径）。
    #   `prepare_turn` 会重新 `tools/list` **并重新读取** `MCP_TOOL_DESCRIPTIONS`，
    #   所以这里拿到的 `mcp_tools` 是**当前**有效定义；`pending` 里存的是
    #   **暂停那一刻**的指纹。两者不一致 = 定义漂移，必须重新确认。
    #
    #   🔴 指纹覆盖：Server / Tool / 最终模型可见 Description /
    #      最终模型可见 Schema / 执行侧完整 Schema。
    #      因此**只改管理员审核描述**（Server 与 Schema 都没变）也会被检测到。
    #
    #   🔴 安全策略：批准路径上**任何一项无法验证都返回 409**，
    #      绝不静默跳过：
    #        * `expected_fp` 缺失 —— 旧 checkpoint 没有该字段，无法确认
    #          用户批准时看到的就是现在要执行的定义；
    #        * `current_fp` 缺失 —— 工具已不在本轮工具列表里（被禁用 /
    #          重新注册后换了名字），定义无法核对；
    #        * 两者不一致 —— 定义确实变了。
    #
    #   🔴 顺序：这个校验在 `claim_resume()` **之前**，所以 409 时
    #      **不改任何任务状态**，也**不会执行任何 MCP Tool**。
    if payload.approved:
        expected_fp = str(pending.get("definition_fingerprint") or "")
        current_fp = _current_definition_fingerprint(mcp_tools, pending)
        if not expected_fp or not current_fp or expected_fp != current_fp:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "工具定义已变化或无法核对，请重新发起对话并重新确认"
                    "（当前有效工具定义与您确认时不一致）"
                ),
            )

    claim = await svc.claim_resume(
        user_id=user_id, request_id=payload.request_id, thread_id=payload.thread_id,
    )
    if claim.status is ClaimStatus.COMPLETED:
        # 已经完成过（例如上一次确认的响应丢了）：直接回放，绝不重复执行
        return _stream(_replay_events(claim.replay or {}))
    if claim.status is not ClaimStatus.CLAIMED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_CONFIRM_REJECT.get(claim.status, claim.detail or "确认失败"),
        )

    return _stream(_resume_events(
        claim=claim, request_id=payload.request_id,
        thread_id=payload.thread_id, user_id=user_id, svc=svc,
        approved=payload.approved,
    ))
