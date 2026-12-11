"""create conversations

Revision ID: 019dc1fdb82a
Revises: 8085946370dd
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "019dc1fdb82a"
down_revision: Union[str, Sequence[str], None] = "8085946370dd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.String(length=150), nullable=False),
        sa.Column("title", sa.String(length=100), server_default="新对话", nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_conversations"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name="fk_conversations_user_id_users", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("thread_id", name="uq_conversations_thread_id"),
    )
    op.create_index("ix_conversations_user_id", "conversations", ["user_id"], unique=False)
    # thread_id 的 UniqueConstraint 已自带唯一索引，不必再单独 create_index


def downgrade() -> None:
    op.drop_table("conversations")
