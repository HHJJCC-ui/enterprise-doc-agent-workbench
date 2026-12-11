"""安全响应头（SEC-07）。

覆盖范围
---------------------------------------
    纯 ASGI 中间件，在 `http.response.start` 追加响应头，因此覆盖：
      - 正常响应（200 / 201 / 204）；
      - 401 / 403 / 404 / 409 / 422 / 429 等由 ExceptionMiddleware 生成的响应；
      - CORS 预检（OPTIONS）；
      - Swagger / OpenAPI 文档路由；
      - 🔴 未捕获异常：Starlette 的 ServerErrorMiddleware 位于用户中间件**外层**，
        它生成的 500 不会经过本中间件。因此这里**主动兜住**未捕获异常，
        在响应尚未开始时自行生成带安全头的 500；若响应已开始（流式）则原样抛出。

为什么不设置 CSP
---------------------------------------
    后端只返回 JSON，不提供浏览器页面（真实前端是独立的 Vite 应用，由 nginx 提供）。
    唯一由后端提供的浏览器页面是 Swagger UI（/docs、/redoc），
    它依赖内联脚本与样式 —— 直接加 CSP 会破坏文档页面。
    对 JSON 响应设置 CSP 没有任何实际意义。

为什么 HSTS 只在 HTTPS 上发送
---------------------------------------
    🔴 默认**不信任** `X-Forwarded-Proto`：任何客户端都能伪造该头，
       伪造后会在 HTTP 部署上误发 HSTS，把浏览器锁死在 HTTPS 上。
       只有在 TLS 于可信反向代理终止、且代理会覆写该头时，
       才显式设置 `SECURITY_HEADERS_TRUST_FORWARDED_PROTO=true`。
"""
from __future__ import annotations

import logging

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings

logger = logging.getLogger(__name__)


def _is_https(scope: Scope, headers: Headers) -> bool:
    """判定本次请求是否确实是 HTTPS。"""
    if scope.get("scheme") == "https":
        return True
    cfg = settings.security_headers
    if not cfg.trust_forwarded_proto:
        return False
    # 只在显式信任时采用；代理必须覆写该头。
    return headers.get("x-forwarded-proto", "").strip().lower() == "https"


def build_security_headers(scope: Scope, headers: Headers) -> list[tuple[str, str]]:
    """构造本次响应应追加的安全头（不含已存在的同名头）。"""
    cfg = settings.security_headers
    out: list[tuple[str, str]] = [
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
        ("Permissions-Policy", "geolocation=(), microphone=(), camera=()"),
    ]
    if cfg.cache_control:
        out.append(("Cache-Control", cfg.cache_control))
    if cfg.hsts_enabled and _is_https(scope, headers):
        value = f"max-age={cfg.hsts_max_age}"
        if cfg.hsts_include_subdomains:
            value += "; includeSubDomains"
        out.append(("Strict-Transport-Security", value))
    return out


class SecurityHeadersMiddleware:
    """为每个 HTTP 响应追加安全响应头。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cfg = settings.security_headers
        if not cfg.enabled:
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        wanted = build_security_headers(scope, request_headers)
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                # 🔴 不覆盖已存在的同名头：避免与可信代理设置的响应头重复或冲突。
                for name, value in wanted:
                    if name not in headers:
                        headers[name] = value
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            if started:
                # 响应已开始（流式 / SSE），不能再发一个响应：原样抛出。
                raise
            # 🔴 未捕获异常：ServerErrorMiddleware 在本中间件外层，
            #    它生成的 500 不会带上安全头。这里生成等价的 500 并补齐安全头。
            logger.exception("请求未处理异常（已由安全头中间件生成 500）")
            response = PlainTextResponse("Internal Server Error", status_code=500)
            await response(scope, receive, send_with_headers)
