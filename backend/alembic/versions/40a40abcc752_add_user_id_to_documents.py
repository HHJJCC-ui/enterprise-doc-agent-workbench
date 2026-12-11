"""add user_id to documents

Revision ID: 40a40abcc752
Revises: ea3e1c575d53
Create Date: 2026-10-14 13:25:35.511228

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '40a40abcc752'
down_revision: Union[str, Sequence[str], None] = 'ea3e1c575d53'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 外键必须显式命名。
#   autogenerate 对新增外键一律渲染成 None，MySQL 会替我们自动命名成 documents_ibfk_1。
#   upgrade 能蒙混过去，但 downgrade 会变成 DROP FOREIGN KEY None → AssertionError。
#   显式命名后，升级与回滚都精确可控。
FK_NAME = "fk_documents_user_id_users"


def upgrade() -> None:
    """Upgrade schema."""
    # 1. 加列。documents 当前 0 行，可以直接 NOT NULL。
    #    若表里有数据：先 nullable=True → 回填 → 再 alter 成 NOT NULL。
    op.add_column('documents', sa.Column('user_id', sa.Integer(), nullable=False))
    # 2. 建索引（列表查询永远按 user_id 过滤）
    op.create_index(op.f('ix_documents_user_id'), 'documents', ['user_id'], unique=False)
    # 3. 建外键（名字显式给出，不再用 None）
    op.create_foreign_key(
        FK_NAME,
        'documents', 'users',
        ['user_id'], ['id'],
        ondelete='CASCADE',
    )


def downgrade() -> None:
    """Downgrade schema."""
    # 顺序不可颠倒：外键依赖索引，索引依赖列
    op.drop_constraint(FK_NAME, 'documents', type_='foreignkey')
    op.drop_index(op.f('ix_documents_user_id'), table_name='documents')
    op.drop_column('documents', 'user_id')
