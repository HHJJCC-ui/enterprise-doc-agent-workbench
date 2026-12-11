"""MCP / Skill 扩展能力的内部数据契约（共享纯逻辑 02）。

职责边界
--------
只描述"数据长什么样"，**不写校验规则**：
    MCP Server 配置校验 -> mcp_config.py
    Tool 描述校验与安全策略 -> mcp_tools.py
    Skill 名称/元数据校验与选择 -> skills.py
    对外投影与脱敏 -> serializers.py

依赖方向（单向，不可反向）
--------------------------
    enums.py ← models.py ← mcp_config.py / mcp_tools.py / skills.py / serializers.py

本文件只依赖标准库与 app.extensions.enums。禁止 import：
    fastapi / pydantic / langgraph / langchain / sqlalchemy /
    app.agent / app.rag / app.services / app.api

两条错误线（不可混用）
----------------------
1. 用户配置有问题 -> 返回 ValidationResult.failure(issues)，一次报全部问题；
2. 代码不变量被破坏 -> 抛 ExtensionConfigError。

🔴 为什么必须分开：app/api/error_handlers.py 只注册了 openai.APIError 的处理器，
   其余异常走 FastAPI 默认处理 -> HTTP 500。
   让用户输入走到 ExtensionConfigError，用户填错一个字段就会收到 500 而不是 422。

不可变性说明（重要）
--------------------
frozen=True 只禁止**重新绑定字段**，不冻结字段内部的可变容器：

    config.env["API_KEY"] = "x"      # frozen 拦不住
    descriptor.annotations.clear()   # 同样拦不住

所以 env / input_schema / annotations 都是"只读约定"，不是硬不可变。
安全边界靠 serializers.py 的白名单投影，不靠类型魔法。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from app.extensions.enums import McpAuthType, McpTransportType, SkillStatus, ToolPermission

T = TypeVar("T")

# qualified_name 的分隔符。名称里出现它会导致 "a::b::c" 无法解析归属。
QUALIFIED_NAME_SEPARATOR = "::"


@dataclass(frozen=True)
class ValidationIssue:
    """一条校验问题。

    field   出问题的字段路径，如 "transport" / "args[2]"
    code    稳定枚举字面量（供日志聚合与测试断言）。
            🔴 不得拼接用户数据，否则会污染日志与前端文案。
    message 可直接展示给用户的中文说明
    """

    field: str
    code: str
    message: str


@dataclass(frozen=True)
class ValidationResult(Generic[T]):
    """一次校验的完整结果。

    不变量（由 __post_init__ 强制，构造即自洽）：
        valid=True  -> value 非空 且 issues 为空
        valid=False -> value 为 None 且 issues 非空

    为什么不抛异常：配置可能同时有 5 个问题，要一次全告诉用户。
    为什么不暴露裸构造：只给 success() / failure() 两个入口，
        避免出现 valid=True 但 value=None 这种"成功了但没结果"的含糊状态。
    """

    valid: bool
    value: T | None = None
    issues: tuple[ValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        # 这是"调用方用错了 API"的编码错误，不是用户输入错误。
        # 因此抛普通 ValueError，而不是 ExtensionConfigError。
        if self.valid:
            if self.value is None:
                raise ValueError("ValidationResult 不合法：valid=True 时必须提供 value")
            if self.issues:
                raise ValueError("ValidationResult 不合法：valid=True 时不应携带 issues")
        else:
            if self.value is not None:
                raise ValueError("ValidationResult 不合法：valid=False 时 value 必须为 None")
            if not self.issues:
                raise ValueError("ValidationResult 不合法：valid=False 时至少需要一条 issue")

    @classmethod
    def success(cls, value: T) -> "ValidationResult[T]":
        """校验通过：必须产出一个可用对象。"""
        return cls(valid=True, value=value, issues=())

    @classmethod
    def failure(cls, issues: Sequence[ValidationIssue]) -> "ValidationResult[T]":
        """校验失败：必须至少给出一条原因。"""
        return cls(valid=False, value=None, issues=tuple(issues))


class ExtensionConfigError(ValueError):
    """扩展模块内部不变量被破坏（**编码错误**，不是用户输入错误）。

    🔴 使用边界（三条，缺一不可）：
        1. 只用于"代码自身写错了"：空名称、名称含保留分隔符、
           构造了非法的数据对象等；
        2. 用户提交的配置/名称错误，一律返回 ValidationResult，
           **不得**用本异常；
        3. 本异常一旦出现在 HTTP 响应里，说明代码有 bug ——
           因为 app/api/error_handlers.py 不处理 ValueError，它会变成 500。

    继承 ValueError：与 app/utils/idempotency.py 的 IdempotencyKeyError 保持一致。
    """

    def __init__(self, issues: Sequence[ValidationIssue]) -> None:
        self.issues = tuple(issues)
        detail = "；".join(
            f"{issue.field}: {issue.message}" for issue in self.issues
        ) or "扩展配置不变量被破坏"
        super().__init__(detail)


@dataclass(frozen=True)
class McpHttpAuth:
    """HTTP MCP 的认证配置。

    🔴 只存"从哪个环境变量取令牌"，**绝不存令牌本身**：
       配置会落盘成 JSON、也会出现在日志/响应附近，任何明文值都是泄露面。
       `token_env` 只是变量名，不是秘密；令牌值在连接时由进程环境注入。

    🔴 变量名限定 `MCP_` 前缀（由 mcp_config 校验）：
       否则用户可把 `OPENAI_API_KEY` 之类任意变量透给外部 URL，等于凭据外泄。
    """

    type: McpAuthType = McpAuthType.NONE
    # 仅 type=bearer 时有值
    token_env: str | None = None


@dataclass(frozen=True)
class McpServerConfig:
    """一个 MCP Server 的**连接参数**（已校验）。

    🔴 这里只放"连上去需要什么"，不放"信不信它"。
       信任策略是本地管理员的决定，见 McpTrustPolicy。

    🔴 env 是本对象里**唯一装密钥**的字段，绝不进对外投影。
    """

    # 稳定标识，也是 qualified_name 的命名空间前缀。例："filesystem"
    name: str
    # 传输方式：stdio 用 command/args/env；http 用 url
    transport: McpTransportType
    # STDIO：启动命令。只做字符串校验，**绝不执行**
    command: str | None = None
    # STDIO：参数列表。tuple 让默认值天然不可变，下游也不该改
    args: tuple[str, ...] = ()
    # HTTP：服务地址
    url: str | None = None
    # STDIO：环境变量（API Key 等）。只读约定，绝不进对外投影
    env: Mapping[str, str] = field(default_factory=dict)
    # 连接/调用超时（秒）。给上限是为了防止一个卡死的 Server 拖垮整轮对话
    timeout_seconds: float = 30.0
    # 运维开关。注意与 McpTrustPolicy.trusted 不是一回事
    enabled: bool = True
    # 展示用说明
    description: str | None = None
    # HTTP：认证方式（只存环境变量名，不存令牌）
    auth: McpHttpAuth | None = None
    # HTTP：自定义请求头 -> 环境变量名。🔴 同样是"引用"，不是值
    headers_env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class McpTrustPolicy:
    """本地管理员对某个 MCP Server 的信任策略。

    🔴 默认全拒绝：trusted=False + 三张名单为空 =>
       该 Server 的任何工具都不可能进入 ALLOWED。
    """

    # 是否信任该 Server。默认 False，只有本地管理员能置 True
    trusted: bool = False
    # 允许"考虑执行"的工具名单。空 = 全部需要用户确认
    allowed_tools: tuple[str, ...] = ()
    # 本地**人工确认**过是只读的工具名单。ALLOWED 的必要条件之一
    locally_verified_readonly_tools: tuple[str, ...] = ()
    # 本地**明令禁止**的工具名单。优先级高于 allowed_tools
    blocked_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class McpToolDescriptor:
    """一个 MCP Tool 的描述与身份。

    🔴 身份 = server_name + tool_name。不能只用 tool_name：
       两个 Server 都可能提供 search，只按名字调用会串台。

    🔴 构造契约：外部 Server 返回的原始数据**必须先经 mcp_tools 校验**，
       通过后才构造本对象。直接拿原始数据构造 = 违反契约。
       这里抛异常是刻意的：身份错了会导致"调 A 实际调到 B"，属安全事件。

    🔴 annotations 是 Server 的**自我声明**，不可信：
       只能用来降权（destructiveHint=True -> 更保守），
       绝不能用来提权（readOnlyHint=True 不能证明它真的只读）。
    """

    # 命名空间，来自**本地**配置（可信）
    server_name: str
    # 工具名，来自**外部** Server（不可信）
    tool_name: str
    description: str | None = None
    # JSON Schema。只做结构校验，不解析语义；嵌套结构可变，下游不得修改
    input_schema: Mapping[str, Any] | None = None
    # MCP annotations（readOnlyHint / destructiveHint 等）。不可信，只读约定
    annotations: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        for field_name, value in (
            ("server_name", self.server_name),
            ("tool_name", self.tool_name),
        ):
            if not value:
                raise ExtensionConfigError([
                    ValidationIssue(
                        field=field_name,
                        code="empty_name",
                        message=f"{field_name} 不能为空",
                    )
                ])
            if QUALIFIED_NAME_SEPARATOR in value:
                raise ExtensionConfigError([
                    ValidationIssue(
                        field=field_name,
                        code="reserved_separator",
                        message=f"{field_name} 不能包含保留分隔符 {QUALIFIED_NAME_SEPARATOR}",
                    )
                ])

    @property
    def qualified_name(self) -> str:
        """全局唯一标识：`server::tool`。唯一实现在这里，别处不得重复拼接。"""
        return f"{self.server_name}{QUALIFIED_NAME_SEPARATOR}{self.tool_name}"


@dataclass(frozen=True)
class ToolPolicyDecision:
    """一次工具权限决策的**唯一出口**。

    🔴 只存 permission，requires_confirmation 由它派生 ——
       避免出现 permission=CONFIRM 但 requires_confirmation=False 的矛盾状态。

    🔴 permission 故意不给默认值：漏传时立刻 TypeError，
       而不是静默得到一个"看起来合理"的默认决策。
       （决策算法本身的默认结果是 CONFIRM，那是 mcp_tools.py 的职责。）
    """

    permission: ToolPermission
    # 给人看的一句话：为什么是这个结论
    reason: str = ""
    # 给日志/测试看的稳定规则 id，如 ("server_not_trusted", "tool_not_allowlisted")
    matched_rules: tuple[str, ...] = ()

    @property
    def requires_confirmation(self) -> bool:
        """是否需要用户确认。BLOCKED 不能执行，谈不上确认，故为 False。"""
        return self.permission in (ToolPermission.CONFIRM, ToolPermission.UNKNOWN)

    @property
    def is_allowed(self) -> bool:
        """是否可**无需确认**直接执行。"""
        return self.permission is ToolPermission.ALLOWED

    @property
    def is_blocked(self) -> bool:
        """是否被本地明令禁止。"""
        return self.permission is ToolPermission.BLOCKED


# --------------------------------------------------------------------------
# 以下两个对象服务于 skills.py 阶段。
# 本阶段可以暂不实现；但建议一并定稿，否则写 skills.py 时要回头改 models.py。
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SkillMetadata:
    """一个 Skill 的元数据（来自 SKILL.md 的解析结果）。

    🔴 status 默认 UNKNOWN 而不是 AVAILABLE：没检查过就不能当可用。
    🔴 加载后要补状态时，用 dataclasses.replace(meta, status=...)，
       不要试图给 frozen 对象赋值。
    """

    name: str
    description: str | None = None
    status: SkillStatus = SkillStatus.UNKNOWN
    # 适用场景（展示用）
    scenarios: tuple[str, ...] = ()
    # 目录或文件路径（展示用，不含绝对路径更安全，由上层决定）
    source: str | None = None
    updated_at: str | None = None
    # 不可用/异常的原因，可直接展示
    reason: str | None = None


@dataclass(frozen=True)
class SkillSelection:
    """一次 Skill 选择的结果。

    为什么不用 `str | None`：调用方要区分三件事 ——
        没选 / 选了可用 / 选了但被拒。
    只返回 None 的话，"选了不存在的 Skill"会被静默降级成默认 Agent，
    用户以为生效了，实际没有。
    """

    # 请求里的原始值（已 strip）。None 与 "" 都表示未选择
    requested: str | None = None
    # 最终选中的 Skill 名；None 表示走默认 Agent
    selected: str | None = None
    # 选中项的状态；未选择时保持 UNKNOWN
    status: SkillStatus = SkillStatus.UNKNOWN
    # 未选择或被拒的原因
    reason: str = ""

    @property
    def is_selected(self) -> bool:
        return self.selected is not None

    @property
    def is_default_agent(self) -> bool:
        """True 表示不附加 Skill，走原有 Agent 行为。"""
        return self.selected is None
