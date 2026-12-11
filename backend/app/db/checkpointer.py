"""LangGraph checkpointer 的连接池（
与 app/db/session.py 的 SQLAlchemy AsyncEngine 是两套独立的池：
    session.py      → 业务表（users / documents / conversations），SQLAlchemy ORM
    checkpointer.py → 4 张 checkpoint* 表，langgraph-checkpoint-mysql 走原生 aiomysql
刻意不合并：第三方 saver 只接受 aiomysql.Connection，拿不到 AsyncSession。
"""
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import quote_plus

import aiomysql
from langgraph.checkpoint.mysql.aio import AIOMySQLSaver
from langgraph.checkpoint.mysql import base as _mysql_checkpoint_base

from app.core.config import settings
from app.db.retry import retry_db_startup

#创建日志记录器
logger = logging.getLogger(__name__)

#创建常量来表示MYSQL最小连接数和最大连接数
POOL_MIN_SIZE = 2


# ==================== MySQL Collation 兼容补丁 ====================
# 根因（不是 conversations.thread_id）：
#   langgraph-checkpoint-mysql 的 SELECT_SQL 用 JSON_TABLE 展开 checkpoint JSON，
#   其 channel 列只声明 CHARACTER SET utf8mb4，没有 COLLATE。MySQL 8/9 会把它
#   固定成 utf8mb4_0900_ai_ci；而 checkpoint_blobs 若随数据库默认继承
#   utf8mb4_unicode_ci，JOIN channel/version 时就会报 1267。
#
# 性能方案：
#   只给派生列加 COLLATE，让 checkpoint_blobs.channel/version 保持裸列，
#   使 PRIMARY(thread_id, checkpoint_ns_hash, channel, version) 四段都能参与
#   index lookup。目标排序规则来自当前库 checkpoint_blobs 的实际列定义；
#   不 ALTER 第三方表，也不改库默认排序规则。
#
# 🔴 fail-closed：依赖升级 / SQL 骨架变化 / 列排序规则缺失时必须抛错，
#    不允许带着未修复 SQL 运行。

_RAW_CHANNEL_JOIN = "on bl.channel = channel_versions.channel"
_RAW_VERSION_JOIN = "and bl.version = channel_versions.version"

# raw regex 用负向前瞻区分“裸列比较”与“已加 COLLATE 的比较”。
_RAW_CHANNEL_RE = re.compile(
    r"on bl\.channel = channel_versions\.channel(?!\s+COLLATE)"
)
_RAW_VERSION_RE = re.compile(
    r"and bl\.version = channel_versions\.version(?!\s+COLLATE)"
)
_PATCHED_CHANNEL_RE = re.compile(
    r"on bl\.channel = channel_versions\.channel COLLATE ([A-Za-z0-9_]+)"
)
_PATCHED_VERSION_RE = re.compile(
    r"and bl\.version = channel_versions\.version COLLATE ([A-Za-z0-9_]+)"
)
_COLLATION_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

# 这些是“补丁依赖的查询骨架”。只替换两个 JOIN 片段，但骨架变化时必须失败，
# 避免依赖升级后补丁看似成功、实际语义已经漂移。
_REQUIRED_SQL_MARKERS = (
    "from checkpoints, json_table(",
    "json_keys(checkpoint, '$.channel_versions')",
    "channel VARCHAR(150) CHARACTER SET utf8mb4 PATH '$'",
    "inner join checkpoint_blobs bl",
    "where bl.thread_id = checkpoints.thread_id",
    "and bl.checkpoint_ns_hash = checkpoints.checkpoint_ns_hash",
    "and channel_versions.thread_id = checkpoints.thread_id",
    "and channel_versions.checkpoint_ns_hash = checkpoints.checkpoint_ns_hash",
    "and channel_versions.checkpoint_id = checkpoints.checkpoint_id",
    "from checkpoints {WHERE}",
)


class CheckpointSQLPatchError(RuntimeError):
    """第三方 Checkpointer SQL 或列排序规则与当前补丁不兼容。"""


