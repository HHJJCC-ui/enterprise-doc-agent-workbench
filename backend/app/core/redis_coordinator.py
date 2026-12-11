"""Redis 短期执行协调层（B-02 / T6）。

职责边界（总提示词 §26.2）：
    SET NX PX 原子抢占协调槽位、owner token、Lua 安全释放、
    processing 短期状态、完成终态与有限等待。

 不判定「谁有权执行 Agent」：那是 IdempotencyService.claim() 的 MySQL CAS。
 不存答案正文 / sources / model / question_hash：终态与结果一律回查 MySQL。
 状态易失：未启用 / 未装包 / 连接失败 / TTL 过期 / FLUSHDB 一律返回 None，
   调用方必须回查 MySQL，绝不允许「跳过幂等直接执行 Agent」。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

try:
    import redis.asyncio as aioredis
except ImportError:  # 未装依赖时仍要能 import app.main（T6 降级路径）
    aioredis = None

from app.core.config import settings

logger = logging.getLogger(__name__)

# 键里的 {user_id} 是 hash tag：将来上 Redis Cluster 时同一用户的键落同一槽。
_LOCK_PREFIX = "idem:lock"
_STATE_PREFIX = "idem:state"

# 只有 owner 完全相等才 DEL。直接 DEL 会在「旧 owner 超时、新 owner 已抢到锁」
# 时误删别人的锁；GET + DEL 两步之间同样有竞态，必须用 Lua 原子执行。
_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)

# 模块化redis客户端
_client = None


# 创建协调层
class Coordinator(Protocol):
    """协调层协议。"""

    async def mark_processing(self, *, user_id: int, request_id: str, owner_id: str) -> bool:
        """尝试抢占协调锁，将请求状态标记为 processing。"""
        pass

    async def peek(self, *, user_id: int, request_id: str) -> dict | None:
        """查看协调锁状态。"""
        pass

    async def settle(self, *, user_id: int, request_id: str, owner_id: str, status: str) -> None:
        """更新请求终态，并安全释放对应的协调锁。"""
        pass

    async def wait_for_terminal(self, *, user_id: int, request_id: str) -> str:
        """通过轮询 Redis，等待请求进入终止状态或达到等待超时时间。"""
        pass


# 实现协调层
class RedisCoordinator:
    """Redis 协调层实现。"""
    def __init__(self, client):
        self._client = client

    @staticmethod
    def _key(user_id: int, request_id: str) -> tuple[str, str]:
        """生成协调锁键。"""
        tag = f"{{{user_id}}}"
        return (
            f"{_LOCK_PREFIX}:{tag}:{request_id}",
            f"{_STATE_PREFIX}:{tag}:{request_id}"
        )

    # 实现 mark_processing 方法
    async def mark_processing(self, *, user_id: int, request_id: str, owner_id: str) -> bool:
        """尝试抢占协调锁，将请求状态标记为 processing。"""
        # 生成协调锁键和状态键
        lock_key, state_key = self._key(user_id, request_id)

        # 过期时间
        ttl_ms = settings.redis.ttl_seconds * 1000
        # 尝试抢占协调锁
        try:
            # 调用 Redis 客户端的 set方法，原子设置协调锁,如果锁不存在则设置,过期时间为 ttl_ms
            got = await self._client.set(lock_key, owner_id, nx=True, px=ttl_ms)
            # 如果设置失败，返回 False
            if got is None:
                return False
            # 设置成功，添加状态键
            await self._client.hset(state_key, mapping={
                "owner_id": owner_id,
                "status": "processing",
            })
            # 设置过期时间
            await self._client.expire(state_key, settings.redis.ttl_seconds)
            return True
        except Exception as e:
            # 记录异常日志
            logging.error(f"RedisCoordinator.mark_processing: {e}")
            return False

    # 查询请求信息
    async def peek(self, *, user_id: int, request_id: str) -> dict | None:
        """读短状态镜像；无记录 / 故障一律返回 None（= 回查 MySQL）。"""
        # 取出状态键
        _,state_key = self._key(user_id, request_id)
        # 尝试取出所有字段
        try:
            raw = await self._client.hgetall(state_key)
        except Exception as e:
            # 记录异常日志
            logging.error(f"RedisCoordinator.peek: {e}")
            return None
        return dict(raw) if raw else None

    # 更新请求终态，并安全释放对应的协调锁。
    async def settle(self, *, user_id: int, request_id: str, owner_id: str, status: str) -> None:
        """更新请求终态，并安全释放对应的协调锁。"""
        # 生成协调锁键和状态键
        lock_key,state_key = self._key(user_id, request_id)
        try:
            # 调用 Redis 客户端的 eval方法，原子释放协调锁
            result = await self._client.eval(_RELEASE_LUA, 1,lock_key,owner_id)
            # 如果释放失败，返回 False
            if not result:
                return
            # 更新状态键
            await self._client.hset(state_key, mapping={
                "owner_id": owner_id,
                "status": status,
            })
            # 设置过期时间
            await self._client.expire(state_key, settings.redis.ttl_seconds)
        except Exception as e:
            # 记录异常日志
            logger.warning("Redis settle 失败 | type=%s", type(e).__name__)

    async def wait_for_terminal(self, *, user_id: int, request_id: str) -> str:
        """
        Hash 有限轮询。返回值只表达「Redis 侧观察到什么」，不是业务结果。
        返回 completed / failed / recovery_required / lost / timeout。
        调用方拿到 completed 也绝不能直接返回答案，必须回查 MySQL。
        """
        #获取当前异步事件循环
        loop = asyncio.get_running_loop()
        #计算最晚等待时间
        deadline = loop.time() + settings.redis.wait_timeout_ms / 1000
        # 轮询间隔
        interval = settings.redis.poll_interval_ms / 1000
        while True:
            #调用peek方法获取状态键
            raw = await self.peek(user_id=user_id, request_id=request_id)
            #如果状态键不存在,则返回 lost
            if raw is None:
                return "lost"
            #提取状态
            status = str(raw.get("status", ""))
            #如果状态不为 processing,则返回状态
            if status != "processing":
                return status
            #如果时间超过超时时间,则返回 timeout
            if loop.time() > deadline:
                return "timeout"
            #等待轮询间隔
            await asyncio.sleep(interval)

#创建客户端
async def init_redis(app=None):
    """幂等建客户端。未启用 / 未装包 / PING 失败一律返回 None，绝不阻止启动。"""
    global _client

    #判断是否启用 Redis 协调层
    if not settings.redis.enabled or aioredis is None:
        return None
    #如果客户端不存在,则创建
    if _client is None:
        #创建客户端
        client=aioredis.from_url(
            settings.redis.url, # Redis 连接 URL。
            decode_responses=True,  # 解码响应为字符串。
            socket_connect_timeout=1, # 连接超时时间，单位秒。
            socket_timeout=1, # 读取超时时间，单位秒。
        )
        try:
            # 调用 Redis 客户端的 ping方法，测试连接是否正常
            await client.ping()
        except Exception as e:
            # 记录异常日志
            logger.warning("Redis 不可用，降级 MySQL-only | type=%s", type(e).__name__)
            #关闭客户端
            await client.aclose()
            return None
        #将客户端赋值给全局变量
        _client = client
        #记录客户端日志
        logger.info("Redis 协调层已连接 | url=%s", settings.redis.url)

    if app is not None:
        #将客户端添加到应用上下文
        app.state.redis = _client

    return _client

async def close_redis():
    """关闭 Redis 客户端。"""
    global _client
    if _client is None:
        return
    client,_client = _client,None
    #关闭客户端
    await client.aclose()
    #记录客户端日志
    logger.info("Redis 协调层已关闭")

def get_client():
    """给依赖注入用；ASGITransport 不触发 lifespan 时返回 None。"""
    return _client
