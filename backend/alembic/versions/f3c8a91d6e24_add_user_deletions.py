"""add user_deletions (永久删除任务留痕)

Revision ID: f3c8a91d6e24
Revises: b7f1c3d9e2a4
Create Date: 2026-12-08 16:30:00

背景
----
    永久删除用户会物理删除 users 行并级联 documents / conversations /
    agent_requests / thread_execution。若把“删除状态”写在 users 行上，
    状态会随行消失，失败后既无法留痕也无法重试。

    因此新增独立表 user_deletions：
      - 无外键指向 users（任务记录必须在用户行消失后继续存在）；
      - user_id / username 只是删除当时的快照；
      - payload 保存归属清单（document_ids / thread_ids / storage_paths），
        必须在删除 users 行之前采集；
      - status / stage / last_error 用于失败留痕与幂等重试；
      - owner_token 记录当前执行者，配合条件 UPDATE（CAS）防止
        多个执行者同时处理同一任务。

未完成任务防重（MEDIUM-5）
----
    active_lock 生成列 + 唯一索引实现“一个用户最多一个未完成任务”：
      - MySQL（含 9.x）不支持部分唯一索引，生成列是标准等价实现；
      - in_progress / failed 时 active_lock = user_id，第二条未完成
        任务触发 1062；completed 时为 NULL（唯一索引允许多个 NULL），
        不影响历史已完成任务。
    🔴 本迁移只在隔离测试库（ai_project_del_test）验证过；
       真实库 ai_project 的升级由用户本人执行（本轮明确禁止触碰真实库）。

兼容性
------
    - 新表，不修改任何已有表，历史数据不受影响；
    - downgrade 只删除该表。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f3c8a91d6e24"
down_revision: Union[str, Sequence[str], None] = "b7f1c3d9e2a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_deletions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=50), nullable=False),
        sa.Column(
            "status", sa.String(length=20), nullable=False,
            server_default=sa.text("'in_progress'"),
        ),
        sa.Column(
            "stage", sa.String(length=20), nullable=False,
            server_default=sa.text("'collect'"),
        ),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("owner_token", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False,
            server_default=sa.text("now()"),
        ),
        # MEDIUM-5：未完成任务防重。STORED 生成列由数据库按 status 自动维护，
        # ORM 层不映射（见 app/models/user_deletion.py）。
        sa.Column(
            "active_lock", sa.BigInteger(),
            sa.Computed(
                "IF(`status` IN ('in_progress','failed'), `user_id`, NULL)",
                persisted=True,
            ),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_user_deletions"),
        sa.UniqueConstraint("active_lock", name="uq_user_deletions_active_lock"),
    )
    op.create_index(
        "ix_user_deletions_user_status", "user_deletions",
        ["user_id", "status"], unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_user_deletions_user_status", table_name="user_deletions")
    op.drop_table("user_deletions")
