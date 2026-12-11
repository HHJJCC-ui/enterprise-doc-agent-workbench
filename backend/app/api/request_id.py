"""请求追踪 ID（阶段16E-1，G1）。

设计要点：
    - 纯 ASGI 中间件，只在 `http.response.start` 追加 Header，不缓冲 body（SSE 安全）；
    - 服务端生成 UUID4 hex；客户端可通过 X-Request-ID 传入，但必须通过格式校验，
      非法值直接丢弃并重新生成（不信任任意客户端输入，防日志注入）；
    - request_id 写入 `scope["state"]`，路由显式读取并作为参数传给 Service；
    - 不使用全局变量/线程局部变量，并发请求天然隔离。

边界：
    - 不改 API JSON 响应体；
    - 不改变业务行为、状态码；
    - 未捕获异常由 Starlette ServerErrorMiddleware（中间件外层）生成 500，
      该响应无法追加 Header —— 已在文档中声明，并记录日志保留追踪线索。
"""
from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
STATE_KEY = "request_id"
SOURCE_KEY = "request_id_source"

# 允许的字符集与长度：够长以保证唯一性，够严以阻止控制字符/空白/日志注入。
_ALLOWED_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")

logger = logging.getLogger(__name__)


def is_valid_request_id(value: str | None) -> bool:
    """客户端传入的 request_id 是否可安全采用。"""
    if not isinstance(value, str):
        return False
    return bool(_ALLOWED_RE.fullmatch(value))


def new_request_id() -> str:
    """服务端生成请求追踪 ID（UUID4 hex，32 字符）。"""
    return uuid.uuid4().hex


class RequestIDMiddleware:
    """为每个 HTTP 请求确定唯一 request_id，并写入响应 Header。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER)
        if is_valid_request_id(incoming):
            request_id = incoming  # type: ignore[assignment]
            source = "client"
        else:
            request_id = new_request_id()
            source = "server"

        state = scope.setdefault("state", {})
        state[STATE_KEY] = request_id
        state[SOURCE_KEY] = source

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        except Exception:
            # 未捕获异常会越过本中间件，由外层 ServerErrorMiddleware 生成 500，
            # 该响应无法追加 Header；此处至少把 request_id 写进日志保留追踪线索。
            logger.exception("请求未处理异常 | request_id=%s", request_id)
            raise
