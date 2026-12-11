"""agent_requests 的数据访问

只负责 SQL，不做业务判断：
    状态机、冲突判定、事务编排都在 IdempotencyService。
"""
import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_request import AgentRequest
from app.repositories.base import BaseRepository


# 定义数据访问层
class AgentRequestRepository(BaseRepository[AgentRequest]):
    model = AgentRequest

    # 根据请求id查询请求记录
    async def get_by_key(self, user_id: int, request_id: str) -> AgentRequest | None:
        """根据用户ID和请求ID查询请求记录"""
        # 创建查询语句
        stmt = select(
            AgentRequest
        ).where(
            AgentRequest.user_id == user_id,
            AgentRequest.request_id == request_id,
        )
        # 执行查询
        result = await self.db.execute(stmt)
        # 返回查询结果
        return result.scalar_one_or_none()

    # 插入请求记录
    async def add_claim(self,*,user_id:int,request_id:str,thread_id:str,
                        question_hash:str,owner_id:str,
                        lease_expires_at:datetime,expires_at:datetime) -> AgentRequest:
        """插入请求记录"""
        # 创建请求记录
        obj = AgentRequest(
            user_id=user_id,
            request_id=request_id,
            thread_id=thread_id,
            question_hash=question_hash,
            status="processing",
            owner_id=owner_id,
            version=1,
            lease_expires_at=lease_expires_at,
            expires_at=expires_at,
        )
        # 插入请求记录
        self.db.add(obj)
        #提交到数据库，不提交事务
        await self.db.flush()
        return obj

    # 租约续期（第四阶段 / 缺口二）：由实际执行中的任务心跳调用。
    async def cas_renew_lease(self, *, record_id: int, owner_id: str,
                              version: int, now: datetime, extra_seconds: int) -> int:
        """续期执行租约，仅当请求仍为 processing 且 owner/version 未变。

        🔴 锁的是"执行资格"而非"是否安全退出"：续期成功表示任务确实还在跑；
           心跳停止且租约过期则被 quiesce 标记 UNKNOWN（fail closed）。
        """
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "processing",
        ).values(
            lease_expires_at=now + datetime.timedelta(seconds=extra_seconds),
            updated_at=now,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 接管一条租约已过期的 processing 请求（AGT-02）
    async def cas_takeover_stale(self, *, record_id: int, owner_id: str, version: int,
                                 new_owner: str, now: datetime,
                                 lease_expires_at: datetime) -> int:
        """把"租约已过期"的 processing 请求交给新的执行者。

        🔴 条件 UPDATE 同时锁定
             `id + owner_id + version + status='processing' + lease_expires_at <= now`。
           只有完整对上旧执行者的那一次更新能成功 → 并发接管只有一个赢家；
           旧执行者之后的续租 / 结算 CAS 都会因 owner 或 version 不匹配而失败，
           无法在接管后继续写入任务状态。
        """
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "processing",
            AgentRequest.lease_expires_at <= now,
        ).values(
            owner_id=new_owner,
            version=AgentRequest.version + 1,
            lease_expires_at=lease_expires_at,
            updated_at=now,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    #条件更新请求记录
    async def cas_finish(self,*, record_id: int,owner_id:str,
                         version:int,status:str,now:datetime,answer:str | None = None,
                         sources:list | None = None,model:str | None = None,error:str | None = None) -> int:
        """条件更新请求记录"""
        # 创建更新语句
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "processing",
        ).values(
            status=status,
            version = AgentRequest.version + 1,
            updated_at = now,
            completed_at = now if status == "completed" else None,
            answer=answer,
            sources=sources,
            model=model,
            error=error,
        )
        # 执行更新
        result = await self.db.execute(stmt)
        # 返回更新行数
        return result.rowcount

    # 暂停：processing -> awaiting_confirmation
    async def cas_pause(self, *, record_id: int, owner_id: str, version: int,
                        now: datetime, lease_expires_at: datetime) -> int:
        """请求进入"等待确认"。

        🔴 只改 status 与租约，**不动 answer** —— 等待确认不是完成。
        """
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "processing",
        ).values(
            status="awaiting_confirmation",
            version=AgentRequest.version + 1,
            updated_at=now,
            lease_expires_at=lease_expires_at,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 恢复：awaiting_confirmation -> processing，并换新的执行者
    async def cas_resume(self, *, record_id: int, old_owner: str, new_owner: str,
                         version: int, now: datetime, lease_expires_at: datetime) -> int:
        """把请求从"等待确认"恢复成"处理中"，同时把执行者换成确认请求的 owner。"""
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == old_owner,
            AgentRequest.version == version,
            AgentRequest.status == "awaiting_confirmation",
        ).values(
            status="processing",
            owner_id=new_owner,
            version=AgentRequest.version + 1,
            updated_at=now,
            lease_expires_at=lease_expires_at,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 取消：awaiting_confirmation -> cancelled
    async def cas_cancel(self, *, record_id: int, owner_id: str, version: int,
                         now: datetime, reason: str) -> int:
        """用户拒绝：进入终态 cancelled（**不是** completed，也不是 failed）。

        🔴 拒绝不等于成功：answer 保持为空，回放时不会返回任何"答案"。
        """
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "awaiting_confirmation",
        ).values(
            status="cancelled",
            version=AgentRequest.version + 1,
            updated_at=now,
            error=reason[:500],
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 过期：awaiting_confirmation -> failed
    async def cas_expire(self, *, record_id: int, owner_id: str, version: int,
                         now: datetime, reason: str) -> int:
        """确认超时：进入 failed 终态。

        为什么用 failed 而不是 recovery_required：
            暂停发生在**工具执行之前**，没有任何外部副作用，
            不存在"结果不确定"的问题。recovery_required 是留给"可能已经执行过"的场景的。
        """
        stmt = update(AgentRequest).where(
            AgentRequest.id == record_id,
            AgentRequest.owner_id == owner_id,
            AgentRequest.version == version,
            AgentRequest.status == "awaiting_confirmation",
        ).values(
            status="failed",
            version=AgentRequest.version + 1,
            updated_at=now,
            error=reason[:500],
        )
        result = await self.db.execute(stmt)
        return result.rowcount