def _validate_collation_name(collation: object, label: str) -> str:
    if not isinstance(collation, str) or not _COLLATION_NAME_RE.fullmatch(collation):
        raise CheckpointSQLPatchError(f"{label} 排序规则名称非法")
    return collation


def _validate_query_skeleton(sql: object) -> None:
    if not isinstance(sql, str) or not sql.strip():
        raise CheckpointSQLPatchError("Checkpointer SELECT_SQL 为空或类型非法")
    if sql.count("{WHERE}") != 2:
        raise CheckpointSQLPatchError(
            "Checkpointer SELECT_SQL 的 {WHERE} 占位符数量异常："
            f"{sql.count('{WHERE}')} != 2"
        )
    if "LIMIT" in sql:
        raise CheckpointSQLPatchError(
            "Checkpointer SELECT_SQL 结构不兼容：基础 SQL 不应包含 LIMIT；"
            "LIMIT 由 aget_tuple 按需追加"
        )
    for marker in _REQUIRED_SQL_MARKERS:
        count = sql.count(marker)
        if count != 1:
            raise CheckpointSQLPatchError(
                "Checkpointer SELECT_SQL 结构不兼容："
                f"片段 {marker!r} 出现 {count} 次，预期 1 次"
            )


def _patched_fragments(channel_collation: str, version_collation: str) -> tuple[str, str]:
    return (
        f"on bl.channel = channel_versions.channel COLLATE {channel_collation}",
        f"and bl.version = channel_versions.version COLLATE {version_collation}",
    )


def _validate_patched_query(
    patched: str,
    previous_sql: str,
    previous_channel_fragment: str,
    previous_version_fragment: str,
    channel_collation: str,
    version_collation: str,
) -> None:
    if len(_RAW_CHANNEL_RE.findall(patched)) != 0:
        raise CheckpointSQLPatchError("Checkpointer SELECT_SQL 补丁后仍残留原始 channel JOIN")
    if len(_RAW_VERSION_RE.findall(patched)) != 0:
        raise CheckpointSQLPatchError("Checkpointer SELECT_SQL 补丁后仍残留原始 version JOIN")

    channel_matches = list(_PATCHED_CHANNEL_RE.finditer(patched))
    version_matches = list(_PATCHED_VERSION_RE.finditer(patched))
    if len(channel_matches) != 1 or channel_matches[0].group(1) != channel_collation:
        raise CheckpointSQLPatchError(
            "Checkpointer SELECT_SQL 的 channel COLLATE 片段异常"
        )
    if len(version_matches) != 1 or version_matches[0].group(1) != version_collation:
        raise CheckpointSQLPatchError(
            "Checkpointer SELECT_SQL 的 version COLLATE 片段异常"
        )
    if patched.count("COLLATE ") != 2:
        raise CheckpointSQLPatchError("Checkpointer SELECT_SQL 的 COLLATE 数量异常")
    if patched.count("LIMIT") != previous_sql.count("LIMIT"):
        raise CheckpointSQLPatchError("Checkpointer SELECT_SQL 的 LIMIT 被意外修改")

    stripped_previous = previous_sql.replace(previous_channel_fragment, "", 1).replace(
        previous_version_fragment, "", 1
    )
    stripped_patched = patched.replace(
        _patched_fragments(channel_collation, version_collation)[0], "", 1
    ).replace(_patched_fragments(channel_collation, version_collation)[1], "", 1)
    if stripped_previous != stripped_patched:
        raise CheckpointSQLPatchError(
            "Checkpointer SELECT_SQL 补丁修改了 JOIN 之外的 SQL，拒绝继续"
        )


