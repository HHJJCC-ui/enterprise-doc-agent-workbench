import logging

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from collections.abc import AsyncGenerator

from app.core.config import settings

db = settings.db

DATABASE_URL = URL.create(
    drivername="mysql+aiomysql",
    username=db.username,
    password=db.password.get_secret_value(),
    host=db.host,
    port=db.port,
    database=db.database,
    query={"charset": db.charset},
)

engine = create_async_engine(
    DATABASE_URL,
    # 由 DB_ECHO 控制，默认关闭（Task 14）。
    # 之前硬编码 True 会让每条 SQL 都打到日志，既刷屏也把文档正文写进日志。
    echo=db.echo,
    pool_pre_ping=True,
    pool_recycle=3600,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    autoflush=False,
    expire_on_commit=False,
)

logger = logging.getLogger(__name__)


async def verify_connection() -> None:
    """启动期探测：确认业务库可连通。

    Engine 在 import 时创建但不会立即连接（SQLAlchemy 惰性建连），
    所以必须在 lifespan 里做一次真实 SELECT 1，才能把"库还没起来"
    变成可重试的启动事件，而不是第一个业务请求才 500。
    """
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def close_engine() -> None:
    """释放业务库 Engine 持有的连接池；重复调用安全。"""
    await engine.dispose()
    logger.info("业务数据库连接池已关闭")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """为当前请求提供数据库会话。

    正常情况下：
        请求结束后关闭会话。

    发生异常时：
        显式回滚当前事务，再继续抛出异常。
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session

        except Exception:
            await session.rollback()
            raise
