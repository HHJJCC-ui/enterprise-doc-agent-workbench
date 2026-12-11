"""add users.is_admin / users.is_active

Revision ID: b7f1c3d9e2a4
Revises: a28ae26f0e1b
Create Date: 2026-12-08 12:45:00

背景
----
    管理员身份从环境变量白名单迁移到数据库：
        users.is_admin   是否为管理员（默认 0）
        users.is_active  是否有效（默认 1；逻辑删除置 0）

兼容性
------
    - 两个字段都有 NOT NULL + 服务器默认值，历史用户自动回填为
      普通用户 / 有效用户，不需要数据迁移脚本；
    - 不修改、不删除任何已有列，历史业务数据保留；
    - downgrade 只删除这两个新增列，不触碰 users 其他字段。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7f1c3d9e2a4"
down_revision: Union[str, Sequence[str], None] = "a28ae26f0e1b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_admin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "is_active")
    op.drop_column("users", "is_admin")