def patch_checkpoint_select_sql(
    sql: str,
    channel_collation: str,
    version_collation: str,
) -> str:
    """按实际列排序规则给派生侧加 COLLATE；精确、幂等、可验证。

    - raw SQL -> 目标补丁；
    - 已按目标排序规则补丁 -> 原样返回；
    - 已按其他排序规则补丁 -> 只改这两个片段；
    - 缺失/重复/混合补丁、骨架变化 -> CheckpointSQLPatchError。
    """
    _validate_query_skeleton(sql)
    channel_collation = _validate_collation_name(channel_collation, "channel")
    version_collation = _validate_collation_name(version_collation, "version")

    raw_channel_count = len(_RAW_CHANNEL_RE.findall(sql))
    raw_version_count = len(_RAW_VERSION_RE.findall(sql))
    channel_matches = list(_PATCHED_CHANNEL_RE.finditer(sql))
    version_matches = list(_PATCHED_VERSION_RE.finditer(sql))

    new_channel_fragment, new_version_fragment = _patched_fragments(
        channel_collation, version_collation
    )

    if raw_channel_count == 1 and raw_version_count == 1:
        if channel_matches or version_matches:
            raise CheckpointSQLPatchError(
                "Checkpointer SELECT_SQL 同时存在原始与已补丁 JOIN，拒绝重复处理"
            )
        patched = sql.replace(_RAW_CHANNEL_JOIN, new_channel_fragment, 1)
        patched = patched.replace(_RAW_VERSION_JOIN, new_version_fragment, 1)
        _validate_patched_query(
            patched, sql, _RAW_CHANNEL_JOIN, _RAW_VERSION_JOIN,
            channel_collation, version_collation,
        )
        return patched

    if (
        raw_channel_count == 0
        and raw_version_count == 0
        and len(channel_matches) == 1
        and len(version_matches) == 1
    ):
        old_channel_collation = channel_matches[0].group(1)
        old_version_collation = version_matches[0].group(1)
        old_channel_fragment, old_version_fragment = _patched_fragments(
            old_channel_collation, old_version_collation
        )
        if (old_channel_collation, old_version_collation) == (
            channel_collation, version_collation
        ):
            _validate_patched_query(
                sql, sql, old_channel_fragment, old_version_fragment,
                channel_collation, version_collation,
            )
            return sql

        patched = sql.replace(old_channel_fragment, new_channel_fragment, 1)
        patched = patched.replace(old_version_fragment, new_version_fragment, 1)
        _validate_patched_query(
            patched, sql, old_channel_fragment, old_version_fragment,
            channel_collation, version_collation,
        )
        return patched

    raise CheckpointSQLPatchError(
        "Checkpointer SELECT_SQL 不兼容："
        f"channel raw={raw_channel_count}, version raw={raw_version_count}, "
        f"channel patched={len(channel_matches)}, version patched={len(version_matches)}"
    )


_SQL_PATCH_COLLATION_CACHE: dict[str, tuple[str, str]] = {}


def _reset_checkpoint_sql_collation_cache() -> None:
    """仅供集成测试在 ALTER 列排序规则后刷新缓存。"""
    _SQL_PATCH_COLLATION_CACHE.clear()


