"""MCP Client：连接生命周期、能力发现、Tool 调用。

职责边界
--------
    - 管理一次 MCP 会话：initialize → 发现工具 → 调用工具 → 关闭；
    - 把 MCP 返回的原始工具描述交给 extensions 校验，只保留合法的；
    - **调用工具前必须先过安全策略**。

不负责：MCP 协议编解码（protocol.py）、字节搬运（transport）、Tool 权限规则本身
（extensions/mcp_tools.py）。

🔴 为什么策略检查放在 `call_tool` 里，而不是让调用方自己先判断
    如果策略检查在调用方，迟早有人写一句 `await client.call_tool(...)` 绕过它。
    放在唯一入口里，"没有策略"就等于"默认全拒绝"（`McpTrustPolicy()` 三张名单全空），
    物理上不存在"忘记检查"的路径。

🔴 状态机
    NEW → INITIALIZING → READY → CLOSED
                  ↘ ERROR → CLOSED
                  ↘ READY → SESSION_EXPIRED → CLOSED
    初始化失败会立刻 close()，保证不留下孤儿子进程。

🔴 会话失效（HTTP 404）不可自动恢复
    服务端可能已经执行了 tools/call 才让 Session 失效。此时**绝不重放**：
    Client 标记为 SESSION_EXPIRED、关闭 transport、通知 Registry 同步状态，
    调用方拿到明确错误，由管理员在管理页重新连接建立新 Session。
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.extensions.enums import McpAuthType, McpTransportType, ToolPermission
from app.extensions.mcp_tools import decide_tool_policy, validate_tool_descriptor
from app.extensions.models import (
    McpServerConfig,
    McpToolDescriptor,
    McpTrustPolicy,
    ValidationIssue,
)
from app.mcp.errors import (
    McpConnectionError,
    McpCredentialError,
    McpProtocolError,
    McpRemoteError,
    McpSessionExpiredError,
    McpTimeoutError,
)
from app.mcp.http_transport import HttpTransport
from app.mcp.argument_schema import describe_issues, validate_tool_arguments
from app.mcp.protocol import (
    PROTOCOL_VERSION,
    build_notification,
    build_request,
    extract_text,
    raise_for_error,
    tool_payload,
)
from app.mcp.ssrf import check_url_target
from app.mcp.stdio_policy import check_stdio_allowed
from app.mcp.stdio_transport import StdioTransport
from app.mcp.transport import BaseTransport

logger = logging.getLogger(__name__)

# 默认等待单次响应的秒数
DEFAULT_TIMEOUT = 30.0
# Tool 调用单独给更长的时间：真实工具可能查库、读文件、调外部 API
DEFAULT_TOOL_TIMEOUT = 60.0


class McpClientState(StrEnum):
    """客户端状态。"""

    NEW = "new"
    INITIALIZING = "initializing"
    READY = "ready"
    ERROR = "error"
    CLOSED = "closed"
    CLOSE_FAILED = "close_failed"
    # 服务端已判定会话失效（HTTP 404）；旧 Session 不得再用于任何请求
    SESSION_EXPIRED = "session_expired"


# close() 时**不能**被覆盖成 CLOSED 的终态：
#   ERROR           初始化失败（调用方要区分"连不上"和"正常关闭"）
#   SESSION_EXPIRED 会话失效（调用方要区分"会话过期"和"主动断开"）
_PRESERVED_TERMINAL_STATES = frozenset({
    McpClientState.ERROR, McpClientState.SESSION_EXPIRED,
})


@dataclass(frozen=True)
class ToolDiscovery:
    """一次 tools/list 的结果。

    为什么不只返回 list：服务端可能返回**非法**工具（名字含 `::`、类型不对）。
    静默丢掉会让人以为服务端没提供这个工具；所以把被拒的原因一起带出来。
    """

    tools: tuple[McpToolDescriptor, ...] = ()
    rejected: tuple[ValidationIssue, ...] = ()

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


class ToolExecutionStatus(StrEnum):
    """一次 Tool 调用的结果状态。"""

    EXECUTED = "executed"                      # 真的执行了，且没有报错
    CONFIRMATION_REQUIRED = "confirmation_required"  # 策略要求用户确认，本次未执行
    BLOCKED = "blocked"                        # 本地禁止名单拦截
    FAILED = "failed"                          # 执行了但失败（超时 / 服务端报错 / 未就绪）


@dataclass(frozen=True)
class ToolExecutionOutcome:
    """Tool 调用的完整结果。"""

    status: ToolExecutionStatus
    tool_name: str
    permission: ToolPermission = ToolPermission.UNKNOWN
    text: str = ""
    error: str = ""
    rule: str = ""

    @property
    def ok(self) -> bool:
        return self.status is ToolExecutionStatus.EXECUTED

    @property
    def needs_confirmation(self) -> bool:
        return self.status is ToolExecutionStatus.CONFIRMATION_REQUIRED


class McpClient:
    """一个 MCP Server 的客户端会话。"""

    def __init__(
        self,
        config: McpServerConfig,
        *,
        transport: BaseTransport | None = None,
        policy: McpTrustPolicy | None = None,
        client_name: str = "zhishu",
        client_version: str = "0.1.0",
        timeout: float = DEFAULT_TIMEOUT,
        tool_timeout: float = DEFAULT_TOOL_TIMEOUT,
        on_session_expired: Callable[["McpClient"], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        # 🔴 不给默认值以外的宽容：policy=None 时 call_tool 会用 McpTrustPolicy()（全拒绝）
        self._policy = policy
        self._client_name = client_name
        self._client_version = client_version
        self._timeout = timeout
        self._tool_timeout = tool_timeout
        # Registry 注册的回调：会话失效时同步生命周期（可选，单测可直接构造 Client）
        self._on_session_expired = on_session_expired

        self._state = McpClientState.NEW
        self._next_request_id = 0
        self._tools: dict[str, McpToolDescriptor] = {}
        self._protocol_version = ""
        self._server_info: dict[str, Any] = {}
        self._capabilities: dict[str, Any] = {}
        # 正在进行的请求数（list_tools / tools/call）。
        # 🔴 “检查可调用 + 增加计数”必须在同一把短临界区锁内完成，
        #    否则 Disconnect/Delete 会在 TOCTOU 窗口里关闭正在使用的 transport。
        self._in_flight = 0
        self._request_gate = asyncio.Lock()
        # Registry 的 Disconnect/Delete 成功准入后置 True；之后拒绝新请求。
        self._closing = False
        self._close_error = ""

    # ------------------------------------------------------------------ 属性

    @property
    def state(self) -> McpClientState:
        return self._state

    @property
    def in_flight(self) -> int:
        """当前未完成的请求数（供注册表判断能否安全断开）。"""
        return self._in_flight

    @property
    def closing(self) -> bool:
        """是否已进入关闭流程；进入后不再接受新请求。"""
        return self._closing

    @property
    def close_error(self) -> str:
        """最近一次关闭失败的异常类型名；空串表示关闭成功。"""
        return self._close_error

    @property
    def config(self) -> McpServerConfig:
        return self._config

    @property
    def protocol_version(self) -> str:
        """服务端协商后返回的协议版本（未初始化时为空串）。"""
        return self._protocol_version

    @property
    def server_info(self) -> dict[str, Any]:
        """服务端自报的 {name, version}（未初始化时为空 dict）。"""
        return dict(self._server_info)

    @property
    def capabilities(self) -> dict[str, Any]:
        """服务端声明的能力（如 {"tools": {}}）。"""
        return dict(self._capabilities)

    @property
    def tools(self) -> tuple[McpToolDescriptor, ...]:
        """已发现的工具（调用过 list_tools 之后才有）。"""
        return tuple(self._tools.values())

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        """建立连接并完成 initialize 握手。"""
        if self._state is McpClientState.READY:
            return
        if self._state is McpClientState.INITIALIZING:
            raise McpConnectionError("MCP 客户端正在初始化中")
        if self._state is McpClientState.CLOSED:
            raise McpConnectionError("MCP 客户端已关闭，不能重复使用")

        self._state = McpClientState.INITIALIZING
        try:
            if self._transport is None:
                self._transport = self._build_transport()

            # 🔴 连接时再查一次目标地址：DNS 可以重绑定，只在"添加配置"时查不够
            if self._config.transport is McpTransportType.HTTP and self._config.url:
                target_issue = await check_url_target(self._config.url)
                if target_issue is not None:
                    raise McpConnectionError(target_issue)

            await self._transport.start()

            response = await self._transport.send_request(
                build_request(self._next_id(), "initialize", {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": self._client_name, "version": self._client_version},
                }),
                timeout=self._timeout,
            )
            raise_for_error(response)

            result = response.get("result")
            if not isinstance(result, dict):
                raise McpProtocolError("initialize 响应缺少 result 对象")

            self._protocol_version = str(result.get("protocolVersion") or "")
            server_info = result.get("serverInfo")
            self._server_info = dict(server_info) if isinstance(server_info, dict) else {}
            capabilities = result.get("capabilities")
            self._capabilities = dict(capabilities) if isinstance(capabilities, dict) else {}

            # 通知传输层：后续请求带上协商后的协议版本（MCP 2025-03-26 起）
            setter = getattr(self._transport, "set_protocol_version", None)
            if callable(setter) and self._protocol_version:
                setter(self._protocol_version)

            # 握手第二步：告诉服务端"我准备好了"（通知，不等回复）
            await self._transport.send_notification(
                build_notification("notifications/initialized")
            )
            self._state = McpClientState.READY
        except Exception:
            self._state = McpClientState.ERROR
            await self.close()
            raise

    async def begin_close(self) -> bool:
        """原子地检查“无 in_flight 且未关闭”，并标记进入关闭流程。

        返回 False 表示当前有未完成请求 / 已在关闭中；调用方应转成 Busy。
        """
        async with self._request_gate:
            if self._closing or self._state is not McpClientState.READY:
                return False
            if self._in_flight > 0:
                return False
            self._closing = True
            return True

    async def cancel_close(self) -> None:
        """关闭流程被取消（例如磁盘删除失败）后重新允许请求。"""
        async with self._request_gate:
            if self._closing and self._in_flight == 0:
                self._closing = False

    async def _invalidate_session(self) -> None:
        """会话被服务端判定失效：标记终态、释放 transport、通知 Registry。

        🔴 顺序很重要：先把状态改成 SESSION_EXPIRED（后续调用立刻被拒），
           再关闭 transport（释放连接），最后通知 Registry 同步生命周期。
        🔴 close() 失败时状态会变成 CLOSE_FAILED，由 Registry 按阶段 4 的
           `cleanup_failed` 语义处理（该 Server 不再被重建）。
        """
        async with self._request_gate:
            self._state = McpClientState.SESSION_EXPIRED
            self._closing = True

        await self.close()

        # close() 成功会保留 SESSION_EXPIRED；无论成功与否都不再接受请求
        self._closing = True

        callback = self._on_session_expired
        if callback is not None:
            try:
                await callback(self)
            except Exception as exc:  # noqa: BLE001 - 回调失败不能掩盖会话失效
                logger.warning(
                    "MCP 会话失效回调失败 | server=%s type=%s",
                    self._config.name, type(exc).__name__,
                )

    async def close(self) -> bool:
        """关闭连接。

        返回 True 表示底层 transport 已成功释放；False 表示关闭失败。
        关闭失败不会把 Client 标记成 READY，也不会重新开放调用。

        🔴 保留终态：ERROR（初始化失败）与 SESSION_EXPIRED（会话失效）
           是"为什么不能用了"的可观测信息，不能被覆盖成普通 CLOSED。
        """
        if self._state is McpClientState.CLOSED and self._transport is None:
            return True

        transport = self._transport
        if transport is None:
            # 之前可能已经释放过 transport；只有历史 close 失败时仍视为失败。
            success = self._state is not McpClientState.CLOSE_FAILED
            if success and self._state not in _PRESERVED_TERMINAL_STATES:
                self._state = McpClientState.CLOSED
            self._closing = False
            return success

        try:
            await transport.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败必须可观察，不能假装成功
            self._close_error = type(exc).__name__
            if self._state is not McpClientState.ERROR:
                self._state = McpClientState.CLOSE_FAILED
            logger.warning(
                "MCP transport 关闭失败 | server=%s type=%s",
                self._config.name, type(exc).__name__,
            )
            return False

        self._transport = None
        # 保留 ERROR / SESSION_EXPIRED：调用方需要知道"是初始化失败/会话失效"
        # 而不是"正常关闭"
        if self._state not in _PRESERVED_TERMINAL_STATES:
            self._state = McpClientState.CLOSED
        self._closing = False
        return True

    async def __aenter__(self) -> "McpClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    # ------------------------------------------------------------------ 能力发现

    async def list_tools(self) -> ToolDiscovery:
        """拉取工具列表，并逐个过 extensions 的校验。"""
        async with self._request_gate:
            self._require_ready()
            if self._closing:
                raise McpConnectionError("MCP 客户端正在关闭，不能发起新请求")
            assert self._transport is not None
            self._in_flight += 1
        try:
            response = await self._transport.send_request(
                build_request(self._next_id(), "tools/list", {}),
                timeout=self._timeout,
            )
        except McpSessionExpiredError:
            # 🔴 会话失效：不重试、不重建，直接让调用方看到明确失败
            await self._invalidate_session()
            raise
        finally:
            async with self._request_gate:
                self._in_flight = max(0, self._in_flight - 1)
        raise_for_error(response)

        result = response.get("result")
        raw_tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(raw_tools, list):
            raise McpProtocolError("tools/list 响应的 result.tools 必须是数组")

        accepted: list[McpToolDescriptor] = []
        rejected: list[ValidationIssue] = []
        for raw_tool in raw_tools:
            validated = validate_tool_descriptor(
                tool_payload(raw_tool), server_name=self._config.name
            )
            if validated.valid:
                assert validated.value is not None
                accepted.append(validated.value)
            else:
                rejected.extend(validated.issues)

        self._tools = {tool.tool_name: tool for tool in accepted}
        return ToolDiscovery(tools=tuple(accepted), rejected=tuple(rejected))

    # ------------------------------------------------------------------ 工具调用

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        confirmed: bool = False,
    ) -> ToolExecutionOutcome:
        """调用一个工具。**唯一入口**，安全策略在这里强制生效。

        参数
        ----
        tool_name   工具名（必须是 list_tools 发现过的）
        arguments   传给工具的参数
        confirmed   用户是否已确认。策略为 CONFIRM 且 confirmed=False 时**不会执行**。
        """
        async with self._request_gate:
            if self._state is not McpClientState.READY or self._closing:
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.FAILED,
                    tool_name=tool_name,
                    error=self._not_ready_reason(),
                )

            descriptor = self._tools.get(tool_name)
            if descriptor is None:
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.FAILED,
                    tool_name=tool_name,
                    error=f"工具未发现：{tool_name}（请先调用 list_tools）",
                )

            # 🔴 MCP-02：真正发 tools/call 之前，按工具声明的 Input Schema
            #    在**后端本地**校验参数。放在安全策略**之前**，
            #    这样非法参数既不会执行、也不会进入"等待用户确认"的暂停流程
            #    （用户不该被要求批准一个本来就非法的调用）。
            #
            #    全部 fail closed：Schema 缺失 / 畸形 / 含不受支持关键字、
            #    参数类型或必填或枚举不符、出现 additionalProperties=false
            #    禁止的字段、体积或嵌套超限 —— 一律拒绝执行，
            #    **绝不静默删除非法参数后继续**。
            issues = validate_tool_arguments(descriptor.input_schema, arguments)
            if issues:
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.FAILED,
                    tool_name=tool_name,
                    error=(
                        "工具参数未通过 Input Schema 校验，本次调用未执行："
                        + describe_issues(issues)
                    ),
                    rule="argument_schema_invalid",
                )

            # 🔴 没有传入策略时用默认策略（三张名单全空 = 全部需要确认）
            policy = self._policy if self._policy is not None else McpTrustPolicy()
            decision = decide_tool_policy(descriptor, policy)
            rule = ",".join(decision.matched_rules)

            if decision.permission is ToolPermission.BLOCKED:
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.BLOCKED,
                    tool_name=tool_name,
                    permission=decision.permission,
                    error=decision.reason,
                    rule=rule,
                )

            if decision.permission is ToolPermission.CONFIRM and not confirmed:
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.CONFIRMATION_REQUIRED,
                    tool_name=tool_name,
                    permission=decision.permission,
                    error=decision.reason,
                    rule=rule,
                )

            # 🔴 真正要发请求了才占住 in_flight；准入与增加是原子的。
            self._in_flight += 1

        assert self._transport is not None
        try:
            response = await self._transport.send_request(
                build_request(self._next_id(), "tools/call", {
                    "name": tool_name,
                    "arguments": dict(arguments or {}),
                }),
                timeout=self._tool_timeout,
            )
            raise_for_error(response)

            result = response.get("result")
            if not isinstance(result, dict):
                raise McpProtocolError("tools/call 响应缺少 result 对象")

            text = extract_text(result)
            if result.get("isError"):
                return ToolExecutionOutcome(
                    status=ToolExecutionStatus.FAILED,
                    tool_name=tool_name,
                    permission=decision.permission,
                    text=text,
                    error=text or "工具执行返回错误",
                    rule=rule,
                )
            return ToolExecutionOutcome(
                status=ToolExecutionStatus.EXECUTED,
                tool_name=tool_name,
                permission=decision.permission,
                text=text,
                rule=rule,
            )
        except McpSessionExpiredError:
            # 🔴 绝不自动重放：服务端可能已经执行过这次调用，重发会造成副作用执行两次。
            #    这里只把 Client 标记为失效并返回明确错误，重连由管理员触发。
            await self._invalidate_session()
            return ToolExecutionOutcome(
                status=ToolExecutionStatus.FAILED,
                tool_name=tool_name,
                permission=decision.permission,
                error=(
                    "MCP 会话已失效（服务端返回 HTTP 404），本次调用未重试；"
                    "请在 MCP 管理页重新连接该 Server 后再试"
                ),
                rule=rule,
            )
        except (McpTimeoutError, McpRemoteError, McpConnectionError, McpProtocolError) as exc:
            return ToolExecutionOutcome(
                status=ToolExecutionStatus.FAILED,
                tool_name=tool_name,
                permission=decision.permission,
                error=str(exc),
                rule=rule,
            )
        finally:
            async with self._request_gate:
                self._in_flight = max(0, self._in_flight - 1)

    # ------------------------------------------------------------------ 内部

    def _next_id(self) -> int:
        self._next_request_id += 1
        return self._next_request_id

    def _require_ready(self) -> None:
        if self._state is not McpClientState.READY:
            raise McpConnectionError(self._not_ready_reason())

    def _not_ready_reason(self) -> str:
        """把"为什么不能调用"说清楚：会话失效 / 正在关闭 / 其他未就绪。"""
        if self._state is McpClientState.SESSION_EXPIRED:
            return (
                "MCP 会话已失效，本次调用未执行也未重试；"
                "请在 MCP 管理页重新连接该 Server"
            )
        if self._closing:
            return "MCP 客户端正在关闭，不能发起新请求"
        return f"MCP 客户端未就绪（state={self._state.value}）"

    def _build_transport(self) -> BaseTransport:
        transport = self._config.transport
        if transport is McpTransportType.STDIO:
            if not self._config.command:
                raise McpConnectionError("stdio 配置缺少 command")
            # 🔴 进程启动前的最后一道边界：任何来源的配置都必须过白名单
            reason = check_stdio_allowed(self._config.command, self._config.args)
            if reason is not None:
                raise McpConnectionError(reason)
            return StdioTransport(
                self._config.command,
                self._config.args,
                self._config.env,
            )
        if transport is McpTransportType.HTTP:
            if not self._config.url:
                raise McpConnectionError("http 配置缺少 url")
            headers = self._resolve_auth_headers()
            return HttpTransport(
                self._config.url, headers=headers, timeout=self._timeout,
            )
        raise McpConnectionError(f"不支持的传输方式：{transport.value}")

    def _resolve_auth_headers(self) -> dict[str, str]:
        """把配置里的**环境变量引用**解析成真实请求头。

        🔴 令牌只在内存里存在，不写回 config、不进日志、不进异常文本。
        🔴 变量未设置时直接报"未配置"，而不是静默用空串发出去 ——
           空 Bearer 会让服务端返回 401，排查方向会跑到 URL 上。
        """
        headers: dict[str, str] = {}
        for header_name, env_name in self._config.headers_env.items():
            value = os.getenv(env_name)
            if not value:
                raise McpCredentialError(
                    f"认证请求头 {header_name} 引用的环境变量 {env_name} 未设置")
            headers[header_name] = value

        auth = self._config.auth
        if auth is not None and auth.type is McpAuthType.BEARER:
            assert auth.token_env is not None
            token = os.getenv(auth.token_env)
            if not token:
                raise McpCredentialError(
                    f"Bearer 认证引用的环境变量 {auth.token_env} 未设置")
            headers["Authorization"] = f"Bearer {token}"

        return headers
