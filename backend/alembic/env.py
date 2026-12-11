
import asyncio
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# 让 Alembic 能 import 项目包
# env.py 位于 backend/alembic/env.py
# parents[0] = backend/alembic
# parents[1] = backend

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.base import Base  # noqa: E402
# 只加载数据库配置：迁移不该依赖 LLM / Embedding / Rerank / JWT 密钥。
from app.db.migration_config import DATABASE_URL  # noqa: E402
import app.models  # noqa: E402

# 必须 import 每一个 Model！
# app/models/__init__.py 里只有 docstring，不会自动注册子模块。
# 漏了模型导入，Base.metadata 可能不完整，导致 autogenerate 误生成 drop_table。

config = context.config

# 从统一配置注入数据库 URL
# render_as_string(hide_password=False)：保留真实密码
# replace("%", "%%")：转义 configparser 的百分号

config.set_main_option(
    "sqlalchemy.url",
    DATABASE_URL.render_as_string(hide_password=False).replace("%", "%%"),
)

# 配置日志
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# autogenerate 的比对目标
target_metadata = Base.metadata


def include_object(
    object,
    name,
    type_,
    reflected,
    compare_to,
):
    """排除 LangGraph Checkpointer 管理的 checkpoint 表。"""
    if type_ == "table" and name.startswith("checkpoint"):
        return False

    return True


def run_migrations_offline() -> None:
    """Run migrations in offline mode."""
    url = config.get_main_option("sqlalchemy.url")

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """执行在线数据库迁移。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """创建异步 Engine 并执行迁移。"""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in online mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