async def _resolve_checkpoint_column_collations(
    *, force_refresh: bool = False
) -> tuple[str, str]:
    """读取 checkpoint_blobs.channel/version 的实际排序规则。

    表尚不存在时使用数据库默认排序规则：官方 setup 建表不写 COLLATE，
    会继承 database default。
    """
    database = settings.db.database
    if not force_refresh and database in _SQL_PATCH_COLLATION_CACHE:
        return _SQL_PATCH_COLLATION_CACHE[database]

    if _pool is not None:
        async with _pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COLUMN_NAME, COLLATION_NAME "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'checkpoint_blobs' "
                    "AND COLUMN_NAME IN ('channel', 'version')"
                )
                rows = await cur.fetchall()
                if not rows:
                    await cur.execute("SELECT @@collation_database")
                    default = (await cur.fetchone())[0]
                    result = (default, default)
                else:
                    by_name = {row[0]: row[1] for row in rows}
                    if set(by_name) != {"channel", "version"} or any(
                        value is None for value in by_name.values()
                    ):
                        raise CheckpointSQLPatchError(
                            "checkpoint_blobs.channel/version 排序规则缺失或不完整"
                        )
                    result = (str(by_name["channel"]), str(by_name["version"]))
    else:
        conn = await aiomysql.connect(
            host=settings.db.host,
            port=settings.db.port,
            user=settings.db.username,
            password=settings.db.password.get_secret_value(),
            db=settings.db.database,
            autocommit=True,
            charset="utf8mb4",
        )
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COLUMN_NAME, COLLATION_NAME "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'checkpoint_blobs' "
                    "AND COLUMN_NAME IN ('channel', 'version')"
                )
                rows = await cur.fetchall()
                if not rows:
                    await cur.execute("SELECT @@collation_database")
                    default = (await cur.fetchone())[0]
                    result = (default, default)
                else:
                    by_name = {row[0]: row[1] for row in rows}
                    if set(by_name) != {"channel", "version"} or any(
                        value is None for value in by_name.values()
                    ):
                        raise CheckpointSQLPatchError(
                            "checkpoint_blobs.channel/version 排序规则缺失或不完整"
                        )
                    result = (str(by_name["channel"]), str(by_name["version"]))
        finally:
            conn.close()

    _validate_collation_name(result[0], "channel")
    _validate_collation_name(result[1], "version")
    _SQL_PATCH_COLLATION_CACHE[database] = result
    return result


async def ensure_checkpoint_sql_patched(*, force_refresh: bool = False) -> None:
    """Checkpointer 使用前强制应用 SQL 补丁；失败即抛错。"""
    channel_collation, version_collation = await _resolve_checkpoint_column_collations(
        force_refresh=force_refresh
    )
    current = _mysql_checkpoint_base.SELECT_SQL
    patched = patch_checkpoint_select_sql(
        current, channel_collation, version_collation
    )
    if patched != current:
        _mysql_checkpoint_base.SELECT_SQL = patched

POOL_MAX_SIZE = 10

#声明一个模块级全局变量 _pool，用于保存 MySQL 连接池对象，初始值为 None。
_pool : aiomysql.Pool | None = None

#获取url
def get_db_url() -> str:
    """给 from_conn_string 用的连接串。
       parse_conn_string 只认 unix_socket，charset / collation 传了会被丢掉；
       排序规则由 ensure_checkpoint_sql_patched 按实际列定义在查询层对齐。
       """
    d = settings.db
    #获取密码，并进行URL编码
    pwd = quote_plus(d.password.get_secret_value())
    # 构建连接字符串
    conn_str = f"mysql://{d.username}:{pwd}@{d.host}:{d.port}/{d.database}"
    return conn_str

#创建连接池
async def init_pool(app=None) -> aiomysql.Pool:
    """幂等建池。app 不为 None 时顺便挂到 app.state 便于观测。"""
    await ensure_checkpoint_sql_patched()
    #获取全局变量 _pool,进行赋值
    global _pool
    #如果_pool为None,则创建连接池
    if _pool is None:
        #获取配置文件中的数据库连接信息
        d = settings.db

        async def _create() -> aiomysql.Pool:
            # 注意：必须通过模块属性调用，测试与运维替换 aiomysql.create_pool 才能生效。
            return await aiomysql.create_pool(
                host=d.host,
                port=d.port,
                user=d.username,
                password=d.password.get_secret_value(),
                db = d.database,
                autocommit = True,  # 自动提交事务
                charset = "utf8mb4",
                minsize = POOL_MIN_SIZE,  # 最小连接数
                maxsize = POOL_MAX_SIZE,  # 最大连接数
            )

        # 只在成功时写入全局 _pool：中途失败不会留下半初始化的池。
        # create_pool 自身在建立 minsize 连接失败时会清理已建连接。
        _pool = await retry_db_startup(
            _create,
            component="checkpointer 连接池",
            attempts=d.retry_attempts,
            initial_delay=d.retry_initial_delay,
            max_delay=d.retry_max_delay,
            total_timeout=d.retry_total_timeout,
            logger=logger,
        )

        # 记录日志
        logger.info("checkpointer 连接池已建立 | min=%d max=%d", POOL_MIN_SIZE, POOL_MAX_SIZE)

    # 池已存在时也要挂载与返回（幂等）
    if app is not None:
        app.state.checkpointer_pool = _pool
    return _pool


