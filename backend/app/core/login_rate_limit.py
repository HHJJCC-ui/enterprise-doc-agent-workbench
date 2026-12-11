"""登录失败频率限制（AUTH-01）。

设计要点
---------------------------------------
    两个维度独立计数，任一超限即拒绝：
      - username 维度：防止同一账号被持续暴力尝试；
      - ip 维度：防止同一来源对大量账号撞库。

    🔴 不永久锁死：计数器与冷却键都带 TTL，冷却期过后自动恢复；
       成功登录会清除该账号与该来源的计数。

    🔴 计数键使用 SHA-256 摘要，Redis / 内存里都不存明文用户名与 IP。

    🔴 并发安全：
      - Redis 路径用**一段 Lua 脚本**完成「计数 + 首次设置 TTL + 达阈值写冷却」，
        全部在服务端原子执行。不使用 GET + INCR + SET 这种有竞态的组合。
      - 内存路径用 threading.Lock 保护。

Redis 不可用时的策略（必须如实知晓）
---------------------------------------
    🔴 绝不静默退化成完全不限流。
    本项目由 `app/services/instance_guard.py` 在启动时强制单实例
    （拿不到 MySQL 命名锁直接拒绝启动），因此进程内计数在**当前部署形态下**
    不会被多 Worker 绕过；它的真实边界是：
      - 进程重启后计数清零；
      - 计数不跨进程共享（多实例部署已被 instance_guard 拒绝）。

    每次降级都会记录 ERROR 日志，便于运维发现 Redis 未启用。
    若部署方不接受这个边界，应启用 Redis（REDIS_ENABLED=true），
    或显式设置 `LOGIN_RATE_LIMIT_ALLOW_MEMORY_FALLBACK=false` 让登录 fail closed。

    🔴 不存在任何 TEST_MODE / 环境变量开关可以在生产中绕过限流本身；
       `allow_memory_fallback` 只决定「Redis 不可用时是降级还是拒绝登录」。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass

from app.core.config import settings

logger = logging.getLogger(__name__)

_PREFIX = "login:fail"
_COOLDOWN_PREFIX = "login:cooldown"

# 内存降级路径的**模块级**状态：限流器实例按请求创建，
# 计数必须跨实例共享，否则每请求一个新实例等于完全不限流。
_MEMORY_LOCK = threading.Lock()
_MEMORY_COUNTS: dict[str, tuple[int, float]] = {}
_MEMORY_COOLDOWNS: dict[str, float] = {}

# 原子脚本：计数 + 首次写 TTL + 达阈值写冷却键 + 清计数。
# 返回值：>= 1 = 当前窗口内失败次数；-1 = 已进入冷却。
_RECORD_LUA = (
    "if redis.call('exists', KEYS[2]) == 1 then return -1 end "
    "local n = redis.call('incr', KEYS[1]) "
    "if n == 1 then redis.call('expire', KEYS[1], tonumber(ARGV[1])) end "
    "if n >= tonumber(ARGV[2]) then "
    "redis.call('set', KEYS[2], '1', 'ex', tonumber(ARGV[3])) "
    "redis.call('del', KEYS[1]) "
    "return -1 end "
    "return n"
)


def _digest(value: str) -> str:
    """把 username / IP 变成定长摘要，避免在计数存储里留下明文。"""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def normalize_username(username: str | None) -> str:
    """账号维度统一按小写 + 去首尾空白归一化，避免大小写绕过。"""
    return str(username or "").strip().lower()


@dataclass(frozen=True)
class RateLimitDecision:
    """一次限流判定结果。"""

    blocked: bool
    scope: str = ""       # username | ip | ""
    backend: str = ""     # redis | memory | disabled


class LoginRateLimiter:
    """登录失败限流器。Redis 优先，不可用时按配置降级或 fail closed。"""

    def __init__(self, client=None) -> None:
        self._client = client

    # ---------- 键构造 ----------
    @staticmethod
    def _keys(dimension: str, value: str) -> tuple[str, str]:
        tag = _digest(f"{dimension}:{value}")
        return f"{_PREFIX}:{dimension}:{tag}", f"{_COOLDOWN_PREFIX}:{dimension}:{tag}"

    def _backend(self) -> str:
        cfg = settings.login_rate_limit
        if not cfg.enabled:
            return "disabled"
        if self._client is not None:
            return "redis"
        return "memory" if cfg.allow_memory_fallback else "unavailable"

    # ---------- 读：是否已在冷却 ----------
    async def is_blocked(self, *, username: str, ip: str) -> RateLimitDecision:
        backend = self._backend()
        if backend == "disabled":
            return RateLimitDecision(blocked=False, backend=backend)
        if backend == "unavailable":
            # fail closed：无法计数时拒绝登录，绝不无保护放行。
            logger.error("登录限流不可用（Redis 未启用且已禁用内存降级），拒绝登录")
            return RateLimitDecision(blocked=True, scope="unavailable", backend=backend)

        for dimension, value in (("username", username), ("ip", ip)):
            if not value:
                continue
            if backend == "redis":
                _, cooldown_key = self._keys(dimension, value)
                try:
                    if await self._client.exists(cooldown_key):
                        return RateLimitDecision(True, dimension, backend)
                except Exception as exc:  # noqa: BLE001
                    logger.error("登录限流读取失败 | type=%s", type(exc).__name__)
                    return RateLimitDecision(True, dimension, "redis_error")
            else:
                _, cooldown_key = self._keys(dimension, value)
                with _MEMORY_LOCK:
                    until = _MEMORY_COOLDOWNS.get(cooldown_key, 0.0)
                if until > time.monotonic():
                    return RateLimitDecision(True, dimension, backend)
        return RateLimitDecision(blocked=False, backend=backend)

    # ---------- 写：记录一次失败 ----------
    async def record_failure(self, *, username: str, ip: str) -> None:
        backend = self._backend()
        if backend in ("disabled", "unavailable"):
            return
        cfg = settings.login_rate_limit
        limits = (
            ("username", username, cfg.username_max_failures, cfg.username_cooldown_seconds),
            ("ip", ip, cfg.ip_max_failures, cfg.ip_cooldown_seconds),
        )
        for dimension, value, max_failures, cooldown in limits:
            if not value:
                continue
            counter_key, cooldown_key = self._keys(dimension, value)
            if backend == "redis":
                try:
                    await self._client.eval(
                        _RECORD_LUA, 2, counter_key, cooldown_key,
                        cfg.window_seconds, max_failures, cooldown,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error("登录限流写入失败 | type=%s", type(exc).__name__)
                continue

            # 内存降级路径
            now = time.monotonic()
            with _MEMORY_LOCK:
                count, expires_at = _MEMORY_COUNTS.get(counter_key, (0, 0.0))
                if expires_at <= now:
                    count, expires_at = 0, now + cfg.window_seconds
                count += 1
                if count >= max_failures:
                    _MEMORY_COOLDOWNS[cooldown_key] = now + cooldown
                    _MEMORY_COUNTS.pop(counter_key, None)
                else:
                    _MEMORY_COUNTS[counter_key] = (count, expires_at)

    # ---------- 成功登录后清理 ----------
    async def reset(self, *, username: str, ip: str) -> None:
        backend = self._backend()
        if backend == "disabled":
            return
        for dimension, value in (("username", username), ("ip", ip)):
            if not value:
                continue
            counter_key, cooldown_key = self._keys(dimension, value)
            if backend == "redis":
                try:
                    await self._client.delete(counter_key, cooldown_key)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("登录限流清理失败 | type=%s", type(exc).__name__)
                continue
            with _MEMORY_LOCK:
                _MEMORY_COUNTS.pop(counter_key, None)
                _MEMORY_COOLDOWNS.pop(cooldown_key, None)

    # ---------- 仅供测试清理 ----------
    def reset_memory_for_test(self) -> None:
        with _MEMORY_LOCK:
            _MEMORY_COUNTS.clear()
            _MEMORY_COOLDOWNS.clear()


def client_ip_of(request) -> str:
    """取来源 IP。

    🔴 默认只用 ASGI 层面的 `request.client.host`（由可信的服务器/代理写入）。
       只有显式设置 `LOGIN_RATE_LIMIT_TRUST_FORWARDED_FOR=true`
       （TLS 在可信反向代理终止、且代理会覆写该头）才采用 X-Forwarded-For，
       否则任何客户端都能伪造 IP 绕过 IP 维度限制。
    """
    cfg = settings.login_rate_limit
    if cfg.trust_forwarded_for:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # 取最左侧（原始客户端）；代理链由可信代理负责覆写。
            return forwarded.split(",")[0].strip()
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return str(host or "")


def build_limiter() -> LoginRateLimiter:
    """按当前 Redis 客户端构造限流器（每次请求调用，跟随 get_client() 的真实状态）。"""
    from app.core.redis_coordinator import get_client

    return LoginRateLimiter(get_client())
