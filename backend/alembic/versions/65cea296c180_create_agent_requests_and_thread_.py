"""create agent_requests and thread_execution

Revision ID: 65cea296c180
Revises: 019dc1fdb82a
Create Date: 2026-11-12 16:05:52.279204

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = '65cea296c180'
down_revision: Union[str, Sequence[str], None] = '019dc1fdb82a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_requests",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("thread_id", sa.String(length=150), nullable=False),
        sa.Column("question_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="processing", nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("answer", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("sources", sa.JSON(), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_requests"),
        sa.UniqueConstraint("user_id", "request_id", name="uq_agent_requests_user_request"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name="fk_agent_requests_user_id_users", ondelete="CASCADE",
        ),
    )
    op.create_index("ix_agent_requests_expires", "agent_requests", ["expires_at"])
    op.create_index("ix_agent_requests_thread", "agent_requests", ["thread_id", "created_at"])

    op.create_table(
        "thread_execution",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.String(length=150), nullable=False),
        sa.Column("active_request_id", sa.String(length=64), nullable=True),
        sa.Column("owner_id", sa.String(length=64), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="idle", nullable=False),
        sa.Column("acquired_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_thread_execution"),
        sa.UniqueConstraint("user_id", "thread_id", name="uq_thread_execution_user_thread"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name="fk_thread_execution_user_id_users", ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    # 不写 drop_index：MySQL 外键依赖索引，先删索引会报 1553。
    # drop_table 会连带删除该表上的索引与外键。
    op.drop_table("thread_execution")
    op.drop_table("agent_requests")
