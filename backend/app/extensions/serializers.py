"""对外响应投影与白名单脱敏（共享纯逻辑 05）。

职责边界
--------
把**内部对象**投影成可以直接 `json.dumps` 的 dict，供未来的 HTTP 路由使用。

不负责：HTTP 路由、Pydantic 请求模型、数据库、MCP 连接、Tool 执行、Skill 加载。

🔴 为什么不能用 `dataclasses.asdict()` / `vars()` / `obj.__dict__`
   它们会把对象上的**全部字段**倒出来，包括：
       - `env`（API Key / Token）
       - `args`（可能含 `--token=xxx`）
   黑名单（"删掉 env 再返回"）也不安全：以后有人给模型加一个 `headers` 字段，
   黑名单没同步更新，凭据就自动泄露了。
   所以本文件用**显式白名单**：函数体里手写要暴露的键，一个都不多。

🔴 关于"运行状态"
   本模块**没有** MCP Client，拿不到连接状态、工具数量、最近探测时间。
   这些字段由调用方通过关键字参数传入；不传就是 `None`（含义是"尚未探测"），
   **绝不默认成 `disconnected`** —— 那会把"没探测过"说成"连不上"，误导排查方向。
"""

from __future__ import annotations

import re
from typing import Any

from app.extensions.enums import ServerStatus, SkillStatus, ToolPermission
from app.extensions.models import (
    McpServerConfig,
    McpToolDescriptor,
    SkillMetadata,
    ToolPolicyDecision,
)

# --------------------------------------------------------------------------
# 白名单：函数体按这些键手写输出。
# 常量在这里的作用是"契约声明 + 测试断言目标"：
# 测试会断言 `set(输出) == 常量`，所以谁往输出里多塞一个键，测试立刻红。
# --------------------------------------------------------------------------

# Server 对外字段。
# 🔴 刻意**不包含**：env / args / trusted / allowed_tools /
#    locally_verified_readonly_tools / blocked_tools / timeout_seconds。
SERVER_PUBLIC_KEYS = frozenset({
    "id", "name", "description", "transport", "enabled",
    "command", "url",
    # 配置来源：env（MCP_SERVERS_JSON）/ file（管理接口写入）
    "source",
    # 认证方式（none / bearer）。🔴 只给类型，不给 token_env、更不给令牌值
    "auth_type",
    # 以下为运行期字段，由调用方传入；无来源时为 None
    "status", "tool_count", "updated_at", "latency_ms", "error",
})

# Tool 对外字段。
# 🔴 刻意**不包含** annotations：那是外部 Server 的自我声明，不可信，
#    前端拿到只会被误导（"它说自己只读"），权限结论由 permission 表达。
TOOL_PUBLIC_KEYS = frozenset({
    "id", "name", "qualified_name", "description",
    "server_id", "server_name", "input_schema",
    "permission", "requires_confirmation",
})

# Skill 对外字段。
SKILL_PUBLIC_KEYS = frozenset({
    "name", "description", "status", "scenarios", "source", "updated_at", "reason",
})

# 绝对路径形态：Windows 盘符（C:\ / C:/）或 Unix 根（/ \）。
_ABSOLUTE_SOURCE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/])")


def _safe_source(value: str | None) -> str | None:
    """Skill 来源路径的对外安全化。

    🔴 绝对路径不对外暴露：它会泄露服务器的目录结构（用户名、部署路径）。
    只有相对路径才返回；其余一律 None（含义是"不展示"，不是"没有来源"）。
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if _ABSOLUTE_SOURCE_RE.match(text):
        return None
    # 含 .. 的路径也不展示（可能是拼接出来的越界路径）
    if ".." in text.replace("\\", "/").split("/"):
        return None
    return text


def server_to_public(
    config: McpServerConfig,
    *,
    status: ServerStatus | None = None,
    tool_count: int | None = None,
    updated_at: str | None = None,
    latency_ms: float | None = None,
    error: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """把一个 MCP Server 的配置投影成对外 dict。

    参数
    ----
    config      已校验的连接配置（来自 mcp_config.validate_mcp_server）
    status      连接状态。**当前没有来源**（无 MCP Client），调用方不传 -> None
    tool_count  工具数量。同上，不传 -> None（不是 0）
    updated_at  最近状态更新时间；不传 -> None
    latency_ms  最近一次连接耗时；不传 -> None
    error       最近一次错误摘要；不传 -> None
    source      配置来源（env / file）；不传 -> None（"未知"）

    🔴 `None` 的含义是"尚未探测 / 未知"，不是"未连接"、也不是"0 个工具"。
       前端拿到的 `null` 会显示为"—"，而不是伪造的 0。
    """
    return {
        # id 复用 name：当前没有独立主键；将来接数据库时可换成 uuid
        "id": config.name,
        "name": config.name,
        "description": config.description,
        "transport": config.transport.value,
        "enabled": config.enabled,
        # STDIO 启动命令：只读展示。🔴 不要把凭据写进 command，凭据走 env（env 不对外）
        "command": config.command,
        "url": config.url,
        "source": source,
        # 🔴 只暴露类型，不暴露 token_env（变量名同样属于部署细节）
        "auth_type": config.auth.type.value if config.auth is not None else "none",
        # ---- 运行期字段（无来源即 None）----
        "status": status.value if status is not None else None,
        "tool_count": tool_count,
        "updated_at": updated_at,
        "latency_ms": latency_ms,
        "error": error,
    }


def tool_to_public(
    descriptor: McpToolDescriptor,
    *,
    decision: ToolPolicyDecision | None = None,
) -> dict[str, Any]:
    """把一个 MCP Tool 描述投影成对外 dict。

    参数
    ----
    descriptor  已校验的工具描述
    decision    安全策略决策。不传 -> permission 为 `unknown`，
                `requires_confirmation` 为 `None`（"还没判断过"，而不是"不用确认"）

    🔴 annotations 不对外：它是外部 Server 的自我声明，不可信。
       权限结论只由 `permission` 表达，避免前端拿 annotations 自行推断。
    """
    if decision is None:
        permission = ToolPermission.UNKNOWN.value
        requires_confirmation: bool | None = None
    else:
        permission = decision.permission.value
        requires_confirmation = decision.requires_confirmation

    return {
        # id 用 qualified_name：同名工具在不同 Server 下必须能区分
        "id": descriptor.qualified_name,
        "name": descriptor.tool_name,
        "qualified_name": descriptor.qualified_name,
        "description": descriptor.description,
        "server_id": descriptor.server_name,
        "server_name": descriptor.server_name,
        # 浅拷贝：避免调用方拿到同一个 dict 后原地改到内部对象。
        # 🔴 嵌套结构仍是共享的（只读约定），需要彻底隔离请自行 deepcopy。
        "input_schema": dict(descriptor.input_schema) if descriptor.input_schema else None,
        "permission": permission,
        "requires_confirmation": requires_confirmation,
    }


def skill_to_public(meta: SkillMetadata) -> dict[str, Any]:
    """把一个 Skill 元数据投影成对外 dict。

    🔴 `status` 原样输出：UNKNOWN 不会被转成 available，也不会被转成 unavailable。
       "状态未知"和"不可用"是两件事，前端要能分开提示。
    🔴 `source` 走 `_safe_source`：绝对路径不对外暴露。
    """
    return {
        "name": meta.name,
        "description": meta.description,
        "status": meta.status.value,
        # tuple -> list 只为 JSON 友好；元素与顺序不变
        "scenarios": list(meta.scenarios),
        "source": _safe_source(meta.source),
        "updated_at": meta.updated_at,
        "reason": meta.reason,
    }
