"""把已校验的 DNS 结果绑定到实际 TCP 连接。

实现依据（当前依赖版本）
------------------------
    httpx 0.28.1 / httpcore 1.0.9：
        `httpcore.AnyIOBackend.connect_tcp(host, port, ...)` 最终调用
        `anyio.connect_tcp(remote_host=host, ...)`。
    因此只要把**已经校验过的 IP 字符串**作为 `host` 传进去，
    anyio 就不会再次解析原始域名，DNS rebinding 窗口被关闭。

保留的语义
----------
    - TLS SNI 与证书校验仍使用 httpcore 从 URL 取得的原始域名；
    - HTTP Host 头仍由 httpx 按原始 URL 生成；
    - 本模块只替换网络后端，不改协议层与响应解析。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpcore
import httpx

from app.mcp.ssrf import check_target


class PinnedAnyIOBackend(httpcore.AnyIOBackend):
    """连接前重新校验目标，并只连接返回的 IP。"""

    def __init__(self, url: str) -> None:
        self._url = url

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        result = await check_target(self._url)
        if result.reason is not None:
            raise httpcore.ConnectError(result.reason)

        # 防御性一致性检查：后端收到的 host/port 必须与校验目标一致
        parts = urlsplit(self._url)
        expected_host = (parts.hostname or "").lower().rstrip(".")
        expected_port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        if (
            host.lower().rstrip(".") != expected_host
            or port != expected_port
        ):
            raise httpcore.ConnectError("实际连接目标与安全校验目标不一致")

        if not result.addresses:
            raise httpcore.ConnectError("没有经过安全校验的可连接地址")

        last_error: Exception | None = None
        for address in result.addresses:
            try:
                # 关键：传 IP，不传原始域名 -> anyio 不做二次 DNS
                return await super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_error = exc

        raise last_error or httpcore.ConnectError("连接所有已校验地址均失败")


class PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """使用 PinnedAnyIOBackend 的 httpx 异步传输。"""

    def __init__(self, url: str, **kwargs) -> None:
        super().__init__(**kwargs)
        original = self._pool
        # 复用 httpx 已构建好的 TLS 配置（verify=True 时证书校验保持开启）；
        # 只替换 network_backend，避免绕过任何协议层检查。
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=original._ssl_context,
            max_connections=original._max_connections,
            max_keepalive_connections=original._max_keepalive_connections,
            keepalive_expiry=original._keepalive_expiry,
            http1=original._http1,
            http2=original._http2,
            retries=original._retries,
            local_address=original._local_address,
            socket_options=original._socket_options,
            network_backend=PinnedAnyIOBackend(url),
        )