#关闭连接池
async def close_pool() -> None:
    """关闭池；重复调用安全。"""
    global _pool
    #如果_pool为None,则直接返回
    if _pool is None:
        return
    #赋值_pool为None
    pool,_pool = _pool,None
    #关闭连接池
    pool.close()
    #等待所有连接关闭
    await pool.wait_closed()
    #记录日志
    logger.info("checkpointer 连接池已关闭")


async def setup_checkpoint_tables() -> None:
    """用官方 saver.setup() 幂等创建/升级 4 张 checkpoint 表。

    只在应用 lifespan 启动时调用一次；checkpointer_ctx 会优先复用模块级池，
    因此不会为建表额外创建连接，也不会在每次 Agent 请求时重复执行。
    """
    async with checkpointer_ctx() as saver:
        await saver.setup()
    # setup 后按真实列定义强制刷新一次，避免新表/旧表 collation 与缓存不一致
    await ensure_checkpoint_sql_patched(force_refresh=True)
    logger.info("checkpoint 表结构初始化完成（官方 setup，幂等）")


# ==================== 用户专属 checkpoint 精确清理 ====================
# 🔴 只允许按 thread_id 逐条精确删除，禁止拼接 LIKE / 前缀模糊条件，
#    禁止触碰 checkpoint_migrations（第三方迁移元数据）。
_CHECKPOINT_DATA_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


async def delete_checkpoints_by_threads(thread_ids: list[str]) -> int:
    """删除给定 thread_id 的 checkpoint 数据，返回删除的表行数。

    - 空列表直接返回 0，不执行任何 SQL；
    - thread_id 用参数化占位符绑定，绝不拼进 SQL 字符串；
    - 不删除 checkpoint_migrations；
    - 复用模块级连接池；测试环境（_pool=None / ASGITransport）用独立连接。
    """
    unique = sorted({str(t) for t in thread_ids if str(t)})
    if not unique:
        return 0

    placeholders = ",".join(["%s"] * len(unique))
    statements = [
        f"DELETE FROM {table} WHERE thread_id IN ({placeholders})"
        for table in _CHECKPOINT_DATA_TABLES
    ]

    if _pool is not None:
        async with _pool.acquire() as conn:
            async with conn.cursor() as cur:
                total = 0
                for sql in statements:
                    await cur.execute(sql, unique)
                    total += int(cur.rowcount or 0)
                return total

    conn = await aiomysql.connect(
        host=settings.db.host,
        port=settings.db.port,
        user=settings.db.username,
        password=settings.db.password.get_secret_value(),
        db=settings.db.database,
        autocommit=True,
        charset="utf8mb4",
    )
    try:
        async with conn.cursor() as cur:
            total = 0
            for sql in statements:
                await cur.execute(sql, unique)
                total += int(cur.rowcount or 0)
            return total
    finally:
        conn.close()


async def list_thread_ids_by_prefix(prefix: str) -> list[str]:
    """只读列出匹配给定前缀的 checkpoint thread_id（缺口五：归属识别）。

    🔴 仅用于发现"归属可确认"的 thread_id（本项目 thread_id 形如 `u{uid}:...`）。
       调用方必须按精确前缀过滤并按精确 thread_id 删除，禁止模糊 / LIKE 删除。
       表不存在时返回 []（第三方 saver 可能尚未初始化），不伪造数据。

    🔴 DEL-05：本函数**会把失败伪装成空结果**，因此账号永久删除流程
       **不得**再使用它 —— 请改用 `scan_thread_ids_by_prefix()`，
       它明确区分「确认没有」与「无法确认」。
    """
    if not prefix:
        return []
    result = await scan_thread_ids_by_prefix(prefix)
    return result.threads


