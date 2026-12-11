"""document_index_status

Revision ID: d2656b4708dd
Revises: 40a40abcc752
Create Date: 2026-10-19 16:49:28.393718

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd2656b4708dd'
down_revision: Union[str, Sequence[str], None] = '40a40abcc752'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """把 status 从「无意义的 active」升级为索引状态机。"""
    # 1) 只改默认值。
    #    只传 server_default -> Alembic 走 MySQLAlterDefault，生成：
    #        ALTER TABLE documents ALTER COLUMN status SET DEFAULT 'pending'
    #    🔴 不要传 nullable= / type_=，那会变成 MODIFY COLUMN（整列重定义）。
    op.alter_column("documents", "status", server_default="pending")

    # 2) 失败诊断信息。必须 nullable：成功时没有失败原因。
    op.add_column(
        "documents",
        sa.Column("status_detail", sa.String(length=500), nullable=True),
    )

    # 3) 历史数据。改默认值不会改已有行，必须显式 UPDATE。
    #    前提（本轮已核实）：库中只有 1 行且为 'active'，该文档没有任何向量。
    op.execute("UPDATE documents SET status = 'pending' WHERE status = 'active'")


def downgrade() -> None:
    """回退到「只有 active」的旧语义。

    ⚠️ 有损：ready / failed 与 status_detail 的信息会丢失。
    """
    op.execute(
        "UPDATE documents SET status = 'active' "
        "WHERE status IN ('pending', 'ready', 'failed')"
    )
    op.drop_column("documents", "status_detail")
    op.alter_column("documents", "status", server_default="active")
