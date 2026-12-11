"""MCP 管理接口的出参契约。

字段与前端 `frontend/src/utils/extensions.js` 的
`normalizeMcpServer` / `normalizeMcpTool` 一一对应：
    server: id / name / description / transport / status / tool_count /
            enabled / updated_at / latency_ms / error / command / url
    tool:   id / name / description / server_id / server_name /
            input_schema / permission / requires_confirmation

🔴 刻意**不提供** config_summary：
   它看起来只是"配置摘要"，但很容易顺手把 env 的键名、args 原文塞进去。
   前端拿不到它就只显示 command / url 两行，信息足够且没有泄露面。

🔴 所有字段都由 `extensions/serializers.py` 的白名单投影产生，
   本文件只负责把它们包成响应模型，不再拼装任何新字段。
"""

from pydantic import BaseModel, ConfigDict, Field


class McpServerCreate(BaseModel):
    """新增 MCP Server 的请求体。

    字段与 `extensions.mcp_config.ALLOWED_KEYS` 一致；`transport` 决定哪些字段必填：
        stdio -> command + args
        http  -> url（+ 可选 auth / headers_env）
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="唯一名称；字母/数字开头，允许 _ 和 -")
    transport: str = Field(description="stdio / http")
    description: str | None = None
    enabled: bool = True
    command: str | None = Field(default=None, description="STDIO 启动命令")
    args: list[str] = Field(default_factory=list, description="STDIO 参数")
    url: str | None = Field(default=None, description="HTTP 地址")
    # 🔴 故意用 dict 而不是嵌套模型：
    #    pydantic 的 422 会把非法输入原样回显（detail.input），
    #    如果用户误把令牌写进 auth，回显就等于把密钥又发回前端/日志。
    #    这里交给 extensions.mcp_config 校验，错误信息永不包含字段值。
    auth: dict | None = Field(default=None, description="认证配置（只允许环境变量引用）")
    headers_env: dict[str, str] = Field(
        default_factory=dict, description="请求头 -> 环境变量名"
    )
    timeout_seconds: float = 30.0


class McpServerOut(BaseModel):
    """一个 MCP Server 的对外视图。"""

    id: str = Field(description="稳定标识（当前等于 name）")
    name: str
    description: str | None = None
    transport: str = Field(description="stdio / http / unknown")
    # connected / disconnected / error / unknown —— 与前端枚举逐字一致
    status: str = Field(description="连接状态；configured 不等于 connected")
    tool_count: int | None = Field(default=None, description="已发现工具数；未连接为 null")
    enabled: bool = True
    command: str | None = Field(default=None, description="STDIO 启动命令（只读展示）")
    url: str | None = Field(default=None, description="HTTP 地址")
    source: str | None = Field(default=None, description="配置来源：env / file")
    auth_type: str | None = Field(default=None, description="认证方式：none / bearer")
    updated_at: str | None = Field(default=None, description="最近一次状态变化时间")
    latency_ms: float | None = Field(default=None, description="最近一次连接耗时")
    error: str | None = Field(default=None, description="最近一次连接失败的可展示说明")


class McpServerListOut(BaseModel):
    items: list[McpServerOut] = Field(default_factory=list)
    summary: dict[str, int] = Field(
        default_factory=dict,
        description="total / connected / tool_count，按同一份 items 现场计算",
    )


class McpToolOut(BaseModel):
    """一个 MCP Tool 的对外视图。"""

    id: str = Field(description="全局唯一标识 server::tool")
    name: str
    description: str | None = None
    server_id: str
    server_name: str
    input_schema: dict | None = None
    # allowed / confirm / blocked / unknown
    permission: str = Field(description="安全策略结论；未决策时为 unknown")
    requires_confirmation: bool | None = Field(
        default=None, description="是否需要用户确认；未决策为 null"
    )


class McpToolListOut(BaseModel):
    items: list[McpToolOut] = Field(default_factory=list)


class McpTestOut(BaseModel):
    """一次连接测试的结果。"""

    status: str = Field(description="connected / error / disconnected")
    latency_ms: float | None = None
    message: str = ""
    checked_at: str = ""