@dataclass(frozen=True)
class ThreadScanResult:
    """checkpoint thread_id 前缀扫描结果（DEL-05）。

    🔴 `ok=True, threads=[]` 才是「确认没有 checkpoint」；
       `ok=False` 表示**无法确认**，调用方必须 fail closed。
    """

    ok: bool
    threads: list[str]
    error_type: str = ""


async def scan_thread_ids_by_prefix(prefix: str) -> ThreadScanResult:
    """🔴 DEL-05：前缀扫描，**绝不把失败伪装成空结果**。

    只有「查询成功执行」才返回 `ok=True`；任何异常（表未初始化、连接失败、
    权限不足、超时、结果格式错误）都返回 `ok=False` + 脱敏的错误类型名，
    由调用方 fail closed（不得把 checkpoint 阶段标记为 completed，
    不得进入最终物理删除）。
    """
    if not prefix:
        # 空前缀没有可扫描的对象：这是「确认没有」，不是「无法确认」。
        return ThreadScanResult(ok=True, threads=[])

    sql = "SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id LIKE %s"
    # 转义 LIKE 通配符，prefix 中的 %/_ 按字面量匹配。
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    param = (escaped,)

    async def _fetch(conn) -> list[str]:
        async with conn.cursor() as cur:
            await cur.execute(sql, param)
            rows = await cur.fetchall()
        # 结果格式错误同样属于「无法确认」，不能静默当成空。
        out: list[str] = []
        for row in rows:
            if not row or row[0] is None:
                raise ValueError("checkpoint 扫描返回了无法解析的行")
            out.append(str(row[0]))
        return out

    try:
        if _pool is not None:
            async with _pool.acquire() as conn:
                threads = await _fetch(conn)
        else:
            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=settings.db.database, charset="utf8mb4",
            )
            try:
                threads = await _fetch(conn)
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 - 必须区分「失败」与「没有」
        logger.error(
            "checkpoint thread_id 归属扫描失败（不得视为已清理） | type=%s",
            type(exc).__name__,
        )
        return ThreadScanResult(ok=False, threads=[], error_type=type(exc).__name__)

    return ThreadScanResult(ok=True, threads=threads)


async def count_checkpoints_by_threads(thread_ids: list[str]) -> int:
    """只读统计给定 thread_id 的 checkpoint 行数（供删除预览）。"""
    unique = sorted({str(t) for t in thread_ids if str(t)})
    if not unique:
        return 0
    placeholders = ",".join(["%s"] * len(unique))
    sql = "SELECT COUNT(*) FROM checkpoints WHERE thread_id IN (" + placeholders + ")"
    if _pool is not None:
        async with _pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, unique)
                return int((await cur.fetchone())[0])
    conn = await aiomysql.connect(
        host=settings.db.host,
        port=settings.db.port,
        user=settings.db.username,
        password=settings.db.password.get_secret_value(),
        db=settings.db.database,
        autocommit=True,
        charset="utf8mb4",
    )
    try:
        async with conn.cursor() as cur:
            await cur.execute(sql, unique)
            return int((await cur.fetchone())[0])
    finally:
        conn.close()


#获取并创建 LangGraph 的会话状态持久化器（Checkpointer / Saver）。
@asynccontextmanager
async def checkpointer_ctx():
    """
    取一个 saver；连接用完归还池。
    fallback 不可省：httpx.ASGITransport（本项目测试默认用法）
    不会触发 lifespan，此时 _pool 为 None。脚本直接调 run_react_agent 同理。
    """
    await ensure_checkpoint_sql_patched()
    #如果_pool为None,则创建连接池
    if _pool is None:
        async with AIOMySQLSaver.from_conn_string(get_db_url()) as saver:
            yield saver
        return
    #如果_pool不为None,则从连接池获取连接,借出连接后,归还连接池
    async with _pool.acquire() as conn:
        yield AIOMySQLSaver(conn=conn)


