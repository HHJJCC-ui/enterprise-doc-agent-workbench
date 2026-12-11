"""add document deletion state (RAG-01)

Revision ID: 9d4e2f7a1c63
Revises: f3c8a91d6e24
Create Date: 2026-12-10 10:00:00

背景
----
    RAG-01：文档删除流程「先删 Milvus 向量，再提交 MySQL 事务」。
    一旦 MySQL 提交失败（或进程在两步之间退出），数据库仍认为文档正常，
    但它的向量已经被删除 —— 文档显示 ready 却永远检索不到，且无法恢复。

    修复需要三件现有结构无法表达的东西：

      1. 「删除处理中」这一状态。documents.status 原本只有
         pending / ready / failed，没有 deleting；
      2. 乐观锁版本号。删除与重新索引 / 更新并发时，必须能条件更新
         （CAS），不能无条件覆盖数据库状态；
      3. 执行者 fencing 令牌。并发删除请求、恢复流程、重试可能同时处理
         同一文档，必须只有一个执行者可以继续破坏性操作。

    为什么**不**新建 document_deletions 任务表：
      documents 行本身就是恢复依据 —— 最终删行只发生在「向量已确认清理」
      之后；删行失败时行仍然存在且 status='deleting'，恢复流程可以直接
      从这一行继续。独立任务表在这里只会多一次跨表一致性负担。
      账号永久删除之所以需要独立表（user_deletions），是因为 users 行会被
      物理删除，状态无法留在行上；documents 的最终删行是最后一步，不存在
      这个问题。

字段变化
--------
    version         INT NOT NULL DEFAULT 1   —— 乐观锁版本号
    delete_token    VARCHAR(64) NULL         —— 删除执行者 fencing 令牌
    delete_attempts INT NOT NULL DEFAULT 0   —— 删除尝试次数（可观测）

兼容性
------
    - 只新增列，不修改 / 删除任何已有列，历史数据不受影响；
    - 三个新列都有 server_default，已存在行无需回填；
    - 不新增索引：删除流程按主键 + user_id 定位，已有 ix_documents_user_id 足够；
    - downgrade 只删除这三个列（会丢失进行中删除任务的恢复依据，
      执行 downgrade 前必须确认没有 status='deleting' 的行）。

🔴 本迁移只在隔离测试库（ai_project_del_test）验证；真实库升级由用户本人执行。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "9d4e2f7a1c63"
down_revision: Union[str, Sequence[str], None] = "f3c8a91d6e24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.add_column(
        "documents",
        sa.Column("delete_token", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column(
            "delete_attempts", sa.Integer(), nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("documents", "delete_attempts")
    op.drop_column("documents", "delete_token")
    op.drop_column("documents", "version")
