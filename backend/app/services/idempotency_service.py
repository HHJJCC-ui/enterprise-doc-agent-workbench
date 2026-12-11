"""幂等状态机与原子事务编排。

权威边界：
    MySQL 是唯一执行资格来源。本层不含 Redis、不含 FastAPI、不含 LangGraph。
    一个 IdempotencyService 持有一个 AsyncSession，
    两个 Repository 共用它 → INSERT request 与 UPDATE thread 天然同事务。

状态机硬约束：
    * 断流 / 取消 / 崩溃一律冻结为 recovery_required，不自动接管。
    * recovery_required 绝不把 thread 放回 idle。
    * 只有「Agent 明确完成」或「明确失败终止」才释放 thread。

AGT-02：陈旧 processing 的惰性恢复
---------------------------------
    `processing` 记录若执行者异常退出，`lease_expires_at` 会随心跳停止而到期。
    修复前 `_decide_existing` 对 `processing` 无条件返回 PROCESSING，
    同一 request_id 与同一 thread 都会**永久 409**，且 quiesce 永远把它判成
    unknown，账号删除也永远无法完成。现在改为「请求触发的惰性恢复」：

      1. 同一 request_id 重试且租约确已过期 → CAS 接管（owner_token + version），
         新执行者从 LangGraph checkpoint 继续执行；旧 owner 的续租 / 结算全部 CAS 失败。
      2. 不同 request_id 遇到被一条陈旧请求占用的 thread → 无法安全续跑别人的图，
         于是把陈旧请求结算为 recovery_required 并冻结会话（fail closed），
         不再永久停在 processing，也不重复产生外部副作用。

    🔴 租约未过期（含一次心跳延迟）绝不接管；租约字段缺失时 fail closed。
    🔴 接管与结算都在 write_gate 许可内完成（DEL-02），且恢复前校验用户仍有效（AGT-04）。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.agent_request_repository import AgentRequestRepository
from app.repositories.thread_execution_repository import ThreadExecutionRepository
from app.services import deletion_fence, write_gate
from app.services.user_activity import UserInactiveError, ensure_user_active

import logging
logger = logging.getLogger(__name__)

# 模块常量：沿用 20b-1 的 POOL_MIN/MAX 约定，不进 settings。
# 具体数值尚无 P99 基准，待确认后调整（不写进 config.py）。

# 租约时间, 单位秒
LEASE_SECONDS = 120
# 等待用户确认的时限（秒）。超时后该请求进入 failed，会话释放。
# 比执行租约长得多：用户要读弹窗、可能离开一会儿。
CONFIRM_SECONDS = 300
# 过期时间, 单位秒
RETAIN_SECONDS = 24 * 3600

# 请求记录仓库约束
REQUEST_UK = "uq_agent_requests_user_request"
# 线程执行仓库约束
THREAD_UK = "uq_thread_execution_user_thread"


# 状态机状态，枚举类
class ClaimStatus(StrEnum):
    """请求记录状态"""
    CLAIMED = "claimed"  # 成功获取执行资格
    COMPLETED = "completed"  # 请求已经执行完成
    PROCESSING = "processing"  # 请求正在执行中
    CONFLICT = "conflict"  # 幂等键对应的请求内容不一致
    THREAD_BUSY = "thread_busy"  # 线程正在执行中
    THREAD_RECOVERY_REQUIRED = "thread_recovery_required"  # 线程需要恢复
    RECOVERY_REQUIRED = "recovery_required"  # 请求需要恢复
    FAILED = "failed"  # 请求执行失败
    STALE_OWNER = "stale_owner"  # 当前执行者已经失去执行资格，无法继续执行
    # 工具调用等待用户确认：请求与会话都停在这个状态，占用**不释放**
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    # 用户明确拒绝：终态。既不是 completed（没有答案），也不是 failed（不是执行失败）
    CANCELLED = "cancelled"


# 创建一个数据类，统一封装一次幂等请求的处理结果，并把结果返回给调用
@dataclass(frozen=True)  # 不允许修改属性值
class ClaimResult:
    status: ClaimStatus  # 请求记录状态
    record_id: int | None = None  # 请求记录ID
    owner_id: str = ""  # 当前执行者ID
    version: int = 0  # 请求记录版本号
    replay: dict | None = None  # 请求记录的回放数据
    detail: str = ""  # 补充说明信息


# 创建一个辅助函数用于判断抛出的错误是否是唯一约束冲突
def _is_unique_violation(exc: IntegrityError, constraint: str) -> bool:
    """判断抛出的错误是否是唯一约束冲突"""
    # 取出底层数据库错误信息
    orig = getattr(exc, "orig", None)
    # 判断底层数据库错误信息是否为空
    if orig is None:
        return False
    # 取出原始异常的参数
    args = getattr(orig, "args", ()) or ()
    # 取出原始异常参数的状态码
    code = args[0] if args else None
    # 判断状态码是否是唯一约束冲突, 且约束名是否匹配
    return code == 1062 and constraint in str(exc)


# 创建幂等业务处理类
class IdempotencyService:
    # 构造函数，两个Repository实例共享一个AsyncSession，原子事务的结构性保证
    def __init__(self, db: AsyncSession, coordinator=None):
        self.db = db
        self.coordinator = coordinator
        self.requests = AgentRequestRepository(db)
        self.threads = ThreadExecutionRepository(db)

    async def _signal(self, method: str, **kw) -> None:
        """协调信号：Redis 是加速层，任何失败都不得改变 MySQL 结果。"""
        if self.coordinator is None:
            return
        try:
            await getattr(self.coordinator, method)(**kw)
        except Exception as exc:
            logger.warning("Redis 协调信号失败 | method=%s type=%s",
                           method, type(exc).__name__)

    # 把数据库中的一条历史请求记录 record，提取成统一格式的字典，
    # 供重复请求直接返回历史结果
    @staticmethod
    def _replay_of(record) -> dict:
        """把数据库中的一条历史请求记录 record，提取成统一格式的字典，"""
        return {
            "answer": record.answer or "",
            "sources": record.sources or [],
            "model": record.model or "",
        }

    # 创建一个辅助函数用于，实现一个已经存在请求的状态判断方法
    def _decide_existing(self, record, thread_id: str, question_hash: str) -> ClaimResult:
        """判断已经存在的请求记录的状态"""
        # 判断同一个请求中的线程id和问题哈希是否匹配
        if record.thread_id != thread_id or record.question_hash != question_hash:
            return ClaimResult(ClaimStatus.CONFLICT, record.id,
                               detail="同一 request_id 的 thread_id 或 question 不一致")
        # 请求已经完成且答案不为空
        if record.status == "completed" and record.answer is not None:
            return ClaimResult(ClaimStatus.COMPLETED, record.id, replay=self._replay_of(record))
        # 请求正在执行中
        if record.status == "processing":
            return ClaimResult(ClaimStatus.PROCESSING, record.id, detail="该请求正在执行中，请稍后重试")
        # 等待用户确认：既不算完成也不算失败，必须让调用方去确认
        if record.status == "awaiting_confirmation":
            return ClaimResult(ClaimStatus.AWAITING_CONFIRMATION, record.id,
                               detail="该请求正在等待用户确认工具调用")
        # 用户拒绝：终态。若已经结算过答案（拒绝后恢复图产生的那句"已取消"），
        # 允许回放 —— 否则重复确认会拿到一句冷冰冰的 409，而用户其实已经看到过结果。
        if record.status == "cancelled":
            replay = self._replay_of(record) if record.answer is not None else None
            return ClaimResult(ClaimStatus.CANCELLED, record.id,
                               detail="该请求已被取消", replay=replay)
        # 请求失败
        if record.status == "failed":
            return ClaimResult(ClaimStatus.FAILED, record.id, detail="该请求已失败，请用新的 request_id 重新提问")
        # 其他状态
        return ClaimResult(ClaimStatus.RECOVERY_REQUIRED, record.id,
                           detail="结果不确定，该会话已冻结，请新建会话")

    # 创建一个函数，用于获取执行资格
    async def claim(self, *, user_id: int, request_id: str, thread_id: str, question_hash: str) -> ClaimResult:
        """获取执行资格。

        🔴 DEL-02：整个 claim 必须在**用户级写入许可内**完成。
        修复前只有路由层的一次性 `deletion_fence.ensure_writable()`，
        检查通过后到真正写 `processing` 行之间存在窗口：账号永久删除可能
        已经 `write_gate.close()`，而 claim 仍继续写入 →
        删除期间仍能新建 / 改写 processing 行，触发 AGT-01 同样的永久卡死。

        🔴 permit 获取失败（gate 已关闭）时直接抛 `DeletionFencedError`，
        **不执行任何数据库状态变更**；permit 在所有路径（含异常）自动释放。
        """
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            return await self._claim_impl(
                user_id=user_id, request_id=request_id,
                thread_id=thread_id, question_hash=question_hash,
            )

    async def _claim_impl(self, *, user_id: int, request_id: str, thread_id: str, question_hash: str) -> ClaimResult:
        """获取执行资格"""
        # 根据用户ID和请求ID查询请求记录
        existing = await self.requests.get_by_key(user_id, request_id)
        # 判断是否存在请求记录,如果存在,则判断请求记录的状态调用辅助函数
        if existing:
            decided = self._decide_existing(existing, thread_id, question_hash)
            # 🔴 AGT-02：只有 PROCESSING 需要再确认一次「是不是真的还活着」。
            #    租约未过期 → 保持原样返回 409；确已过期 → 惰性接管。
            if decided.status != ClaimStatus.PROCESSING:
                return decided
            recovered = await self._recover_stale_request(
                user_id=user_id, record=existing, thread_id=thread_id,
            )
            return recovered if recovered is not None else decided

        # 如果不存在请求记录,则继续申请执行资格
        # 生成执行者和现在时间
        owner_id = uuid4().hex
        now = datetime.now()

        # 懒创建 Thread 行（并发下靠 UNIQUE 兜底）
        try:
            thread_row = await self.threads.ensure_row(user_id, thread_id)
        except IntegrityError as exc:
            await self.db.rollback()
            if not _is_unique_violation(exc, THREAD_UK):
                raise
            thread_row = await self.threads.get_by_key(user_id, thread_id)

        if thread_row is None:
            return ClaimResult(ClaimStatus.THREAD_BUSY, detail="并发抢占失败，请重试")
        if thread_row.status == "recovery_required":
            return ClaimResult(ClaimStatus.THREAD_RECOVERY_REQUIRED, detail="该线程已冻结，请新建会话")
        if thread_row.status == "awaiting_confirmation":
            # 有工具调用在等确认：只有**确认超时**之后才允许新请求接管。
            # 为什么可以安全接管：暂停发生在工具执行之前，没有任何外部副作用。
            if not await self._expire_stale_confirmation(thread_row):
                return ClaimResult(ClaimStatus.THREAD_BUSY,
                                   detail="该会话有工具调用等待确认，请先确认或取消")
            thread_row = await self.threads.get_by_key(user_id, thread_id)
            if thread_row is None or thread_row.status != "idle":
                return ClaimResult(ClaimStatus.THREAD_BUSY, detail="并发抢占失败，请重试")
        if thread_row.status != "idle":
            # 🔴 AGT-02：thread 被一条 processing 请求占用时，先判断它是否已经陈旧。
            #    陈旧 → 结算为 recovery_required 并冻结会话（fail closed，不重跑）；
            #    未陈旧 → 保持原有的 THREAD_BUSY。
            if thread_row.status == "processing":
                stale = await self._settle_stale_thread_owner(
                    user_id=user_id, thread_row=thread_row,
                )
                if stale is not None:
                    return stale
            return ClaimResult(ClaimStatus.THREAD_BUSY, detail="同一会话已有在途请求")

        # 创建请求记录
        try:
            # 创建请求记录
            record = await self.requests.add_claim(
                user_id=user_id, request_id=request_id,
                thread_id=thread_id, question_hash=question_hash,
                owner_id=owner_id,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                expires_at=now + timedelta(seconds=RETAIN_SECONDS),
            )
            # 获取执行资格，CAS 原子抢占 Thread
            acquired = await self.threads.cas_acquire(
                user_id=user_id, thread_id=thread_id, request_id=request_id,
                owner_id=owner_id, version=thread_row.version, now=now,
            )
            # 判断是否获取到执行资格
            if acquired != 1:
                # 回滚事务
                await self.db.rollback()
                return ClaimResult(ClaimStatus.THREAD_BUSY, detail="并发抢占失败，同一会话已有在途请求")
            # 提交事务
            await self.db.commit()
            # 尝试抢占协调锁，将请求状态标记为 processing
            await self._signal("mark_processing", user_id=user_id,
                               request_id=request_id, owner_id=owner_id)
            # 返回成功结果
            return ClaimResult(
                ClaimStatus.CLAIMED,
                record_id=record.id, owner_id=owner_id, version=record.version,
            )
        except IntegrityError as exc:
            # 出现异常，回滚
            await self.db.rollback()
            # 判断是否是唯一约束冲突
            if not _is_unique_violation(exc, REQUEST_UK):
                raise
            # 查询请求记录
            existing = await self.requests.get_by_key(user_id, request_id)
            # 判断是否存在请求记录,如果存在,则判断请求记录的状态调用辅助函数
            if existing is None:
                raise
            return self._decide_existing(existing, thread_id, question_hash)

    # ------------------------------------------------------------------
    # AGT-02：陈旧 processing 的惰性恢复
    # ------------------------------------------------------------------

    @staticmethod
    def _lease_expired(record, now: datetime) -> bool:
        """请求的执行租约是否确已到期。

        🔴 无法判断时 fail closed：缺失或非法时间一律当作「未过期」，
           宁可继续返回 409，也不误抢一条可能还活着的任务。
        """
        expires = getattr(record, "lease_expires_at", None)
        if expires is None:
            return False
        try:
            return expires <= now
        except TypeError:
            return False

    async def _recover_stale_request(self, *, user_id: int, record, thread_id: str) -> ClaimResult | None:
        """同一 request_id 重试时，接管一条租约确已过期的 processing 请求。

        返回 None 表示「不能接管」（状态/线程不一致、账号不可执行、CAS 失败），
        调用方继续按 PROCESSING（409）处理；返回 CLAIMED 时，
        新 owner 可以从 checkpoint 继续执行，旧 owner 的写入全部失效。

        🔴 不做任何「扫描全表」的兜底：只处理**调用方刚刚请求的**这一条记录。
        """
        now = datetime.now()
        if record.status != "processing" or not self._lease_expired(record, now):
            return None

        row = await self.threads.get_by_key(user_id, thread_id)
        # 线程必须仍由这条请求占用；记录不一致时 fail closed（不猜测、不重跑）。
        if (row is None or row.status != "processing"
                or row.active_request_id != record.request_id):
            return None

        # AGT-04：停用 / 永久删除中的账号不得通过陈旧任务恢复执行。
        try:
            await ensure_user_active(user_id)
        except UserInactiveError:
            logger.warning("陈旧 processing 任务不接管：账号当前不可执行 | user_id=%s", user_id)
            return None

        # 🔴 必须在任何写操作之前取出旧版本号：commit 会让 ORM 属性过期。
        old_version = record.version
        old_owner = record.owner_id
        new_owner = uuid4().hex
        n = await self.requests.cas_takeover_stale(
            record_id=record.id, owner_id=old_owner, version=old_version,
            new_owner=new_owner, now=now,
            lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
        )
        if n != 1:
            await self.db.rollback()
            return None

        m = await self.threads.cas_takeover(
            user_id=user_id, thread_id=thread_id,
            active_request_id=record.request_id, old_owner=row.owner_id,
            new_owner=new_owner, version=row.version, now=now,
        )
        if m != 1:
            await self.db.rollback()
            return None

        await self.db.commit()
        await self._signal("mark_processing", user_id=user_id,
                           request_id=record.request_id, owner_id=new_owner)
        logger.warning(
            "陈旧 processing 任务已被惰性接管 | user_id=%s request_id=%s thread_id=%s",
            user_id, record.request_id, thread_id,
        )
        return ClaimResult(
            ClaimStatus.CLAIMED, record_id=record.id,
            owner_id=new_owner, version=old_version + 1,
            detail="陈旧任务已由新执行者接管",
        )

    async def _settle_stale_thread_owner(self, *, user_id: int, thread_row) -> ClaimResult | None:
        """thread 被一条陈旧 processing 请求占用时，把占用安全回收。

        🔴 为什么**不**接管重跑：这里的调用方是一条**不同的** request_id，
           无法判断上一轮是否已经产生外部副作用。直接重跑别人的图会重复副作用，
           因此 fail closed —— 陈旧请求进 recovery_required，会话冻结，
           由用户新建会话，而不是把半截历史接着跑。
        """
        now = datetime.now()
        request_id = getattr(thread_row, "active_request_id", None)
        if not request_id:
            return None

        record = await self.requests.get_by_key(user_id, request_id)
        if record is None or record.status != "processing":
            return None
        if not self._lease_expired(record, now):
            return None

        try:
            await ensure_user_active(user_id)
        except UserInactiveError:
            return None

        n = await self.requests.cas_finish(
            record_id=record.id, owner_id=record.owner_id, version=record.version,
            status="recovery_required", now=now, error="stale_processing_recovered",
        )
        if n != 1:
            await self.db.rollback()
            return None

        m = await self.threads.cas_finish(
            user_id=user_id, thread_id=thread_row.thread_id,
            active_request_id=request_id, owner_id=thread_row.owner_id,
            version=thread_row.version, status="recovery_required", now=now,
        )
        if m != 1:
            await self.db.rollback()
            return None

        await self.db.commit()
        await self._signal("settle", user_id=user_id, request_id=request_id,
                           owner_id=record.owner_id, status="recovery_required")
        logger.warning(
            "陈旧 processing 会话已冻结（结果不确定，禁止自动重跑）| user_id=%s thread_id=%s",
            user_id, thread_row.thread_id,
        )
        return ClaimResult(
            ClaimStatus.THREAD_RECOVERY_REQUIRED, record.id,
            detail="该会话上一轮任务已失联且结果不确定，已冻结，请新建会话",
        )

    async def _finish(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str,
            request_status: str, thread_status: str,
            answer: str | None = None, sources: list | None = None,
            model: str | None = None, error: str | None = None,
    ) -> bool:
        """负责保存执行结果并归还或调整执行权"""
        # 现在时间
        now = datetime.now()
        # 条件更新请求记录
        try:
            n = await self.requests.cas_finish(
                record_id=record_id, owner_id=owner_id, version=version,
                status=request_status, now=now, answer=answer,
                sources=sources, model=model, error=error,
            )
            # 判断是否更新成功
            if n != 1:
                # 回滚事务
                await self.db.rollback()
                return False

            row = await self.threads.get_by_key(user_id, thread_id)
            if row is None:
                await self.db.rollback()
                return False

            # 释放执行权
            m = await self.threads.cas_finish(
                user_id=user_id, thread_id=thread_id,
                active_request_id=request_id, owner_id=owner_id,
                version=row.version, status=thread_status, now=now,
            )
            # 判断是否更新成功
            if m != 1:
                # 回滚事务
                await self.db.rollback()
                return False
            # 提交事务
            await self.db.commit()
            # 尝试释放协调锁，将请求状态标记为 idle
            await self._signal("settle", user_id=user_id, request_id=request_id, owner_id=owner_id,status=request_status)
            return True
        except Exception as exc:
            # 出现异常，回滚
            await self.db.rollback()
            raise

    # 已经执行完成
    async def complete(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str,
            answer: str, sources: list, model: str,
    ) -> bool:
        return await self._finish(
            record_id=record_id, owner_id=owner_id, version=version,
            user_id=user_id, thread_id=thread_id, request_id=request_id,
            request_status="completed", thread_status="idle",
            answer=answer, sources=sources, model=model,
        )

    # 已经执行失败
    async def fail(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str, error: str,
    ) -> bool:
        return await self._finish(
            record_id=record_id, owner_id=owner_id, version=version,
            user_id=user_id, thread_id=thread_id, request_id=request_id,
            request_status="failed", thread_status="idle", error=error[:500],
        )

    # 标记为需要恢复
    async def mark_recovery_required(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str, reason: str,
    ) -> bool:
        """断流 / 取消 / 超时 / 崩溃：冻结，绝不回 idle。"""
        return await self._finish(
            record_id=record_id, owner_id=owner_id, version=version,
            user_id=user_id, thread_id=thread_id, request_id=request_id,
            request_status="recovery_required", thread_status="recovery_required",
            error=reason[:500],
        )

    # ------------------------------------------------------------------
    # 等待用户确认：暂停 / 恢复 / 取消 / 过期
    # ------------------------------------------------------------------

    async def _expire_stale_confirmation(self, thread_row) -> bool:
        """确认超时后把请求标 failed、会话放回 idle。

        返回 True 表示"已经清理干净，可以继续新的 claim"。
        为什么允许自动清理（而 recovery_required 永不自动接管）：
            暂停发生在**工具执行之前**，外部没有任何副作用，不存在"结果不确定"。
            recovery_required 恰恰是"可能已经执行过"，两者性质不同。
        """
        now = datetime.now()
        request_id = thread_row.active_request_id
        if not request_id:
            return False

        record = await self.requests.get_by_key(thread_row.user_id, request_id)
        if record is None or record.status != "awaiting_confirmation":
            return False
        if record.lease_expires_at > now:
            return False      # 还没到截止时间

        n = await self.requests.cas_expire(
            record_id=record.id, owner_id=record.owner_id,
            version=record.version, now=now, reason="等待用户确认超时",
        )
        if n != 1:
            await self.db.rollback()
            return False

        m = await self.threads.cas_finish(
            user_id=thread_row.user_id, thread_id=thread_row.thread_id,
            active_request_id=request_id, owner_id=thread_row.owner_id,
            version=thread_row.version, status="idle", now=now,
        )
        if m != 1:
            await self.db.rollback()
            return False

        await self.db.commit()
        logger.info("确认超时，已释放会话 | request_id=%s", request_id)
        return True

    async def pause_for_confirmation(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str,
    ) -> bool:
        """把正在执行的请求冻结成 awaiting_confirmation。

        🔴 占用**不释放**：会话仍然属于这次请求，别人不能插进来。
        """
        now = datetime.now()
        deadline = now + timedelta(seconds=CONFIRM_SECONDS)

        n = await self.requests.cas_pause(
            record_id=record_id, owner_id=owner_id, version=version,
            now=now, lease_expires_at=deadline,
        )
        if n != 1:
            await self.db.rollback()
            return False

        row = await self.threads.get_by_key(user_id, thread_id)
        if row is None:
            await self.db.rollback()
            return False

        m = await self.threads.cas_pause(
            user_id=user_id, thread_id=thread_id, active_request_id=request_id,
            owner_id=owner_id, version=row.version, now=now,
        )
        if m != 1:
            await self.db.rollback()
            return False

        await self.db.commit()
        await self._signal("settle", user_id=user_id, request_id=request_id,
                           owner_id=owner_id, status="awaiting_confirmation")
        return True

    async def claim_resume(
            self, *, user_id: int, request_id: str, thread_id: str,
    ) -> ClaimResult:
        """确认请求夺取执行资格（一次性的，靠 CAS 保证只有一个赢家）。

        🔴 DEL-02：同 `claim`，必须在写入许可内完成。
        """
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            return await self._claim_resume_impl(
                user_id=user_id, request_id=request_id, thread_id=thread_id,
            )

    async def _claim_resume_impl(
            self, *, user_id: int, request_id: str, thread_id: str,
    ) -> ClaimResult:
        """确认请求夺取执行资格（一次性的，靠 CAS 保证只有一个赢家）。"""
        record = await self.requests.get_by_key(user_id, request_id)
        if record is None:
            return ClaimResult(ClaimStatus.CONFLICT, detail="确认对应的请求不存在")
        if record.thread_id != thread_id:
            return ClaimResult(ClaimStatus.CONFLICT, record.id,
                               detail="request_id 与 thread_id 不匹配")
        if record.status == "completed":
            return ClaimResult(ClaimStatus.COMPLETED, record.id, replay=self._replay_of(record))
        if record.status == "cancelled":
            return ClaimResult(ClaimStatus.CANCELLED, record.id, detail="该请求已被取消")
        if record.status != "awaiting_confirmation":
            return self._decide_existing(record, thread_id, record.question_hash)

        now = datetime.now()
        if record.lease_expires_at <= now:
            row = await self.threads.get_by_key(user_id, thread_id)
            if row is not None:
                await self._expire_stale_confirmation(row)
            return ClaimResult(ClaimStatus.FAILED, record.id,
                               detail="确认已超时，请重新提问")

        row = await self.threads.get_by_key(user_id, thread_id)
        if (row is None or row.status != "awaiting_confirmation"
                or row.active_request_id != request_id):
            return ClaimResult(ClaimStatus.THREAD_BUSY, record.id,
                               detail="会话状态与确认请求不一致")

        new_owner = uuid4().hex
        # 🔴 必须在任何写操作之前把旧版本号取出来。
        #    commit() 会让 SQLAlchemy 过期所有 ORM 对象，之后再读 record.version
        #    会从数据库重新加载（已经变成新值），"旧版本 + 1" 就会算成"新版本 + 1"。
        #    实测过：这样返回的 version 会比库里大 1，导致后续 complete() 永远 CAS 失败。
        old_version = record.version
        old_owner = record.owner_id
        n = await self.requests.cas_resume(
            record_id=record.id, old_owner=old_owner, new_owner=new_owner,
            version=old_version, now=now,
            lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
        )
        if n != 1:
            await self.db.rollback()
            return ClaimResult(ClaimStatus.THREAD_BUSY, record.id, detail="该确认已被处理")

        m = await self.threads.cas_resume(
            user_id=user_id, thread_id=thread_id, active_request_id=request_id,
            old_owner=row.owner_id, new_owner=new_owner,
            version=row.version, now=now,
        )
        if m != 1:
            await self.db.rollback()
            return ClaimResult(ClaimStatus.THREAD_BUSY, record.id, detail="该确认已被处理")

        await self.db.commit()
        await self._signal("mark_processing", user_id=user_id,
                           request_id=request_id, owner_id=new_owner)
        return ClaimResult(ClaimStatus.CLAIMED, record_id=record.id,
                           owner_id=new_owner, version=old_version + 1)

    async def cancel_pending(
            self, *, user_id: int, request_id: str, thread_id: str,
            reason: str = "用户取消",
    ) -> bool:
        """用户拒绝：请求进 cancelled 终态，会话释放。

        🔴 DEL-02：同 `claim`，必须在写入许可内完成。
        """
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            return await self._cancel_pending_impl(
                user_id=user_id, request_id=request_id,
                thread_id=thread_id, reason=reason,
            )

    async def _cancel_pending_impl(
            self, *, user_id: int, request_id: str, thread_id: str,
            reason: str = "用户取消",
    ) -> bool:
        """用户拒绝：请求进 cancelled 终态，会话释放。"""
        record = await self.requests.get_by_key(user_id, request_id)
        if record is None or record.status != "awaiting_confirmation":
            return False
        if record.thread_id != thread_id:
            return False

        now = datetime.now()
        n = await self.requests.cas_cancel(
            record_id=record.id, owner_id=record.owner_id,
            version=record.version, now=now, reason=reason,
        )
        if n != 1:
            await self.db.rollback()
            return False

        row = await self.threads.get_by_key(user_id, thread_id)
        if row is None:
            await self.db.rollback()
            return False

        m = await self.threads.cas_finish(
            user_id=user_id, thread_id=thread_id, active_request_id=request_id,
            owner_id=row.owner_id, version=row.version, status="idle", now=now,
        )
        if m != 1:
            await self.db.rollback()
            return False

        await self.db.commit()
        await self._signal("settle", user_id=user_id, request_id=request_id,
                           owner_id=record.owner_id, status="cancelled")
        return True

    async def cancel_after_resume(
            self, *, record_id: int, owner_id: str, version: int,
            user_id: int, thread_id: str, request_id: str,
            answer: str, sources: list, model: str,
    ) -> bool:
        """拒绝后**恢复过一次图**，再把请求结算成 cancelled。

        为什么拒绝也要 resume：
            暂停时 checkpoint 里已经写下了一条 `AIMessage(tool_calls=[...])`。
            如果直接取消、不恢复，这条消息后面就**永远没有 ToolMessage**，
            下一轮把这��历史发给模型会直接 400（实测 OpenAIInvalidRequestError）。
            所以必须用 `Command(resume=False)` 让工具返回"用户拒绝"的 ToolMessage，
            把这条调用闭合掉 —— 工具本身仍然不会执行。

        为什么状态仍是 cancelled 而不是 completed：
            用户的选择是"不执行"，语义上不是一次正常完成；
            但产生的正文要存下来，重复确认时能回放给用户看。
        """
        return await self._finish(
            record_id=record_id, owner_id=owner_id, version=version,
            user_id=user_id, thread_id=thread_id, request_id=request_id,
            request_status="cancelled", thread_status="idle",
            answer=answer, sources=sources, model=model,
        )

    # ------------------------------------------------------------------
    # 租约续期（第四阶段 / 缺口二）
    # ------------------------------------------------------------------
    async def renew_lease(
            self, *, record_id: int, owner_id: str, version: int,
    ) -> bool:
        """心跳续期：把 execution lease 再延长 LEASE_SECONDS。

        由**实际执行中的任务**周期性调用。返回 False 表示执行资格已失效
        （请求已终态 / owner 或 version 已变），调用方应立即停止任务。

        🔴 本方法会 commit：心跳通常在独立 session 上运行，避免与请求主
           事务交叉；失败不抛给业务，交由调用方判断"是否仍在持有执行权"。
        """
        now = datetime.now()
        n = await self.requests.cas_renew_lease(
            record_id=record_id, owner_id=owner_id, version=version,
            now=now, extra_seconds=LEASE_SECONDS,
        )
        if n != 1:
            await self.db.rollback()
            return False
        await self.db.commit()
        return True

    # 获取回放记录
    async def replay(
            self, *, user_id: int, request_id: str, thread_id: str, question_hash: str,
    ) -> ClaimResult:
        record = await self.requests.get_by_key(user_id, request_id)
        if record is None:
            return ClaimResult(ClaimStatus.CONFLICT, detail="幂等记录不存在")
        return self._decide_existing(record, thread_id, question_hash)
