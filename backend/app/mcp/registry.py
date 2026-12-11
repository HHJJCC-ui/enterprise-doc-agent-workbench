"""MCP 连接注册表：进程级复用 + 生命周期同步 + 统一释放。

为什么需要它
------------
    每个用户请求都新建一次 MCP 连接 = 每次都起一个子进程 / 建一条 TCP，
    延迟高、资源泄漏风险大。但也不能在 import 时就连接（那时事件循环还没起、
    配置也没准备好）。所以做"懒连接 + 复用"：第一次用到某个 Server 时连上，
    之后复用；应用关闭时统一释放。

并发 / 生命周期
----------------
    - per-server asyncio.Lock 保护连接握手，不会长时间占用全局锁；
    - Server 级生命周期状态防止 Delete 后 Connect 把 Client 写回 Registry；
    - McpClient 的 in_flight 准入是原子的，Disconnect/Delete 不会砍掉
      正在执行的 tools/call。

失败
----
    连不上返回 None，不抛异常：MCP 挂了不该让整个问答 500。
    失败后清掉缓存，下一次请求会重新尝试（自动恢复）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from enum import StrEnum

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.client import McpClient, McpClientState, ToolDiscovery
from app.mcp.errors import McpConnectionError, McpServerBusyError
from app.mcp.stdio_policy import check_stdio_allowed

logger = logging.getLogger(__name__)


class ServerLifecycle(StrEnum):
    """Registry 侧 Server 生命周期状态（与 Client 状态互补）。"""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    READY = "ready"
    CLOSING = "closing"
    DELETING = "deleting"
    # 会话被服务端判定失效：旧 Session 已废弃，必须由管理员显式重连。
    # 🔴 这个状态**不自动重建连接**，避免一次失败的 tools/call 被"恢复"成第二次执行。
    EXPIRED = "expired"


class McpRegistry:
    """进程级 MCP 连接池（每个 Server 最多一个连接）。"""

    def __init__(self) -> None:
        self._configs: dict[str, McpServerConfig] = {}
        self._policies: dict[str, McpTrustPolicy] = {}
        # 配置来源：env（MCP_SERVERS_JSON）/ file（管理接口写入）
        # 🔴 只有 file 来源允许删除；env 来源是运维配置，删了下次启动又回来。
        self._sources: dict[str, str] = {}
        self._states: dict[str, ServerLifecycle] = {}
        # 正在握手的 Server（管理页据此显示"连接中"）
        self._connecting: set[str] = set()
        self._clients: dict[str, McpClient] = {}
        # per-server 生命周期锁；删除完成后会从 dict 移除。
        self._locks: dict[str, asyncio.Lock] = {}
        # 短临界区锁：只保护 dict / 状态读写，绝不横跨网络握手。
        self._registry_lock = asyncio.Lock()
        self._closed = False
        # 最近一次连接失败的**异常类型名**（不存原文：原文可能带启动命令/路径）
        self._failures: dict[str, str] = {}
        # 最近一次成功连接耗时（毫秒）
        self._latency: dict[str, float] = {}
        # 运行时清理失败记录（Client Close 失败等）；只存异常类型名。
        self._cleanup_failures: dict[str, str] = {}
        # Close 失败后保留的不可调用对象，close_all 时仍会尝试回收。
        self._zombie_clients: list[McpClient] = []

    # ------------------------------------------------------------------ 注册

    def register(
        self,
        config: McpServerConfig,
        policy: McpTrustPolicy | None = None,
        *,
        source: str = "env",
    ) -> None:
        """登记一个 Server。真正连接发生在第一次 get() 时。"""
        # 🔴 注册边界也要过一次白名单，避免绕过 API/文件校验的程序化调用
        if config.transport is McpTransportType.STDIO:
            reason = check_stdio_allowed(config.command or "", config.args)
            if reason is not None:
                raise McpConnectionError(f"STDIO Server 未通过命令白名单：{config.name}")

        self._configs[config.name] = config
        # 🔴 不传策略 = 默认全拒绝（McpTrustPolicy()），不是"随便用"
        self._policies[config.name] = policy if policy is not None else McpTrustPolicy()
        self._sources[config.name] = source
        self._states[config.name] = ServerLifecycle.DISCONNECTED

    def unregister(self, name: str) -> None:
        """移除登记（不会自动关闭已有连接；删除流程请优先使用专用方法）。"""
        self._configs.pop(name, None)
        self._policies.pop(name, None)
        self._sources.pop(name, None)
        self._states.pop(name, None)

    def names(self) -> tuple[str, ...]:
        return tuple(self._configs)

    def source(self, name: str) -> str:
        """配置来源；未登记返回空串。"""
        return self._sources.get(name, "")

    def configs(self) -> tuple[McpServerConfig, ...]:
        """全部已登记配置（含 disabled 的，供管理页展示）。"""
        return tuple(self._configs.values())

    @property
    def closed(self) -> bool:
        return self._closed

    def lifecycle(self, name: str) -> ServerLifecycle:
        """当前生命周期状态；未登记返回 disconnected。"""
        return self._states.get(name, ServerLifecycle.DISCONNECTED)

    def cleanup_failed(self, name: str) -> str:
        """最近一次运行时清理失败的异常类型名；空串表示没有失败。"""
        return self._cleanup_failures.get(name, "")

    # ------------------------------------------------------------------ 锁

    def _server_lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[name] = lock
        return lock

    # ------------------------------------------------------------------ 取连接

    async def get(self, name: str) -> McpClient | None:
        """拿到一个**已就绪**的客户端；连不上或正在删除返回 None。"""
        if self._closed:
            return None

        async with self._registry_lock:
            config = self._configs.get(name)
            # 🔴 disabled / DELETING / CLOSING / EXPIRED 的 Server 不建立连接。
            #    EXPIRED 必须由管理员显式重连（reset_session），不自动重建。
            if config is None or not config.enabled:
                return None
            if self.lifecycle(name) in {
                ServerLifecycle.CLOSING,
                ServerLifecycle.DELETING,
                ServerLifecycle.EXPIRED,
            } or self.cleanup_failed(name):
                return None
            client = self._clients.get(name)
            if client is not None and client.state is McpClientState.READY:
                return client
            lock = self._server_lock(name)

        async with lock:
            async with self._registry_lock:
                config = self._configs.get(name)
                if config is None or not config.enabled:
                    return None
                if self.lifecycle(name) in {
                    ServerLifecycle.CLOSING,
                    ServerLifecycle.DELETING,
                    ServerLifecycle.EXPIRED,
                } or self.cleanup_failed(name):
                    return None

                # double-check：等锁期间别人可能已经连好了
                client = self._clients.get(name)
                if client is not None and client.state is McpClientState.READY:
                    return client

                # 上一次连接坏了（ERROR/CLOSED/CLOSE_FAILED）→ 先清掉
                if client is not None:
                    closed = await client.close()
                    self._clients.pop(name, None)
                    if not closed:
                        self._cleanup_failures[name] = client.state.value
                        self._zombie_clients.append(client)
                        logger.warning(
                            "MCP 旧连接清理失败，暂不重建 | server=%s state=%s",
                            name, client.state.value,
                        )
                        return None

                candidate = McpClient(
                    config,
                    policy=self._policies.get(name),
                    on_session_expired=self._on_client_session_expired,
                )
                self._states[name] = ServerLifecycle.CONNECTING
                self._connecting.add(name)

            started = time.perf_counter()
            try:
                await candidate.start()
            except Exception as exc:  # noqa: BLE001 - 任何连接失败都降级
                logger.warning(
                    "MCP Server 连接失败，本次降级 | server=%s type=%s",
                    name, type(exc).__name__,
                )
                # 🔴 只记类型名：异常原文可能包含启动命令、路径甚至 env 片段，
                #    这些要经 API 出去，不能落进可展示字段。
                async with self._registry_lock:
                    self._failures[name] = type(exc).__name__
                    self._latency.pop(name, None)
                    if self.lifecycle(name) is ServerLifecycle.CONNECTING:
                        self._states[name] = ServerLifecycle.DISCONNECTED
                closed = await candidate.close()
                if not closed:
                    self._zombie_clients.append(candidate)
                return None
            finally:
                async with self._registry_lock:
                    self._connecting.discard(name)

            async with self._registry_lock:
                # 🔴 握手完成后必须再次确认 Server 仍允许连接。
                #    Delete 可能在握手期间进入 DELETING；会话也可能在握手期间
                #    被判定失效（EXPIRED）—— 两种情况都不允许把 Client 写回 Registry。
                if (
                    self._configs.get(name) is None
                    or self.lifecycle(name) in {
                        ServerLifecycle.CLOSING,
                        ServerLifecycle.DELETING,
                        ServerLifecycle.EXPIRED,
                    }
                ):
                    closed = await candidate.close()
                    if not closed:
                        self._zombie_clients.append(candidate)
                        self._cleanup_failures[name] = candidate.state.value
                    return None

                self._failures.pop(name, None)
                self._latency[name] = (time.perf_counter() - started) * 1000.0
                self._states[name] = ServerLifecycle.READY
                self._clients[name] = candidate
                return candidate

    # ------------------------------------------------------------------ 只读状态

    def config(self, name: str) -> McpServerConfig | None:
        return self._configs.get(name)

    def client(self, name: str) -> McpClient | None:
        """已就绪且未进入关闭/删除流程的客户端；否则返回 None。"""
        if self.lifecycle(name) in {
            ServerLifecycle.CLOSING, ServerLifecycle.DELETING
        }:
            return None
        client = self._clients.get(name)
        if client is not None and client.state is McpClientState.READY:
            return client
        return None

    def policy(self, name: str) -> McpTrustPolicy:
        """该 Server 的本地信任策略；没登记时返回默认策略（全拒绝）。"""
        return self._policies.get(name) or McpTrustPolicy()

    def last_error(self, name: str) -> str:
        """最近一次连接失败的异常类型名（空串表示没失败过）。"""
        return self._failures.get(name, "")

    def is_connecting(self, name: str) -> bool:
        """是否正在建立连接（握手进行中）。"""
        return name in self._connecting

    def latency_ms(self, name: str) -> float | None:
        return self._latency.get(name)

    # ------------------------------------------------------------------ 动态断开 / 删除

    async def disconnect(self, name: str) -> bool:
        """关闭某个 Server 的连接，但保留配置。返回是否真的关了一个连接。

        🔴 准入检查 + 标记 closing 在 Client 内部是原子的；
           有未完成请求时抛 McpServerBusyError，不会粗暴 close。
        """
        if self._closed:
            return False

        async with self._registry_lock:
            if self._configs.get(name) is None:
                return False
            if self.lifecycle(name) is ServerLifecycle.DELETING:
                raise McpServerBusyError(f"{name} 正在删除，不能再断开")
            client = self._clients.get(name)

        if client is None:
            async with self._registry_lock:
                self._latency.pop(name, None)
                self._failures.pop(name, None)
            return False

        lock = self._server_lock(name)
        async with lock:
            async with self._registry_lock:
                client = self._clients.get(name)
                if client is None:
                    return False
                if self.lifecycle(name) is ServerLifecycle.DELETING:
                    raise McpServerBusyError(f"{name} 正在删除，不能再断开")
                # 原子：无 in_flight 才允许标记 closing；否则立即 busy。
                if not await client.begin_close():
                    raise McpServerBusyError(
                        f"{name} 还有 {client.in_flight} 个未完成请求，请稍后再断开")
                self._states[name] = ServerLifecycle.CLOSING
                self._clients.pop(name, None)
                self._latency.pop(name, None)
                self._failures.pop(name, None)

            closed = await client.close()
            if not closed:
                self._cleanup_failures[name] = client.state.value
                self._zombie_clients.append(client)
                logger.warning(
                    "MCP 连接关闭失败，保留不可调用清理记录 | server=%s state=%s",
                    name, client.state.value,
                )
            async with self._registry_lock:
                if self.lifecycle(name) is ServerLifecycle.CLOSING:
                    self._states[name] = ServerLifecycle.DISCONNECTED
            return True

    # ------------------------------------------------------------------ 会话失效

    async def _on_client_session_expired(self, client: McpClient) -> None:
        """Client 回调：会话失效后同步 Registry 生命周期。

        🔴 Client 自己已经先关掉 transport 才回调，所以这里只做状态记录：
           - 从 `_clients` 移除（绝不能继续被 `client()` / `get()` 返回）；
           - 记录失败原因（只存类型名）；
           - 生命周期置 EXPIRED（不自动重建）；
           - Close 失败按阶段 4 语义记 `cleanup_failed` + zombie。
        """
        name = client.config.name
        async with self._registry_lock:
            if self._clients.get(name) is client:
                self._clients.pop(name, None)
            self._failures[name] = "McpSessionExpiredError"
            self._latency.pop(name, None)
            if self.lifecycle(name) not in {
                ServerLifecycle.CLOSING, ServerLifecycle.DELETING
            }:
                self._states[name] = ServerLifecycle.EXPIRED
            close_failed = client.state is McpClientState.CLOSE_FAILED
            if close_failed:
                self._cleanup_failures[name] = client.state.value
                self._zombie_clients.append(client)

        logger.warning(
            "MCP 会话失效，已停止使用旧 Session | server=%s close_failed=%s",
            name, close_failed,
        )

    async def reset_session(self, name: str) -> bool:
        """管理员显式重连前清除 EXPIRED 状态，允许建立新 Session。

        返回 True 表示状态已被清除（可以继续 `get()`）；
        False 表示当前不是 EXPIRED，或清理失败记录不允许重建。
        """
        async with self._registry_lock:
            if self.lifecycle(name) is not ServerLifecycle.EXPIRED:
                return False
            if self.cleanup_failed(name):
                # 阶段 4 语义：Close 失败的僵尸连接不允许重建
                return False
            self._states[name] = ServerLifecycle.DISCONNECTED
            self._failures.pop(name, None)
            return True

    async def begin_delete(self, name: str) -> None:
        """进入 DELETING：拒绝新连接/调用；已有请求为 0 才允许进入。

        调用方随后应持久化删除；成功调用 complete_delete()，
        持久化失败调用 abort_delete() 恢复可服务状态。
        """
        if self._closed:
            raise McpServerBusyError("MCP Registry 已关闭")

        async with self._registry_lock:
            config = self._configs.get(name)
            if config is None:
                raise McpConnectionError(f"MCP Server 不存在：{name}")
            if self.source(name) == "env":
                raise McpConnectionError(
                    "环境变量配置的 MCP Server 不能通过删除接口移除")
            if self.lifecycle(name) in {
                ServerLifecycle.CLOSING, ServerLifecycle.DELETING
            }:
                raise McpServerBusyError(f"{name} 正在关闭或删除")

            client = self._clients.get(name)
            if client is not None and not await client.begin_close():
                raise McpServerBusyError(
                    f"{name} 还有 {client.in_flight} 个未完成请求，请稍后再删除")
            self._states[name] = ServerLifecycle.DELETING

    async def abort_delete(self, name: str) -> None:
        """持久化删除失败后恢复原状态；不会重新开放已物理关闭的连接。"""
        async with self._registry_lock:
            if self.lifecycle(name) is not ServerLifecycle.DELETING:
                return
            self._states[name] = ServerLifecycle.DISCONNECTED
            client = self._clients.get(name)
        if client is not None:
            await client.cancel_close()

    async def complete_delete(self, name: str) -> bool:
        """完成删除：移除配置与锁，关闭 Client。返回运行时清理是否成功。"""
        lock = self._server_lock(name)
        async with lock:
            async with self._registry_lock:
                client = self._clients.pop(name, None)
                self.unregister(name)
                self._connecting.discard(name)
                self._latency.pop(name, None)
                self._failures.pop(name, None)

            cleaned = True
            if client is not None:
                try:
                    cleaned = await client.close()
                except Exception as exc:  # noqa: BLE001 - 第三方 close 可能抛错
                    logger.warning(
                        "MCP 删除后的 Client 关闭异常 | server=%s type=%s",
                        name, type(exc).__name__,
                    )
                    cleaned = False
                if not cleaned:
                    self._cleanup_failures[name] = client.state.value
                    self._zombie_clients.append(client)
                    logger.warning(
                        "MCP 删除后的 Client 关闭失败 | server=%s state=%s",
                        name, client.state.value,
                    )
            if cleaned:
                self._cleanup_failures.pop(name, None)

        # 锁已无使用者；删除后不保留 per-server 锁对象。
        async with self._registry_lock:
            self._locks.pop(name, None)
        return cleaned

    async def remove(self, name: str) -> bool:
        """兼容旧调用：内存生命周期删除（不负责磁盘持久化）。"""
        if self._configs.get(name) is None:
            return False
        try:
            await self.begin_delete(name)
        except McpConnectionError:
            return False
        try:
            return await self.complete_delete(name)
        except Exception:
            await self.abort_delete(name)
            raise

    # ------------------------------------------------------------------ 发现

    async def discover_all(self) -> list[tuple[McpClient, ToolDiscovery]]:
        """连上所有 Server 并拉取工具列表。

        单个 Server 失败只跳过它，不影响其他 Server（也不影响主流程）。
        """
        results: list[tuple[McpClient, ToolDiscovery]] = []
        for name in list(self._configs):
            config = self._configs.get(name)
            if config is None or not config.enabled:
                continue
            client = await self.get(name)
            if client is None:
                continue
            try:
                discovery = await client.list_tools()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "MCP 工具发现失败 | server=%s type=%s", name, type(exc).__name__,
                )
                continue
            results.append((client, discovery))
        return results

    # ------------------------------------------------------------------ 释放

    async def close_all(self) -> None:
        """关闭所有连接（应用退出时调用）。可重复调用。"""
        self._closed = True
        async with self._registry_lock:
            self._connecting.clear()
            clients = list(self._clients.values())
            self._clients.clear()
            self._states.clear()
            zombies = list(self._zombie_clients)
            self._zombie_clients.clear()
            self._locks.clear()
        for client in clients + zombies:
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001 - 退出阶段不抛
                logger.warning(
                    "MCP 退出清理失败 | type=%s", type(exc).__name__,
                )


# 进程级单例：FastAPI lifespan 关闭它，Agent 侧复用它。
registry = McpRegistry()
