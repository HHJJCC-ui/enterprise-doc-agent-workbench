"""MCP 传输层抽象。

为什么要抽象
------------
STDIO 和 HTTP 的差异很大：
    STDIO  一个长连接，消息按行流动，请求/响应靠 id 对应，需要后台读任务；
    HTTP   一问一答，每个 POST 自带响应，没有"后台读"这回事。

但客户端只关心一件事：**发一个请求，拿回匹配的响应**。
所以抽象只暴露 4 个方法，两个传输各自实现，客户端完全不感知差异。

🔴 传输层不做协议解析
   `send_request` 收到的是已经构造好的 JSON-RPC dict，返回的是解码后的 dict。
   字段校验、error 转换由 protocol.py 负责，传输层只搬消息。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BaseTransport(ABC):
    """一次 MCP 连接的传输实现。"""

    @abstractmethod
    async def start(self) -> None:
        """建立连接（起子进程 / 建 HTTP 客户端）。

        失败抛 McpConnectionError。
        """

    @abstractmethod
    async def send_request(self, message: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """发送请求并等待匹配的响应。

        参数
        ----
        message  已构造好的 JSON-RPC 请求（含 id）
        timeout  等待响应的秒数

        返回
        ----
        解码后的 JSON-RPC 响应 dict（**未做 error 检查**，由调用方 raise_for_error）

        失败抛 McpTimeoutError / McpConnectionError / McpProtocolError。
        """

    @abstractmethod
    async def send_notification(self, message: dict[str, Any]) -> None:
        """发送通知（没有 id，不等回复）。"""

    @abstractmethod
    async def close(self) -> None:
        """释放资源。

        🔴 必须可重复调用且不抛异常：客户端在异常路径里会再调一次。
        """
