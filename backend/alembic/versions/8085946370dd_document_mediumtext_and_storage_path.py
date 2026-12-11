"""documents.content -> MEDIUMTEXT，新增 storage_path

为什么两个改动合成一个迁移：
    它们服务同一个需求（上传大文件并能重新索引），都只碰 documents 表。
    拆开只会让迁移链更长、往返测试跑两遍；合并回退时两件事一起退，
    但它们本来就该一起回退（没有 MEDIUMTEXT，storage_path 也没有意义）。

Revision ID: <用 alembic 生成的值，不要手写>
Revises: d2656b4708dd
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "8085946370dd"
down_revision = "d2656b4708dd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1) TEXT(65535 字节) -> MEDIUMTEXT(16 MiB)
    #    实测：TEXT 连 60000 个中文字符都存不下（Data too long），
    #    而上传上限是 20 MiB 文件 —— 不改列宽，上传必然 500。
    #    existing_type 必须传：不传的话 Alembic 会退化成"重定义整列"，
    #    把没写的属性（默认值 / 注释 / 字符集）一起清掉。
    op.alter_column(
        "documents",
        "content",
        existing_type=sa.Text(),
        type_=mysql.MEDIUMTEXT(),
        existing_nullable=False,
    )

    # 2) 记录原文件位置，供 reindex 重新解析（JSON 建的文档为 NULL）
    op.add_column(
        "documents",
        sa.Column("storage_path", sa.String(length=500), nullable=True),
    )


def downgrade() -> None:
    # 逆序：先删列，再改回 TEXT（Alembic 迁移的固定纪律）
    # ⚠️ 若已有正文超过 64 KiB，本降级会失败（已实测）：
    #    pymysql.err.DataError: (1406, "Data too long for column 'content' at row 1")
    #    真要降级必须先清空或截断超限行 —— 这不是可以"随手回退"的迁移。
    op.drop_column("documents", "storage_path")
    op.alter_column(
        "documents",
        "content",
        existing_type=mysql.MEDIUMTEXT(),
        type_=sa.Text(),
        existing_nullable=False,
    )
