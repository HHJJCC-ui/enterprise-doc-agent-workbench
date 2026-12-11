"""幂等任务终结（结算）的最小范围、可审计通道 —— AGT-01 / DEL-01 修复。

为什么需要它
--------------------------------------
`write_gate.close(user_id)` 之后不再发放新写入许可。但一条已经 `claim()`
成功、状态为 `processing` 的请求如果拿不到许可，就**没有任何路径**把它结算掉：

  * 不会有人给它续租 —— `lease_heartbeat` 从未启动；
  * 租约（LEASE_SECONDS=120）过期后，
    `AccountDataRepository.classify_inflight_requests` 判为 `unknown`；
  * `AccountDeletionService.quiesce` 对 `unknown > 0` **fail closed**，
    立即把任务标 failed 并抛 `ExternalCleanupError`；
  * `IdempotencyService.claim` 原先对 `processing` **没有任何回收 / 接管路径**
    （只对 `awaiting_confirmation` 有 `_expire_stale_confirmation`）。
    AGT-02 已补上**惰性**恢复：同一 request_id 租约过期可被 CAS 接管，
    不同请求遇到陈旧占用则把该请求结算为 recovery_required 并冻结会话。
    两者都只处理「调用方正在请求的那一条」，仍不是全表兜底扫描。

结果：该账号的永久删除每次重试都失败，只能人工改库；同一会话之后所有
请求恒定 409。审计把这条链路记为 AGT-01（SSE）与 DEL-01（非流式）。

边界：为什么这不是"绕过写入保护"
--------------------------------
  * 只 UPDATE `agent_requests` / `thread_execution` 中**本次请求自己已经持有**
    的行，不 INSERT、不 DELETE、不触碰其它用户的行；
  * 完全依赖 `IdempotencyService._finish` 的 CAS：
    `agent_requests` 侧 `id + owner_id + version + status='processing'`，
    `thread_execution` 侧 `user_id + thread_id + active_request_id + owner_id + version`。
    CAS 不命中就 `rollback()` 并返回 False，**绝不覆盖其他执行者的状态**；
  * 不写任何用户业务数据（documents / conversations / checkpoints / 向量 /
    上传文件 / evidence 快照），因此不需要、也**不会**重新开放 `write_gate`；
  * 不启动 Agent、不调用模型、不执行任何 Tool、不产生新的 checkpoint 写入；
  * 结算失败按 ERROR 记录 request_id / thread_id / user_id / 异常类型，
    **不静默吞掉**；不记录密码、Token 或完整敏感参数。

什么时候可以用
--------------------------------------
  * 「已 claim 但从未取得写入许可、Agent 从未启动」—— 必须结算，且用 `fail()`
    （结果确定：从未执行、无外部副作用）；
  * 「已取得许可并实际执行过，结算时门已关闭」—— 保持原有方法不变
    （`mark_recovery_required` / `fail` / `complete`），只是不再因为拿不到
    许可而把结算丢弃。

什么时候不可以用
--------------------------------------
  * 绝不用于「扫描所有 processing 记录并强制改状态」这类兜底；
  * 绝不影响正常执行中的任务：门开着时本模块的行为与修复前逐字一致
    （仍在写入许可内结算）。
"""
from __future__ import annotations

import logging

from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError

logger = logging.getLogger(__name__)


async def settle_task_state(
        *, svc, method: str, claim, user_id: int, thread_id: str, request_id: str,
        context: str, **kwargs,
) -> bool | None:
    """结算一条已 claim 的幂等记录，返回 Service 的 CAS 结果。

    执行顺序：
      1. 先在写入许可内结算（原有语义；门开着时行为与修复前逐字一致）；
      2. 门已关闭 / 已 fenced 时改走**无许可终结通道**：方法与参数完全相同，
         只少了许可，**不重新开放 write_gate**；
      3. 结算本身抛异常时按 ERROR 记录并返回 None（不静默吞掉、不向上抛，
         以免掩盖调用方原本要返回给客户端的状态码）。

    `method` 必须是 `IdempotencyService` 的正式状态机方法名
    （`complete` / `fail` / `mark_recovery_required` / `pause_for_confirmation`），
    不得直接传 SQL 或 Repository 调用。
    """
    args = dict(
        record_id=claim.record_id,
        owner_id=claim.owner_id,
        version=claim.version,
        user_id=user_id,
        thread_id=thread_id,
        request_id=request_id,
        **kwargs,
    )

    try:
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            return await getattr(svc, method)(**args)
    except DeletionFencedError:
        # 门已关闭或已 fenced：不是"结算失败"，而是改走无许可终结通道。
        logger.info(
            "幂等结算改走无许可终结通道 | context=%s method=%s user_id=%s "
            "thread_id=%s request_id=%s",
            context, method, user_id, thread_id, request_id,
        )
    except Exception as exc:  # noqa: BLE001 - 结算失败不掩盖调用方的原始异常
        logger.error(
            "幂等结算失败 | context=%s method=%s user_id=%s thread_id=%s "
            "request_id=%s type=%s",
            context, method, user_id, thread_id, request_id, type(exc).__name__,
        )
        return None

    try:
        return await getattr(svc, method)(**args)
    except Exception as exc:  # noqa: BLE001 - 同上
        logger.error(
            "幂等任务终结失败（无许可通道）| context=%s method=%s user_id=%s "
            "thread_id=%s request_id=%s type=%s",
            context, method, user_id, thread_id, request_id, type(exc).__name__,
        )
        return None
