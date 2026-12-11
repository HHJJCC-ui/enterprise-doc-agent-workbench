"""MCP 的 JSON-RPC 2.0 协议层（纯函数，不做 IO）。

职责边界
--------
只负责"消息长什么样"：
    - 构造 request / notification
    - 解码一行 JSON
    - 把 JSON-RPC error 转成异常
    - 把 MCP 的 tool 对象映射成 extensions 能校验的形状

不负责：读写管道、发 HTTP、超时、连接状态。那些在 transport / client 里。

🔴 为什么不引入官方 `mcp` SDK
    本项目未安装它，而 MCP 在 2024-11-05 版里用到的只是 JSON-RPC 2.0 的一个子集
    （initialize / notifications/initialized / tools/list / tools/call）。
    为了这 4 个方法引入一个新依赖 + 它的传递依赖，收益小于成本。
    协议层是纯函数，随时可以替换成 SDK。

🔴 字段名差异（最容易踩的坑）
    MCP 规范里工具的参数 schema 叫 `inputSchema`（camelCase），
    而本项目 extensions 的 `McpToolDescriptor` 用 `input_schema`（snake_case）。
    转换只在 `tool_payload()` 一处发生，避免两边各写一套。
"""

from __future__ import annotations

import json
from typing import Any

from app.mcp.errors import McpProtocolError, McpRemoteError

# 客户端声明支持的协议版本。服务端可以协商成别的版本，我们只做记录。
PROTOCOL_VERSION = "2024-11-05"


def build_request(request_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造一个 JSON-RPC 2.0 请求。

    id 由客户端分配；同一连接内必须唯一，否则响应无法对应。
    """
    message: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
    }
    if params is not None:
        message["params"] = params
    return message


def build_notification(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造一个 JSON-RPC 2.0 通知（没有 id，服务端不回复）。"""
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    return message


def decode(raw: str) -> dict[str, Any]:
    """把一行文本解码成 JSON 对象。

    🔴 非 JSON、非对象都抛 McpProtocolError：
       把它们当成"空响应"会让上层误以为超时，排查方向完全错。
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise McpProtocolError(f"MCP 响应不是合法 JSON：{raw[:120]!r}") from exc

    if not isinstance(data, dict):
        raise McpProtocolError(f"MCP 响应必须是 JSON 对象，实际是 {type(data).__name__}")
    return data


def raise_for_error(message: dict[str, Any]) -> None:
    """如果响应里带 error，转成 McpRemoteError 抛出。

    在拿到 result 之前必须先调它，否则会把错误响应当成成功结果继续解析。
    """
    error = message.get("error")
    if not error:
        return
    if isinstance(error, dict):
        raise McpRemoteError(
            error.get("code"),
            str(error.get("message") or "未知错误"),
            error.get("data"),
        )
    raise McpRemoteError(None, str(error))


def tool_payload(raw_tool: Any) -> dict[str, Any]:
    """把 MCP 的 tool 对象映射成 extensions 能校验的原始 dict。

    只挑 4 个字段，其余（title / outputSchema 等）忽略：
    `validate_tool_descriptor` 本来就不拒绝未知字段，这里少传不会报错。
    """
    tool = raw_tool if isinstance(raw_tool, dict) else {}
    return {
        "name": tool.get("name"),
        "description": tool.get("description"),
        # 🔴 camelCase -> snake_case 的唯一转换点
        "input_schema": tool.get("inputSchema"),
        "annotations": tool.get("annotations"),
    }


def extract_text(result: dict[str, Any]) -> str:
    """从 tools/call 的 result 里取出可读文本。

    MCP 规定 content 是数组，元素形如 {"type": "text", "text": "..."}。
    非 text 类型（image / resource）暂不处理，只标注类型，避免把二进制塞进回答。
    """
    content = result.get("content")
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        else:
            parts.append(f"[{item.get('type', 'unknown')} 类型内容未展示]")
    return "\n".join(parts)
