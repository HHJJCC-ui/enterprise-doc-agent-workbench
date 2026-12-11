"""widen execution status columns for confirmation state

Revision ID: a28ae26f0e1b
Revises: 65cea296c180
Create Date: 2026-12-07 23:40:24.864050

为什么需要这次迁移
------------------
    新增的执行状态 `awaiting_confirmation` 有 21 个字符，
    而 `agent_requests.status` 与 `thread_execution.status` 都是 `varchar(20)`。
    MySQL 严格模式下会直接报 Data too long，非严格模式下会**静默截断**成
    `awaiting_confirmatio`（少一个 n）—— 两种结果都不能接受。

    与其把状态值缩写成 `awaiting_confirm`（16 字符）去迁就列宽，
    不如把列加宽到 32：状态机以后还会长，`varchar(20)` 本来就不够。

兼容性与回滚
------------
    - 加宽 varchar 是**非破坏性**变更：现有数据（idle / processing /
      recovery_required / completed / failed 等，最长 17 字符）全部不受影响；
    - 回滚：`varchar(32) -> varchar(20)`，仅当库里存在超过 20 字符的状态值时会失败。
      因此 downgrade 之前先主动检查，有残留就中止，避免被静默截断。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a28ae26f0e1b'
down_revision: Union[str, Sequence[str], None] = '65cea296c180'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 新列宽：够放 awaiting_confirmation(21) 并留余量
_NEW_LENGTH = 32
# 旧列宽
_OLD_LENGTH = 20


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "agent_requests", "status",
        existing_type=sa.String(length=_OLD_LENGTH),
        type_=sa.String(length=_NEW_LENGTH),
        existing_nullable=False,
        existing_server_default="processing",
    )
    op.alter_column(
        "thread_execution", "status",
        existing_type=sa.String(length=_OLD_LENGTH),
        type_=sa.String(length=_NEW_LENGTH),
        existing_nullable=False,
        existing_server_default="idle",
    )


def downgrade() -> None:
    """Downgrade schema.

    🔴 缩列之前必须确认没有超长状态值，否则 MySQL 会截断或直接报错。
       这里先主动检查，有残留就中止回滚，避免数据被静默破坏。
    """
    conn = op.get_bind()
    for table in ("agent_requests", "thread_execution"):
        rows = conn.execute(
            sa.text(
                f"SELECT COUNT(*) FROM {table} "
                f"WHERE CHAR_LENGTH(status) > :limit"
            ),
            {"limit": _OLD_LENGTH},
        ).scalar()
        if rows:
            raise RuntimeError(
                f"{table} 里还有 {rows} 行状态超过 {_OLD_LENGTH} 字符，"
                f"不能回滚到 varchar({_OLD_LENGTH})；请先清理 awaiting_confirmation 记录"
            )

    op.alter_column(
        "agent_requests", "status",
        existing_type=sa.String(length=_NEW_LENGTH),
        type_=sa.String(length=_OLD_LENGTH),
        existing_nullable=False,
        existing_server_default="processing",
    )
    op.alter_column(
        "thread_execution", "status",
        existing_type=sa.String(length=_NEW_LENGTH),
        type_=sa.String(length=_OLD_LENGTH),
        existing_nullable=False,
        existing_server_default="idle",
    )
