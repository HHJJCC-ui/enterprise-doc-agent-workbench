"""永久删除依赖表的 Schema Readiness 检查（第五阶段 / HIGH-2）。

背景
----
    真实库 `ai_project` 可能尚未应用迁移 f3c8a91d6e24（user_deletions 不存在）。
    任何依赖该表的管理操作都必须返回明确的 503 维护错误，而不是：
      - 让 ProgrammingError 冒泡成通用 500；
      - 或把“缺表”误判成“没有活动删除任务”继续执行。

边界
----
    - 只把「明确缺表（MySQL 1146）」与「连接不可用」映射成 503；
    - 其他数据库异常（语法、权限、约束等）原样抛出，不伪装成迁移问题；
    - 错误消息不含 SQL、连接串、库名或密码；
    - GET 用户列表等不依赖该表的只读能力不受影响。
"""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, ProgrammingError

logger = logging.getLogger(__name__)

# MySQL 缺表错误码（ER_NO_SUCH_TABLE）
_MYSQL_MISSING_TABLE = 1146
# 连接不可用：无法连接 / 连接丢失 / 主机不可达 / 连接被拒绝 / 超时
_MYSQL_CONNECTION_ERRORS = {2002, 2003, 2005, 2006, 2013, 2014, 2055}

SCHEMA_NOT_READY_MESSAGE = (
    "账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员"
)


class DeletionSchemaNotReady(RuntimeError):
    """依赖表缺失或数据库连接不可用；调用方必须转成 503。"""


def _mysql_errno(exc: BaseException) -> int | None:
    """从 SQLAlchemy / DBAPI 异常中提取 MySQL errno；取不到返回 None。"""
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None)
    if args:
        try:
            return int(args[0])
        except (TypeError, ValueError):
            return None
    return None


def is_missing_table(exc: BaseException) -> bool:
    return _mysql_errno(exc) == _MYSQL_MISSING_TABLE


def is_connection_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, InterfaceError):
        return True
    errno = _mysql_errno(exc)
    return errno in _MYSQL_CONNECTION_ERRORS


async def ensure_schema_ready(db) -> None:
    """在依赖 user_deletions 的操作前做一次轻量只读探测。

    🔴 只读：`SELECT 1 ... LIMIT 1`，不写任何数据。
       db 为 None（单元测试 Fake）时跳过。
    """
    if db is None:
        return
    try:
        await db.execute(text("SELECT 1 FROM user_deletions LIMIT 1"))
    except (ProgrammingError, OperationalError, DBAPIError) as exc:
        if is_missing_table(exc) or is_connection_unavailable(exc):
            logger.error(
                "永久删除依赖表不可用 | errno=%s type=%s",
                _mysql_errno(exc), type(exc).__name__,
            )
            raise DeletionSchemaNotReady(SCHEMA_NOT_READY_MESSAGE) from exc
        # 其他 DB 错误不是“迁移未就绪”，必须原样暴露给上层处理。
        raise
