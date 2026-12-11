"""Alembic 专用数据库配置。

为什么单独存在：
    app.core.config.Settings 把 LLM / Embedding / Rerank / JWT 密钥都声明为必填，
    这是**应用运行时**的正确约束；但执行数据库迁移不该被迫配置模型服务密钥。
    本模块只读取 DB_* 与 backend/.env 中的数据库项，不导入全局 Settings，
    也不提供任何占位密钥 —— 缺 DB_PASSWORD 依旧明确报错。

    注意：这里不削弱运行时校验，app.main 仍通过完整 Settings 加载。
"""
from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

# 与 app.core.config 的 BACKEND_DIR 推导方式一致（parents[2] = backend/）。
BACKEND_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BACKEND_DIR / ".env"


class MigrationDatabaseSettings(BaseSettings):
    """仅数据库项；环境变量名保持 DB_* 兼容。"""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        env_prefix="DB_",
        env_ignore_empty=True,
        case_sensitive=False,
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 3306
    username: str = "root"
    password: SecretStr
    database: str = "ai_project"
    charset: str = "utf8mb4"


def build_migration_url() -> URL:
    """构造与 app.db.session.DATABASE_URL 等价的连接串。"""
    db = MigrationDatabaseSettings()
    return URL.create(
        drivername="mysql+aiomysql",
        username=db.username,
        password=db.password.get_secret_value(),
        host=db.host,
        port=db.port,
        database=db.database,
        query={"charset": db.charset},
    )


DATABASE_URL = build_migration_url()
