"""documents 表的数据访问。

RAG-01 新增的全部方法都是**条件更新（CAS）**：
    - 任何会改变文档状态 / 内容的写入都必须带 version 条件；
    - rowcount == 1 才算成功；
    - 破坏性操作（删行）必须同时匹配 id + user_id + status='deleting'
      + delete_token + version —— 任何一项不匹配都立即停止。

🔴 为什么用 Core update()/delete() 而不是 ORM 对象赋值：
    ORM 赋值是「读出来再无条件写回去」，并发下会互相覆盖状态。
    条件更新把「判断」和「写入」压进同一条 SQL，由数据库保证原子性。
"""
from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy import inspect as sa_inspect

from app.models.document import (
    STATUS_DELETING,
    Document,
)
from app.repositories.base import BaseRepository

# 允许通过 CAS 更新的字段（排除主键）。
_UPDATABLE_FIELDS = frozenset(
    {
        attribute.key
        for attribute in sa_inspect(Document).column_attrs
    }
    - {"id"}
)


# 定义文档 Repository
class DocumentRepository(BaseRepository[Document]):  # 继承 BaseRepository
    model = Document

    # 查询某个用户创建的文档列表
    async def list_by_user(
            self,
            *,
            user_id: int,
            skip: int = 0,
            limit: int = 50,
    ) -> list[Document]:
        stmt = (
            select(Document).
            where(Document.user_id == user_id).
            order_by(Document.id.desc()).
            offset(skip).
            limit(limit)
        )

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # 查询某个用户的单篇文档
    async def get_for_user(
            self,
            document_id: int,
            user_id: int,
    ) -> Document | None:
        stmt = (
            select(Document).
            where(Document.id == document_id,Document.user_id ==user_id)
        )

        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # RAG-01：删除状态机所需的只读快照与条件更新
    # ------------------------------------------------------------------

    async def get_deletion_state(
            self,
            document_id: int,
            user_id: int,
    ) -> dict | None:
        """读取删除流程需要的字段快照（纯数据，不返回 ORM 对象）。

        🔴 为什么不用 ORM 对象：回滚 / 提交结果不确定之后，ORM 对象可能已过期，
           在异步上下文里访问过期属性会触发同步 IO（MissingGreenlet）。
           恢复与「提交结果不确定」判定必须能随时重新读取持久化状态，
           所以走 Core select 取标量列。
        """
        stmt = (
            select(
                Document.id,
                Document.user_id,
                Document.status,
                Document.version,
                Document.storage_path,
                Document.delete_token,
                Document.delete_attempts,
                Document.status_detail,
            )
            .where(Document.id == document_id, Document.user_id == user_id)
        )
        row = (await self.db.execute(stmt)).first()
        if row is None:
            return None
        return {
            "id": int(row[0]),
            "user_id": int(row[1]),
            "status": row[2],
            "version": int(row[3]),
            "storage_path": row[4],
            "delete_token": row[5],
            "delete_attempts": int(row[6]),
            "status_detail": row[7],
        }

    async def list_deleting_states(self, limit: int = 500) -> list[dict]:
        """列出所有处于删除中（未完成）的文档快照 —— 恢复流程的入口。"""
        stmt = (
            select(
                Document.id,
                Document.user_id,
                Document.status,
                Document.version,
                Document.storage_path,
                Document.delete_token,
                Document.delete_attempts,
                Document.status_detail,
            )
            .where(Document.status == STATUS_DELETING)
            .order_by(Document.id.asc())
            .limit(limit)
        )
        rows = (await self.db.execute(stmt)).all()
        return [
            {
                "id": int(row[0]),
                "user_id": int(row[1]),
                "status": row[2],
                "version": int(row[3]),
                "storage_path": row[4],
                "delete_token": row[5],
                "delete_attempts": int(row[6]),
                "status_detail": row[7],
            }
            for row in rows
        ]

    async def cas_mark_deleting(
            self,
            *,
            document_id: int,
            user_id: int,
            expected_version: int,
            token: str,
    ) -> bool:
        """把文档标记为删除中（第一阶段）。

        条件：id + user_id + version 匹配，且当前**不是** deleting。
        - 归属不匹配 / 行不存在 → False（对外统一按「文档不存在」处理，
          不允许通过差异探测别人的文档）；
        - version 不匹配 → False（并发状态覆盖被拒绝）；
        - 已是 deleting → False（由 cas_takeover_deleting 处理）。
        """
        stmt = (
            update(Document)
            .where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.version == expected_version,
                Document.status != STATUS_DELETING,
            )
            .values(
                status=STATUS_DELETING,
                delete_token=token,
                delete_attempts=Document.delete_attempts + 1,
                version=Document.version + 1,
                status_detail=None,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def cas_takeover_deleting(
            self,
            *,
            document_id: int,
            user_id: int,
            token: str,
    ) -> bool:
        """接管一个已处于删除中的文档（重复提交 / 恢复 / 重试）。

        条件：id + user_id 匹配，且 status == deleting。
        接管会改写 delete_token —— 旧执行者的令牌立即失效，
        它后续的删向量 / 删行 / 写留痕都会被条件更新拒绝。
        """
        stmt = (
            update(Document)
            .where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.status == STATUS_DELETING,
            )
            .values(
                delete_token=token,
                delete_attempts=Document.delete_attempts + 1,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def cas_record_delete_error(
            self,
            *,
            document_id: int,
            user_id: int,
            token: str,
            detail: str,
    ) -> bool:
        """写删除失败留痕（只写阶段 + 异常类型，绝不写异常原文）。

        🔴 绝不改 status：删除中的文档永远不能回到可检索状态。
        """
        stmt = (
            update(Document)
            .where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.status == STATUS_DELETING,
                Document.delete_token == token,
            )
            .values(status_detail=detail[:500])
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def cas_final_delete(
            self,
            *,
            document_id: int,
            user_id: int,
            token: str,
            expected_version: int,
    ) -> bool:
        """第四阶段：物理删除文档行。

        条件必须同时满足：id + user_id + status == deleting
        + delete_token + version。任一不匹配 → 不删（返回 False），
        调用方必须停止，不得继续任何破坏性操作。
        """
        stmt = (
            delete(Document)
            .where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.status == STATUS_DELETING,
                Document.delete_token == token,
                Document.version == expected_version,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def cas_update_fields(
            self,
            *,
            document_id: int,
            user_id: int,
            expected_version: int,
            fields: dict,
    ) -> bool:
        """带版本与状态条件的字段更新（更新 / 重新索引回填共用）。

        🔴 status != deleting 是硬条件：删除中的文档**永远**不能被
           重新标记为 pending / ready / failed。
        """
        invalid = set(fields) - _UPDATABLE_FIELDS
        if invalid:
            raise ValueError(f"不允许更新字段：{', '.join(sorted(invalid))}")

        values = dict(fields)
        values["version"] = Document.version + 1
        stmt = (
            update(Document)
            .where(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.version == expected_version,
                Document.status != STATUS_DELETING,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)
