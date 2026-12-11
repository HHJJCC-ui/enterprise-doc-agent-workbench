"""永久删除的单实例保护（第五阶段 / MEDIUM-1）。

为什么需要
---------------------------------------
    write_gate / deletion_fence 是进程内注册表。单进程单 Worker 下完整；
    一旦运维用 `docker compose --scale backend=2` 或复制容器启动第二个后端，
    两个进程互相看不见对方的写入，永久删除会静默不安全。

    仅靠环境变量/启动参数检测不到“多个容器各跑一个 Worker”。
    因此增加一个**真实跨进程**的 MySQL 命名锁（GET_LOCK）：
      - 应用启动时尝试获取 `deletion:single_instance:<db>`；
      - 只有持有者允许执行永久删除；其他实例一律 503；
      - 锁连接断开 = 失去资格（fail closed），不自动重抢；
      - 这不是分布式架构，只是一条 MySQL 连接级命名锁。

DEL-06：断线后的恢复
---------------------------------------
    GET_LOCK 绑定在**具体连接**上：MySQL 空闲超时 / 连接被回收 / 重启之后，
    旧连接上的锁已经不存在。修复前 `_acquired` 与 `_conn` 永不复位，
    `is_instance_leader()` 会一直返回 False → 所有非 GET 请求永久 503，
    即使数据库早已恢复。

    现在的语义：
      1. 每次判断 leader 都向数据库核对 `IS_USED_LOCK(...) == 本连接 CONNECTION_ID()`，
         **不再相信进程内的旧布尔值**；
      2. 核对失败 / 连接断开 → 立刻丢弃旧连接并把 `_acquired` 置 False；
      3. 未持锁时按指数退避允许**重连并重新竞争**同一把命名锁；
      4. 只有真正 GET_LOCK 成功的那条连接才算 leader；网络错误绝不置 True；
      5. 释放锁前先核对锁的当前持有者，避免误释放其他实例的锁；
      6. 数据库仍不可用时保持 fail closed（非 GET 继续 503）。

边界
----
    - 锁名包含数据库名，避免同库不同环境的实例互相干扰；
    - 连接使用独立 aiomysql 连接（不占业务连接池），生命周期与进程一致；
    - 未初始化（单元测试/嵌入式调用）时视为允许，仅用于测试环境；
      生产启动必须经过 lifespan 的 acquire_instance_lock。
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiomysql

from app.core.config import settings

logger = logging.getLogger(__name__)

_LOCK_PREFIX = "deletion:single_instance:"

# 重连退避：首次失败后 1s 再试，逐次翻倍，上限 30s（避免高速轮询）。
_BACKOFF_MIN = 1.0
_BACKOFF_MAX = 30.0

_conn: aiomysql.Connection | None = None
_conn_id: int | None = None
_acquired = False
_initialized = False
# 单连接不能并发执行查询：所有状态检查串行化。
_check_lock: asyncio.Lock | None = None
# 下一次允许尝试重连的单调时间；0 表示立即可试。
_retry_at: float = 0.0
_backoff: float = _BACKOFF_MIN


def _get_check_lock() -> asyncio.Lock:
    global _check_lock
    if _check_lock is None:
        _check_lock = asyncio.Lock()
    return _check_lock


def lock_name() -> str:
    return f"{_LOCK_PREFIX}{settings.db.database}"


def _reset_backoff() -> None:
    global _retry_at, _backoff
    _retry_at = 0.0
    _backoff = _BACKOFF_MIN


def _schedule_backoff() -> None:
    global _retry_at, _backoff
    _retry_at = time.monotonic() + _backoff
    _backoff = min(_BACKOFF_MAX, _backoff * 2)


def _drop_conn() -> None:
    """丢弃当前连接（不执行 RELEASE_LOCK，锁随连接消失而释放）。"""
    global _conn, _conn_id, _acquired
    conn = _conn
    _conn = None
    _conn_id = None
    _acquired = False
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 连接已坏时关闭失败不影响状态复位
            pass


async def _try_acquire_once() -> bool:
    """打开一条新连接并尝试 GET_LOCK；失败时关闭连接并返回 False。"""
    global _conn, _conn_id, _acquired
    conn = None
    try:
        conn = await aiomysql.connect(
            host=settings.db.host,
            port=settings.db.port,
            user=settings.db.username,
            password=settings.db.password.get_secret_value(),
            db=settings.db.database,
            autocommit=True,
            connect_timeout=5,
        )
        async with conn.cursor() as cur:
            await cur.execute("SELECT GET_LOCK(%s, 0)", (lock_name(),))
            row = await cur.fetchone()
            if not row or int(row[0]) != 1:
                conn.close()
                logger.warning(
                    "永久删除单实例锁被其他实例持有，本实例禁用永久删除 | lock=%s",
                    lock_name(),
                )
                return False
            await cur.execute("SELECT CONNECTION_ID()")
            conn_id = int((await cur.fetchone())[0])
    except Exception as exc:  # noqa: BLE001 - 获取失败一律 fail closed
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        logger.error(
            "永久删除单实例锁获取失败，本实例禁用永久删除 | type=%s",
            type(exc).__name__,
        )
        return False

    _conn = conn
    _conn_id = conn_id
    _acquired = True
    return True


async def acquire_instance_lock() -> bool:
    """启动时获取命名锁；返回是否成为唯一实例。"""
    global _initialized
    _initialized = True
    async with _get_check_lock():
        if _acquired and _conn is not None:
            return True
        if _conn is not None:
            _drop_conn()
        ok = await _try_acquire_once()
        if ok:
            _reset_backoff()
            return True
        _schedule_backoff()
        return False


async def is_instance_leader() -> bool:
    """当前实例是否仍持有命名锁（连接断开/被抢走都返回 False）。

    🔴 不做“相信上一次结果”的缓存：锁绑定连接，连接可能已经被 MySQL
       空闲超时回收。每次都用 IS_USED_LOCK 与本连接的 CONNECTION_ID() 核对。
    🔴 核对失败不等于可以重试立刻成功：重连受退避约束，数据库仍不可用时
       保持 fail closed（返回 False）。
    """
    if not _initialized:
        # 单元测试 / 未经过 lifespan 的嵌入式调用：不引入 DB 依赖。
        return True

    global _retry_at
    async with _get_check_lock():
        if _acquired and _conn is not None and _conn_id is not None:
            try:
                async with _conn.cursor() as cur:
                    await cur.execute("SELECT IS_USED_LOCK(%s)", (lock_name(),))
                    row = await cur.fetchone()
            except Exception as exc:  # noqa: BLE001 - 无法确认即失去资格
                logger.error(
                    "永久删除单实例锁状态无法确认，按失去资格处理 | type=%s",
                    type(exc).__name__,
                )
                _drop_conn()
                _retry_at = 0.0  # 允许本次立即尝试重连，失败后再退避
            else:
                if row and row[0] is not None and int(row[0]) == _conn_id:
                    return True
                logger.error("永久删除单实例锁已被其他连接持有，本实例失去资格")
                _drop_conn()
                _retry_at = 0.0

        # 未持锁（或刚刚失去）：按退避重连并重新竞争。
        if time.monotonic() < _retry_at:
            return False
        if await _try_acquire_once():
            _reset_backoff()
            logger.warning(
                "已重新取得永久删除单实例锁 | lock=%s", lock_name()
            )
            return True
        _schedule_backoff()
        return False


async def require_instance_lock() -> None:
    """启动时强制要求成为唯一实例；拿不到锁直接拒绝启动。

    🔴 这是“多实例部署”的真正 fail closed：不是让第二个实例继续服务
       而只关掉删除功能（那样在途写仍会绕过 leader 的 fence）。
    """
    if not await acquire_instance_lock():
        raise RuntimeError(
            "另一个后端实例已持有永久删除单实例锁；本项目不支持多实例运行，"
            "请保持单实例部署"
        )


async def release_instance_lock() -> None:
    """应用关闭时释放锁并关闭连接（幂等）。

    🔴 DEL-06：先核对 `IS_USED_LOCK` 的持有者是不是**本连接**，
       只有确认是自己的锁才 RELEASE_LOCK —— 否则可能误释放
       重连后的新连接或另一个实例的锁。
    """
    global _conn, _conn_id, _acquired
    conn = _conn
    conn_id = _conn_id
    if conn is not None:
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT IS_USED_LOCK(%s)", (lock_name(),))
                row = await cur.fetchone()
            owns = bool(
                row and row[0] is not None and conn_id is not None
                and int(row[0]) == conn_id
            )
            if owns:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name(),))
        except Exception:  # noqa: BLE001 - 关闭阶段失败不影响进程退出
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _conn = None
    _conn_id = None
    _acquired = False


def reset_for_test() -> None:
    """仅测试：丢弃模块状态（不主动释放服务端锁，测试连接需自行关闭）。"""
    global _conn, _conn_id, _acquired, _initialized, _check_lock
    global _retry_at, _backoff
    _conn = None
    _conn_id = None
    _acquired = False
    _initialized = False
    _check_lock = None
    _retry_at = 0.0
    _backoff = _BACKOFF_MIN
