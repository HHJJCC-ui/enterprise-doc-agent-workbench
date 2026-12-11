"""} 账号专属数据清理查询（只读采集 + 精确删除）。

职责：
    ① 在删除用户之前采集“归属快照”：document_ids / thread_ids / storage_paths
    ② 在 MySQL 事务内精确删除该用户的业务行
    ③ 提供删除影响预览所需的只读计数

🔴 共享数据：本项目的 documents / conversations / agent_requests /
   thread_execution 均为 user_id 单归属（外键 ON DELETE CASCADE），
   不存在多用户共享的业务行；因此按 user_id 精确删除不会误删他人数据。
   Milvus 向量以 document_id 归属，删文档向量时按 document_id 精确删除。
"""
from __future__ import annotations

from sqlalchemy import func, select, update

from app.models.agent_request import AgentRequest
from app.models.conversation import Conversation
from app.models.document import STATUS_DELETING, Document
from app.models.thread_execution import ThreadExecution
from app.repositories.base import BaseRepository
from app.models.user import User


class AccountDataRepository(BaseRepository[User]):
    model = User

    async def collect_ownership(self, user_id: int) -> dict:
        """采集用户专属资源清单（必须在删除 users 行之前调用）。"""
        document_ids = list((await self.db.execute(
            select(Document.id).where(Document.user_id == user_id)
        )).scalars().all())
        storage_paths = list((await self.db.execute(
            select(Document.storage_path).where(
                Document.user_id == user_id,
                Document.storage_path.is_not(None),
            )
        )).scalars().all())
        thread_ids: set[str] = set()
        for model in (Conversation, AgentRequest, ThreadExecution):
            thread_ids.update((await self.db.execute(
                select(model.thread_id).where(model.user_id == user_id)
            )).scalars().all())
        return {
            "document_ids": [int(x) for x in document_ids],
            "thread_ids": sorted(str(x) for x in thread_ids),
            "storage_paths": [str(x) for x in storage_paths],
        }

    async def delete_owned_rows(self, user_id: int) -> None:
        """在事务内删除该用户的全部业务行，最后删除用户行本身。

        显式逐表删除而非只依赖 ON DELETE CASCADE：
        这样即使某张表的 FK 缺失，也不会留下孤儿行；顺序上先子后父。

        🔴 账号删除一致性：只能在「全部外部资源已确认清理完成」之后调用。
        向量没有确认清理之前，绝不允许物理删除这里的任何一行 ——
        它们是失败后唯一的恢复依据。
        """
        for model in (ThreadExecution, AgentRequest, Conversation, Document):
            await self.db.execute(
                model.__table__.delete().where(model.user_id == user_id)
            )
        await self.db.execute(
            User.__table__.delete().where(User.id == user_id)
        )
        await self.db.flush()

    # ------------------------------------------------------------------
    # 账号删除一致性：文档批量隔离（复用 RAG-01 的 deleting 状态机）
    # ------------------------------------------------------------------

    async def mark_documents_deleting(self, user_id: int) -> list[int]:
        """把该用户**全部**文档标记为 deleting（条件更新），返回 document_id 列表。

        🔴 必须在任何外部清理之前调用，并且必须与调用方在同一个事务里提交：
          - 提交成功之后，文档不再被 Dense / Sparse / MMR / Rerank / Agent 检索；
          - 不允许被更新、不允许被重新索引回 ready；
          - 向量清理失败时，这些行就是恢复依据，绝不能提前物理删除。

        条件更新语义（CAS）：
          - 只改 status != deleting 的行，重复执行幂等；
          - version + 1，并发状态覆盖被数据库拒绝；
          - 不写 delete_token —— 文档级 fencing 属于 DocumentDeletionService，
            账号删除只负责「不可检索 + 不可更新 + 不可重新索引」。
        """
        document_ids = [
            int(x) for x in (await self.db.execute(
                select(Document.id).where(Document.user_id == user_id)
            )).scalars().all()
        ]
        if document_ids:
            await self.db.execute(
                update(Document)
                .where(
                    Document.user_id == user_id,
                    Document.status != STATUS_DELETING,
                )
                .values(
                    status=STATUS_DELETING,
                    version=Document.version + 1,
                    status_detail=None,
                )
                .execution_options(synchronize_session=False)
            )
            await self.db.flush()
        return document_ids

    async def get_document_status(self, document_id: int, user_id: int) -> str | None:
        """读取某篇文档当前状态；行不存在返回 None。

        🔴 用于「删除向量之前复核文档仍处于 deleting」：
          - None  → 行已被并发流程删除（对方已确认向量清理），本流程幂等跳过；
          - deleting → 可以继续清理向量；
          - 其它值 → 状态异常，必须停止，不得继续破坏性操作。
        """
        return (await self.db.execute(
            select(Document.status).where(
                Document.id == int(document_id),
                Document.user_id == int(user_id),
            )
        )).scalar_one_or_none()

    async def list_deleting_document_ids(self, user_id: int) -> list[int]:
        """该用户当前处于 deleting 的文档 id（提交结果不确定时用于重建内存隔离）。"""
        return [
            int(x) for x in (await self.db.execute(
                select(Document.id).where(
                    Document.user_id == int(user_id),
                    Document.status == STATUS_DELETING,
                )
            )).scalars().all()
        ]

    async def count_inflight_requests(self, user_id: int) -> int:
        """统计租约未过期的 processing 请求（正在执行）。

        保留旧语义供预览等只读场景使用；quiesce 改用
        classify_inflight_requests 做三态判定。
        """
        stmt = (
            select(func.count())
            .select_from(AgentRequest)
            .where(
                AgentRequest.user_id == user_id,
                AgentRequest.status == "processing",
                AgentRequest.lease_expires_at > func.now(),
            )
        )
        return int(await self.db.scalar(stmt) or 0)

    async def classify_inflight_requests(self, user_id: int) -> dict[str, int]:
        """永久删除 quiesce 的三态判定（第四阶段 / 缺口二）。

        🔴 关键修复：租约过期 **不等于** 任务已安全退出。
          - executing：processing 且 lease 未过期 → 心跳仍在续期，任务确实在跑 → 等待；
          - unknown：processing 但 lease 已过期 → 心跳停止，运行状态未知 →
            必须 fail closed，绝不能当作"不在途"继续清理；
          - 其余状态（completed / failed / recovery_required / cancelled /
            awaiting_confirmation）不占用执行写入，不计入。

        返回 {"executing": int, "unknown": int}。比较基准用数据库时间。
        """
        executing = await self.count_inflight_requests(user_id)
        unknown_stmt = (
            select(func.count())
            .select_from(AgentRequest)
            .where(
                AgentRequest.user_id == user_id,
                AgentRequest.status == "processing",
                AgentRequest.lease_expires_at <= func.now(),
            )
        )
        unknown = int(await self.db.scalar(unknown_stmt) or 0)
        return {"executing": int(executing), "unknown": unknown}

    async def count_preview(self, user_id: int) -> dict[str, int | None]:
        """删除影响预览：只统计能精确归属到该用户的行数。"""
        async def count(model) -> int:
            return int(await self.db.scalar(
                select(func.count()).select_from(model).where(model.user_id == user_id)
            ) or 0)

        return {
            "documents": await count(Document),
            "conversations": await count(Conversation),
            "agent_requests": await count(AgentRequest),
            "thread_execution": await count(ThreadExecution),
            # 下列外部存储计数由 Service 层补齐，无法可靠统计时为 None。
            "checkpoints": None,
            "vectors": None,
            "files": None,
            "redis_keys": None,
        }
