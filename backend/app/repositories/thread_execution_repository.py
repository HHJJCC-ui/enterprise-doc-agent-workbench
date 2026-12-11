"""thread_execution 的数据访问

Thread 级执行互斥的落点：所有变更都是条件 UPDATE，由数据库保证原子性。
"""
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.thread_execution import ThreadExecution
from app.repositories.base import BaseRepository


# 线程执行记录数据访问
class ThreadExecutionRepository(BaseRepository[ThreadExecution]):
    """线程执行记录数据访问"""
    model = ThreadExecution

    # 查询线程执行记录
    async def get_by_key(self, user_id: int, thread_id: str) -> ThreadExecution | None:
        """根据用户ID和线程ID查询线程执行记录"""
        # 创建查询语句
        stmt = select(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
        )
        # 执行查询
        result = await self.db.execute(stmt)
        # 返回查询结果
        return result.scalar_one_or_none()

    # 如果 Thread 已经有执行记录，就直接返回；如果没有，就创建一条默认空闲记录，软创建
    async def ensure_row(self, user_id: int, thread_id: str) -> ThreadExecution:
        """懒创建 idle 行；并发下靠 UNIQUE 兜底，冲突由 Service rollback 后重读。"""
        record = await self.get_by_key(user_id, thread_id)
        if record is None:
            # 创建默认空闲记录
            record = ThreadExecution(
                user_id=user_id,
                thread_id=thread_id,
            )
            # 添加到数据库会话中
            self.db.add(record)
            await self.db.flush()
            # 刷新
            await self.db.refresh(record)
        return record

    # 获取执行权
    async def cas_acquire(self, user_id: int, thread_id: str, request_id: str,
                          owner_id: str, version: int, now: datetime) -> int:
        """获取执行权"""
        # 创建获取执行权的条件更新语句
        stmt = update(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
            ThreadExecution.status == "idle",
            ThreadExecution.version == version,
        ).values(
            status="processing",
            active_request_id=request_id,
            owner_id=owner_id,
            version=ThreadExecution.version + 1,
            acquired_at=now,
            updated_at=now,
        )
        # 执行更新
        result = await self.db.execute(stmt)
        # 返回更新的行数
        return result.rowcount

    # 释放执行权
    async def cas_finish(self, user_id: int, thread_id: str, active_request_id: str,
                         owner_id: str, version: int, status: str, now: datetime) -> int:
        """释放占用；active_request_id 保证旧请求不能清除新占用。"""
        # 创建释放占用权的条件更新语句
        stmt = update(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
            ThreadExecution.active_request_id == active_request_id,
            ThreadExecution.owner_id == owner_id,
            ThreadExecution.version == version,
        ).values(
            status=status,
            active_request_id=None,
            owner_id=None,
            version=ThreadExecution.version + 1,
            updated_at=now,
        )
        # 执行更新
        result = await self.db.execute(stmt)
        # 返回更新的行数
        return result.rowcount

    # 接管：把陈旧的 processing 占用交给恢复者（AGT-02）
    async def cas_takeover(self, *, user_id: int, thread_id: str, active_request_id: str,
                           old_owner: str, new_owner: str, version: int,
                           now: datetime) -> int:
        """把线程占用从陈旧 owner 换给恢复者，**不改变 processing 状态**。

        🔴 与 cas_finish 的区别：不清空 active_request_id，占用仍属于同一条请求；
           与 cas_resume 的区别：源状态是 processing 而不是 awaiting_confirmation。
           条件里的 version / owner 保证只有真正对上的那次接管能成功。
        """
        stmt = update(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
            ThreadExecution.active_request_id == active_request_id,
            ThreadExecution.owner_id == old_owner,
            ThreadExecution.version == version,
            ThreadExecution.status == "processing",
        ).values(
            owner_id=new_owner,
            version=ThreadExecution.version + 1,
            acquired_at=now,
            updated_at=now,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 暂停：processing -> awaiting_confirmation
    async def cas_pause(self, user_id: int, thread_id: str, active_request_id: str,
                        owner_id: str, version: int, now: datetime) -> int:
        """把占用从 processing 冻结成 awaiting_confirmation。

        🔴 与 cas_finish 的关键区别：**不清空** active_request_id / owner_id。
           占用仍然属于这次请求，只是状态变了 —— 否则恢复时无法确认"还是不是它"。
        """
        stmt = update(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
            ThreadExecution.active_request_id == active_request_id,
            ThreadExecution.owner_id == owner_id,
            ThreadExecution.version == version,
            ThreadExecution.status == "processing",
        ).values(
            status="awaiting_confirmation",
            version=ThreadExecution.version + 1,
            updated_at=now,
        )
        result = await self.db.execute(stmt)
        return result.rowcount

    # 恢复：awaiting_confirmation -> processing，并换新的执行者
    async def cas_resume(self, user_id: int, thread_id: str, active_request_id: str,
                         old_owner: str, new_owner: str, version: int, now: datetime) -> int:
        """把占用从 awaiting_confirmation 恢复成 processing。

        🔴 必须换 owner：确认请求是**另一个 HTTP 请求**，它拿到的是新的执行者。
           旧 owner 的 settle 调用会因为 owner 不匹配而失败 —— 这正是我们要的
           （防止原请求在暂停后"复活"并结算）。
        """
        stmt = update(ThreadExecution).where(
            ThreadExecution.user_id == user_id,
            ThreadExecution.thread_id == thread_id,
            ThreadExecution.active_request_id == active_request_id,
            ThreadExecution.owner_id == old_owner,
            ThreadExecution.version == version,
            ThreadExecution.status == "awaiting_confirmation",
        ).values(
            status="processing",
            owner_id=new_owner,
            version=ThreadExecution.version + 1,
            acquired_at=now,
            updated_at=now,
        )
        result = await self.db.execute(stmt)
        return result.rowcount
