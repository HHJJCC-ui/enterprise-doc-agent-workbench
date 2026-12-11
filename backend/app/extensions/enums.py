"""MCP / Skill 扩展能力的受控词表（共享纯逻辑 01）。

职责边界：
    只定义枚举，不含任何校验、IO、状态机逻辑。
    本文件只 import 标准库 enum，**不 import** FastAPI / LangGraph / pydantic /
    langchain / 项目内任何模块 —— 它是整个 extensions 包依赖树的最底层。

为什么单独成文件：
    枚举值就是**前后端契约**（见《前端API接口约定.md》§1）。
    散落在各处的字符串字面量（"connected" / "CONNECTED" / "ok"）一旦漂移，
    前端就会把"状态未知"渲染成"已连接"。收敛到一处，改契约时只改这里。

为什么用 StrEnum 而不是 (str, Enum)：
    项目里的旧枚举写的是 class X(str, Enum)。在 Python 3.12 下实测：
        str(X.A)      -> "X.A"      （不是值！）
        f"{X.A}"      -> "X.A"
        json.dumps(X.A) -> '"a"'    （只有 JSON 对）
    而 StrEnum：
        str(X.A)      -> "a"
    两者都是 str 子类，JSON / 相等比较行为一致，但 StrEnum 少一类
    "忘了写 .value"的 bug。Python 3.11+ 可用，本项目为 3.12.10。

与前端契约的对应：
    McpTransport        -> TransportType
    McpConnectionStatus -> ServerStatus
    SkillAvailability   -> SkillStatus
    ToolPermission      -> ToolPermission
    值必须**逐字符一致**，包括大小写。
"""
from enum import StrEnum

# 定义 MCP 服务的传输方式
class McpTransportType(StrEnum):
    """MCP 服务的传输方式。"""
    # 本地传输
    STDIO = "stdio"
    # 网络传输
    HTTP = "http"
    # 后端拿到无法识别的传输方式时用它。
    # 不要猜成 stdio 或 http —— 猜错会导致用错误的连接方式去连。
    UNKNOWN = "unknown"

# 定义 HTTP MCP 的认证方式。
# 🔴 只列"当前架构能安全支持"的两种：
#    none   无认证；
#    bearer Bearer Token，令牌值**只从环境变量读取**，配置里只存变量名。
#    自定义 Headers 由 McpServerConfig.headers_env 表达（同样只存变量名）；
#    OAuth 需要完整授权流程与令牌存储，当前架构不具备，明确不支持。
class McpAuthType(StrEnum):
    """HTTP MCP 认证方式。"""
    NONE = "none"
    BEARER = "bearer"

# 定义 MCP 服务的连接状态
class ServerStatus(StrEnum):
    """MCP 服务的连接状态。"""
    # 已连接
    CONNECTED = "connected"
    # 未连接（已配置，但还没连；不是"连不上"）
    DISCONNECTED = "disconnected"
    # 正在建立连接（握手进行中）
    CONNECTING = "connecting"
    # 连接失败
    ERROR = "error"
    # 配置无效：配置存在但校验不通过，无法连接（需要修改或删除）
    INVALID = "invalid"
    # 从未探测过，或探测结果无法识别。
    # 与 DISCONNECTED 是两回事：DISCONNECTED 是"探测过，确实没连上"，
    #UNKNOWN 是"不知道"。前端对二者的展示与排查方向完全不同。
    UNKNOWN = "unknown"

# 定义 Skill 的状态
class SkillStatus(StrEnum):
    """Skill 的状态。"""
    # 可用
    AVAILABLE = "available"
    # 文件存在但被禁用，或缺依赖，暂不可用
    UNAVAILABLE = "unavailable"
    # SKILL.md 解析失败（缺必填字段、格式损坏）
    INVALID = "invalid"
    # 没有加载过，或状态字段缺失。🔴 不等于 AVAILABLE
    UNKNOWN = "unknown"

# 定义 MCP Tool 的调用权限
class ToolPermission(StrEnum):
    """MCP Tool 的权限标签（对外展示用）。"""
    # 可自动调用。只有"本地可信配置 + 管理员白名单 + 只读 + 非破坏"同时成立才允许
    ALLOWED = "allowed"
    # 可以调用，但**必须**用户确认。这是默认值
    CONFIRM = "confirm"
    # 明确禁止调用
    BLOCKED = "blocked"
    # 权限字段缺失或无法识别。
    # 只用于"输入缺失"；安全策略函数永远给明确结论（默认 CONFIRM），
    # 不允许用 UNKNOWN 逃避判断。
    UNKNOWN = "unknown"
