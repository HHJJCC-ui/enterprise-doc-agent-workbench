"""HTTP 传输：通过 Streamable HTTP 与 MCP Server 通信。

协议形态（MCP 2025-03-26 的 Streamable HTTP）
-------------------------------------------
    每个 JSON-RPC 消息 = 一次 HTTP POST（Content-Type: application/json）
    客户端声明 `Accept: application/json, text/event-stream`。
    服务端可以返回：
        - application/json          直接给一个 JSON 响应
        - text/event-stream         SSE 流，逐条推送消息（可能是多条）
    服务端可能在 initialize 响应头里给 `Mcp-Session-Id`，
    后续请求必须带上它，否则服务端会认为你换了个会话。
    协商出版本后，后续请求带 `Mcp-Protocol-Version`。

🔴 与 STDIO 的本质差别
    STDIO 是**长连接 + 后台读**：一条管道持续流动，请求响应靠 id 对应。
    HTTP 是**一问一答**：每个 POST 自带它的响应，没有"后台读"这回事。

🔴 SSE 必须**边读边挑 id**，不能 `await response.text()`
    部分 Server 的 SSE 流在给出响应后仍保持连接（用于后续服务端通知）。
    先读完整个 body 会一直等到超时，表现为"连接超时"，其实是协议用法错。
    这里用 `client.stream()` + `aiter_lines()`，一旦读到本请求的 id 就返回并关闭流。

🔴 明确**不支持**旧版 HTTP+SSE（2024-11-05）
    那个版本要求先 GET 一个事件流、再从 `endpoint` 事件里拿 POST 地址。
    本传输不做这件事；对这类 Server 会表现为 initialize 收不到响应。
    这是"不支持"，不是"支持得不完整"。

🔴 SSE 必须有**总时限**，httpx 的 read timeout 不是总时限
    httpx 的 `timeout` 是**每次读操作**的超时：只要服务端每 25 秒发一个
    keep-alive 注释行，读取就会一直成功，整个请求可以挂几个小时。
    所以这里额外用 `asyncio.timeout()` 给整次 POST（含 SSE 流）套一个
    单调时钟 Deadline：每收到一个事件**不会**重新计时，
    keep-alive 也不能延长它。到点后取消读取并关闭响应流。

🔴 会话失效（HTTP 404）与普通 404 必须区分
    只有「已经拿到过 Mcp-Session-Id」之后的 404 才判定为会话失效
    （`McpSessionExpiredError`）；initialize 阶段的 404 是端点不存在。
    会话失效后本传输**拒绝再发任何请求**，也不清空重试 —— 是否重连由
    上层（Registry / 管理页）决定，工具调用绝不自动重放。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from collections.abc import Mapping
from typing import Any

import httpx

from app.mcp.pinned_transport import PinnedAsyncHTTPTransport
from app.mcp.errors import (
    McpAuthError,
    McpConnectionError,
    McpProtocolError,
    McpSessionExpiredError,
    McpTimeoutError,
)
from app.mcp.transport import BaseTransport

logger = logging.getLogger(__name__)

# 建连与读取的默认超时（秒）。单次请求会用自己的 timeout 覆盖。
_DEFAULT_TIMEOUT = 30.0
# 单条 SSE 消息的体积上限（防止服务端推一个巨大事件撑爆内存）
_MAX_MESSAGE_CHARS = 2 * 1024 * 1024

# 整次 HTTP 请求（含 SSE 流）的总时限环境变量。
# 🔴 用 os.getenv 读，与 MCP_SERVERS_FILE / SKILL_ROOT / MCP_DNS_TIMEOUT_SECONDS 一致；
#    写进 .env 不会生效（pydantic-settings 只把 .env 读进 Settings，不写 os.environ）。
SSE_TOTAL_TIMEOUT_ENV = "MCP_HTTP_SSE_TOTAL_TIMEOUT"
# 默认 120 秒：正常工具调用（tools/call 超时 60s）不会被误砍，
# 但服务端只发 keep-alive 的挂死请求一定会在两分钟内结束。
DEFAULT_TOTAL_TIMEOUT = 120.0
# 合法区间：小于 1 秒会砍掉正常握手；大于 1 小时等于没有限制。
_MIN_TOTAL_TIMEOUT = 1.0
_MAX_TOTAL_TIMEOUT = 3600.0
# 判定"是不是总时限造成的超时"的容差（秒）。
# 🔴 为什么不用 `asyncio.timeout(...).expired()`：httpcore 的 anyio 后端会把
#    外层取消转换成 TimeoutError 再映射成 httpx.ReadTimeout，
#    于是 `expired()` 拿不到真值。用单调时钟比较"是否已过 deadline"最可靠。
_DEADLINE_EPSILON = 0.05


def resolve_total_timeout() -> float:
    """读取总时限配置；缺失/非法时回退默认值（绝不让配置错误炸掉启动）。"""
    raw = (os.getenv(SSE_TOTAL_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_TOTAL_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "MCP HTTP 总时限配置不是数字，已回退默认值 | env=%s", SSE_TOTAL_TIMEOUT_ENV)
        return DEFAULT_TOTAL_TIMEOUT
    if not math.isfinite(value) or value < _MIN_TOTAL_TIMEOUT or value > _MAX_TOTAL_TIMEOUT:
        logger.warning(
            "MCP HTTP 总时限超出范围（%.1f~%.1f 秒），已回退默认值 | value=%s",
            _MIN_TOTAL_TIMEOUT, _MAX_TOTAL_TIMEOUT, raw,
        )
        return DEFAULT_TOTAL_TIMEOUT
    return value


class SseDecoder:
    """增量 SSE 解码器：逐行喂入，凑满一个事件就返回一条 JSON-RPC 消息。

    为什么不用一次性 `parse_sse_messages`：流式读取时消息是一条条到达的，
    全部攒到流结束再解析就失去了"提前返回"的意义。
    """

    def __init__(self) -> None:
        self._data: list[str] = []

    def feed_line(self, line: str) -> dict[str, Any] | None:
        text = line.rstrip("\r")
        if not text:
            return self.flush()
        if text.startswith(":"):
            return None  # 注释 / keep-alive
        if text.startswith("data:"):
            self._data.append(text[5:].lstrip())
        return None

    def flush(self) -> dict[str, Any] | None:
        if not self._data:
            return None
        payload = "\n".join(self._data)
        self._data.clear()
        if len(payload) > _MAX_MESSAGE_CHARS:
            raise McpProtocolError("SSE 单条消息过大，已拒绝解析")
        try:
            data = json.loads(payload)
        except ValueError:
            return None  # 坏事件跳过，不打断整条流
        return data if isinstance(data, dict) else None


def parse_sse_messages(text: str) -> list[dict[str, Any]]:
    """把一段 SSE 文本解析成若干 JSON-RPC 消息（测试与诊断用）。

    只关心 `data:` 行；`event:` / `id:` / 注释行忽略。
    一个事件由空行分隔；`data:` 可以出现多次，按规范用换行拼接。
    """
    decoder = SseDecoder()
    messages: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        message = decoder.feed_line(raw_line)
        if message is not None:
            messages.append(message)
    tail = decoder.flush()
    if tail is not None:
        messages.append(tail)
    return messages


class HttpTransport(BaseTransport):
    """用 HTTP POST 跑 JSON-RPC。"""

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        total_timeout: float | None = None,
    ) -> None:
        self._url = url
        # 🔴 只存"已解析好的请求头值"（认证令牌在连接时从环境变量取出），
        #    不存环境变量名，也不对外暴露。
        self._extra_headers = dict(headers or {})
        self._timeout = timeout
        # 整次请求（含 SSE 流）的总时限；None = 读环境变量/默认值
        self._total_timeout = (
            resolve_total_timeout() if total_timeout is None else float(total_timeout)
        )
        self._client: httpx.AsyncClient | None = None
        self._session_id: str | None = None
        self._protocol_version = ""
        self._closed = False
        # 🔴 会话被服务端判定失效后置 True：本传输不再发送任何请求
        self._session_invalid = False

    @property
    def session_id(self) -> str | None:
        """服务端在 initialize 时下发的会话 id（没有则为 None）。"""
        return self._session_id

    @property
    def total_timeout(self) -> float:
        """整次请求的总时限（秒），供测试与诊断读取。"""
        return self._total_timeout

    @property
    def session_invalid(self) -> bool:
        """会话是否已被判定失效（失效后不再发送任何请求）。"""
        return self._session_invalid

    def set_protocol_version(self, version: str) -> None:
        """协商完成后由客户端告知实际协议版本，后续请求带上对应请求头。"""
        self._protocol_version = (version or "").strip()

    async def start(self) -> None:
        if self._client is not None:
            return
        try:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                # 🔴 绝不跟随重定向：公网地址 302 到 127.0.0.1 就绕过了 SSRF 检查
                follow_redirects=False,
                # 🔴 禁止环境代理：代理会绕过 DNS pinning 与 SSRF 校验
                trust_env=False,
                transport=PinnedAsyncHTTPTransport(
                    self._url,
                    verify=True,
                    trust_env=False,
                    http2=False,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 客户端构造失败极少见
            raise McpConnectionError(f"创建 HTTP 客户端失败：{exc}") from exc

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001 - 关闭阶段不抛
                pass

    # ------------------------------------------------------------------ 发送

    async def send_request(self, message: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        if self._client is None:
            raise McpConnectionError("HTTP 传输尚未启动")
        self._reject_if_session_invalid()

        message_id = message.get("id")
        loop = asyncio.get_running_loop()
        deadline_at = loop.time() + self._total_timeout
        try:
            # 🔴 总时限：包住"发请求 + 读完整条 SSE 流"。
            #    它在流内部收到事件时**不会**重新计时，keep-alive 也延长不了。
            async with asyncio.timeout(self._total_timeout):
                async with self._client.stream(
                    "POST", self._url, json=message, headers=self._headers(), timeout=timeout
                ) as response:
                    content_type = response.headers.get("content-type", "").lower()

                    if response.status_code >= 300:
                        await response.aread()
                        self._raise_http_error(response, message)

                    # 只在成功响应上记录会话 id：错误响应里的头不可信
                    self._capture_session(response)

                    if "text/event-stream" in content_type:
                        decoder = SseDecoder()
                        async for line in response.aiter_lines():
                            candidate = decoder.feed_line(line)
                            if candidate is None:
                                continue
                            if candidate.get("id") == message_id:
                                return candidate
                            # 没有 id 的是通知/日志，跳过
                        tail = decoder.flush()
                        if tail is not None and tail.get("id") == message_id:
                            return tail
                        raise McpProtocolError(
                            f"SSE 流结束时仍未收到 id={message_id!r} 的响应")

                    raw = await response.aread()
                    return self._pick_from_body(raw, message_id)

        except (TimeoutError, httpx.TimeoutException) as exc:
            # 到了总时限：httpx 的单次 read timeout 也会重置，唯一可靠的判据是
            # "现在是否已经越过本次请求的 deadline"。
            if loop.time() >= deadline_at - _DEADLINE_EPSILON:
                # asyncio.timeout 到点后取消读取；退出 with 时响应流已被关闭，
                # 连接不会留在池里被下一次请求复用。
                raise McpTimeoutError(
                    f"MCP 请求超过总时限（{self._total_timeout:g}s），已中止并关闭响应流"
                ) from exc
            # 🔴 三类超时分别给出可诊断的说法，不能一律说"等待响应超时"
            if isinstance(exc, httpx.ConnectTimeout):
                raise McpTimeoutError("连接 MCP Server 超时") from exc
            if isinstance(exc, (httpx.WriteTimeout, httpx.PoolTimeout)):
                raise McpTimeoutError("向 MCP Server 发送请求超时") from exc
            raise McpTimeoutError(f"等待 MCP 响应超时（{timeout}s）") from exc
        except httpx.HTTPError as exc:
            raise McpConnectionError(f"连接 MCP Server 失败：{exc}") from exc

    async def send_notification(self, message: dict[str, Any]) -> None:
        if self._client is None:
            raise McpConnectionError("HTTP 传输尚未启动")
        self._reject_if_session_invalid()
        loop = asyncio.get_running_loop()
        deadline_at = loop.time() + self._total_timeout
        try:
            # 通知同样受总时限约束：服务端不返回 202 时不能无限挂着
            async with asyncio.timeout(self._total_timeout):
                async with self._client.stream(
                    "POST",
                    self._url,
                    json=message,
                    headers=self._headers(),
                    timeout=self._timeout,
                ) as response:
                    await response.aread()
                    if response.status_code >= 300:
                        self._raise_http_error(response, message)
                    self._capture_session(response)
        except (TimeoutError, httpx.TimeoutException) as exc:
            if loop.time() >= deadline_at - _DEADLINE_EPSILON:
                raise McpTimeoutError(
                    f"MCP 通知超过总时限（{self._total_timeout:g}s）") from exc
            if isinstance(exc, httpx.ConnectTimeout):
                raise McpTimeoutError("连接 MCP Server 超时") from exc
            raise McpTimeoutError("发送 MCP 通知超时") from exc
        except httpx.HTTPError as exc:
            raise McpConnectionError(f"连接 MCP Server 失败：{exc}") from exc

    # ------------------------------------------------------------------ 内部

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            # Streamable HTTP 要求同时声明接受 JSON 与 SSE
            "Accept": "application/json, text/event-stream",
            **self._extra_headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["Mcp-Protocol-Version"] = self._protocol_version
        return headers

    def _capture_session(self, response: httpx.Response) -> None:
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id

    def _reject_if_session_invalid(self) -> None:
        """会话失效后拒绝再发请求。

        🔴 不在这里重建会话：调用方（Registry / 管理页）必须显式重连，
           否则一次失败的 tools/call 可能被"自动恢复"成第二次执行。
        """
        if self._session_invalid:
            raise McpSessionExpiredError(
                "MCP 会话已失效，已停止使用旧 Session；请重新连接该 Server")

    def _mark_session_invalid(self) -> None:
        self._session_invalid = True
        # 🔴 立刻丢掉旧 id：任何后续请求都不允许再带它
        self._session_id = None

    def _raise_http_error(
        self, response: httpx.Response, message: Mapping[str, Any] | None = None,
    ) -> None:
        """把 HTTP 错误翻译成运行期异常。

        🔴 正文只截 300 字符，且不回显请求头 —— 认证令牌就在请求头里。
        🔴 404 需要区分两种情况：
           - 已经拿到过 Session ID，且本次不是 initialize → 会话失效；
           - 否则 → 端点不存在（普通连接错误）。
           把所有 404 都当会话失效会让"地址写错"被误报成"会话过期"，
           反过来则会拿着死 Session 反复重试。
        """
        status = response.status_code
        method = str((message or {}).get("method") or "")
        # 🔴 绝不把服务端响应正文拼进异常：它可能回显 Authorization 或密钥。
        #    只保留状态码与安全分类，足够诊断又不会泄露。
        if status in (401, 403):
            raise McpAuthError(f"MCP Server 拒绝认证（HTTP {status}）")
        if status == 404:
            if self._session_id and method != "initialize":
                self._mark_session_invalid()
                raise McpSessionExpiredError(
                    "MCP 会话已失效（服务端返回 HTTP 404），请重新连接该 Server")
            raise McpConnectionError(
                "MCP Server 返回 HTTP 404（端点不存在，响应正文已脱敏）")
        if 300 <= status < 400:
            raise McpConnectionError(
                f"MCP Server 返回重定向（HTTP {status}），已拒绝跟随")
        raise McpConnectionError(
            f"MCP Server 返回 HTTP {status}（响应正文已脱敏）")

    def _pick_from_body(self, raw: bytes, message_id: Any) -> dict[str, Any]:
        """从非 SSE 响应体里挑出属于本次请求的 JSON-RPC 消息。"""
        if not raw:
            raise McpProtocolError("MCP Server 返回了空响应体")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise McpProtocolError("MCP 响应不是 UTF-8 文本") from exc

        if not text.strip():
            raise McpProtocolError("MCP Server 返回了空响应体")
        if len(text) > _MAX_MESSAGE_CHARS:
            raise McpProtocolError("MCP 响应体过大，已拒绝解析")

        try:
            data = json.loads(text)
        except ValueError as exc:
            raise McpProtocolError(f"MCP 响应不是合法 JSON：{text[:120]!r}") from exc

        if isinstance(data, list):
            candidates = [item for item in data if isinstance(item, dict)]
        elif isinstance(data, dict):
            candidates = [data]
        else:
            raise McpProtocolError("MCP 响应必须是 JSON 对象或数组")

        for candidate in candidates:
            if candidate.get("id") == message_id:
                return candidate
        raise McpProtocolError(
            f"MCP 响应里没有找到 id={message_id!r} 的消息（收到 {len(candidates)} 条）")
