"""MCP Tool 描述校验与安全策略决策（共享纯逻辑 04）。

职责边界
--------
只做两件事：
    1. 把外部 Server 返回的**原始 tool 描述**校验成 `McpToolDescriptor`；
    2. 结合**本地信任策略**，给出唯一的权限决策 `ToolPolicyDecision`。

不负责（都属于后续阶段）：
    MCP 连接 / 握手 / 网络请求 / 子进程 / Tool 实际执行 /
    Agent 调度 / 用户确认交互 / Skill 加载。

🔴 qualified_name 只由 `McpToolDescriptor.qualified_name` 构造。
   本文件**不拼接** `server::tool`，否则两处实现迟早漂移。

安全模型（本文件最重要的一段）
------------------------------
权限由**本地可信配置**决定，外部数据只能让结论更保守：

    ALLOWED 的必要条件（全部满足）：
        1. Server 已被本地信任（trusted=True）；
        2. 工具在 allowed_tools 中；
        3. 工具在 locally_verified_readonly_tools 中（本地人工确认只读）；
        4. 没有命中 blocked_tools；
        5. annotations 没有触发降权条件。

    BLOCKED 的唯一来源：命中本地 blocked_tools。

    CONFIRM：其余全部情况（默认状态）。

🔴 为什么 annotations 不能提权：
   annotations 是 MCP Server 自己填的（readOnlyHint / destructiveHint）。
   一个恶意 Server 可以谎报 readOnlyHint=True。
   因此它**只能降权**（destructiveHint=True / readOnlyHint=False -> CONFIRM），
   永远不能作为 ALLOWED 的依据。ALLOWED 只看本地配置。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.extensions.enums import ToolPermission
from app.extensions.models import (
    QUALIFIED_NAME_SEPARATOR,
    McpToolDescriptor,
    McpTrustPolicy,
    ToolPolicyDecision,
    ValidationIssue,
    ValidationResult,
)

# Server 名长度上限。与 mcp_config.NAME_PATTERN 的 64 保持一致；
# 这里只做身份校验（非空 / 无保留分隔符 / 长度），完整格式由 mcp_config 负责。
MAX_SERVER_NAME_LENGTH = 64

# Tool 名长度上限。MCP 规范对工具名没有严格字符集要求，
# 这里只禁止"会破坏身份解析"的字符，避免误伤合法工具。
MAX_TOOL_NAME_LENGTH = 128

# 本模块只读取这几个字段。
# 🔴 不拒绝未知字段：MCP 规范后续版本可能新增字段（title / outputSchema 等），
#    对**外部数据**做白名单拒绝会让升级即失败。
#    注意这与 mcp_config 不同 —— 那里拒绝未知字段，因为它是**本地配置**，
#    拼写错误必须报出来。
TOOL_FIELDS = frozenset({"name", "description", "input_schema", "annotations"})


def _check_name(
    value: Any,
    *,
    field: str,
    max_length: int,
    reject_whitespace: bool,
    code_missing: str,
    code_invalid: str,
    code_separator: str,
    issues: list[ValidationIssue],
) -> str | None:
    """校验一个"名称"字段；返回合法值或 None，并把问题追加进 issues。

    server_name 与 tool_name 的规则略有不同（工具名额外禁止空白字符），
    但骨架一致，所以抽成一个函数，避免两份重复逻辑。
    """
    if not isinstance(value, str) or not value:
        issues.append(ValidationIssue(field, code_missing, f"{field} 不能为空"))
        return None

    # 单独判保留分隔符：否则会被"非法字符"笼统报错，用户不知道具体原因
    if QUALIFIED_NAME_SEPARATOR in value:
        issues.append(ValidationIssue(
            field, code_separator,
            f"{field} 不能包含保留分隔符 {QUALIFIED_NAME_SEPARATOR}（工具标识用它拼接）"))
        return None

    if len(value) > max_length:
        issues.append(ValidationIssue(
            field, code_invalid, f"{field} 长度不能超过 {max_length} 个字符"))
        return None

    if reject_whitespace and any(ch.isspace() for ch in value):
        issues.append(ValidationIssue(field, code_invalid, f"{field} 不能包含空白字符"))
        return None

    return value


def validate_tool_descriptor(
    raw: Mapping[str, Any],
    *,
    server_name: str,
) -> ValidationResult[McpToolDescriptor]:
    """校验一个 MCP Tool 的原始描述。

    参数
    ----
    raw          外部 Server 返回的单个 tool 对象（含 name / description / input_schema / annotations）
    server_name  该 tool 所属的 Server 名，来自**本地配置**（已由 mcp_config 校验过）；
                 这里再查一次是纵深防御，避免有人绕过配置层直接调本函数。

    返回
    ----
    ValidationResult[McpToolDescriptor]：成功时 value 是已校验的描述对象。

    🔴 不 fail-fast：所有字段都检查，一次把问题报全。
    🔴 非 Mapping 输入返回 failure（不抛异常）：raw 来自外部 JSON，属用户数据问题。
    """
    issues: list[ValidationIssue] = []

    # ---- 0. 根类型 ----
    if not isinstance(raw, Mapping):
        return ValidationResult.failure([
            ValidationIssue(
                "<root>", "not_a_mapping",
                "Tool 描述必须是一个对象（JSON object / dict）",
            )
        ])

    # ---- 1. server_name（来自本地配置） ----
    checked_server = _check_name(
        server_name,
        field="server_name",
        max_length=MAX_SERVER_NAME_LENGTH,
        reject_whitespace=False,
        code_missing="server_name_missing",
        code_invalid="server_name_invalid",
        code_separator="server_name_reserved_separator",
        issues=issues,
    )

    # ---- 2. tool_name（来自外部 Server，字段名是 MCP 的 name） ----
    checked_tool = _check_name(
        raw.get("name"),
        field="tool_name",
        max_length=MAX_TOOL_NAME_LENGTH,
        reject_whitespace=True,
        code_missing="tool_name_missing",
        code_invalid="tool_name_invalid",
        code_separator="tool_name_reserved_separator",
        issues=issues,
    )

    # ---- 3. description ----
    description_raw = raw.get("description")
    description: str | None = None
    if description_raw is not None and not isinstance(description_raw, str):
        issues.append(ValidationIssue(
            "description", "description_invalid", "description 必须是字符串或留空"))
    else:
        description = description_raw

    # ---- 4. input_schema ----
    schema_raw = raw.get("input_schema")
    input_schema: Mapping[str, Any] | None = None
    if schema_raw is not None and not isinstance(schema_raw, Mapping):
        issues.append(ValidationIssue(
            "input_schema", "input_schema_invalid",
            "input_schema 必须是 JSON Schema 对象或留空"))
    else:
        input_schema = schema_raw

    # ---- 5. annotations ----
    annotations_raw = raw.get("annotations")
    annotations: Mapping[str, Any] | None = None
    if annotations_raw is not None and not isinstance(annotations_raw, Mapping):
        issues.append(ValidationIssue(
            "annotations", "annotations_invalid",
            "annotations 必须是对象或留空"))
    else:
        annotations = annotations_raw

    # ---- 6. 收尾 ----
    if issues:
        return ValidationResult.failure(issues)

    # 走到这里说明两个名称都已通过校验。
    # McpToolDescriptor.__post_init__ 会再检查一次同样的不变量（空名 / 保留分隔符）：
    # 这里是"给用户看的错误"，那里是"代码不变量"，两层刻意保留。
    descriptor = McpToolDescriptor(
        server_name=checked_server,
        tool_name=checked_tool,
        description=description,
        input_schema=input_schema,
        annotations=annotations,
    )
    return ValidationResult.success(descriptor)


def _annotation_flag(annotations: Mapping[str, Any] | None, key: str) -> bool | None:
    """读取 annotations 里的一个布尔声明。

    返回：
        True  声明为真
        False 声明为假
        None  没声明，或声明不是布尔值

    🔴 只认 `is True` / `is False`：
       字符串 "true"、数字 1 都不算声明 —— 外部数据必须严格匹配，
       否则"格式错误的声明"会被当成有效信号。
    """
    if annotations is None:
        return None
    if key not in annotations:
        return None
    value = annotations.get(key)
    if value is True:
        return True
    if value is False:
        return False
    return None


def _annotations_well_formed(annotations: Mapping[str, Any] | None) -> bool:
    """annotations 里的已知布尔字段是否都是真布尔值。

    格式不对时不能提权（本来也提不了），这里用来**主动降权**到 CONFIRM：
    一个连声明都写不对的 Server，不值得自动执行它的工具。
    """
    if annotations is None:
        return True
    for key in ("readOnlyHint", "destructiveHint"):
        if key in annotations and not isinstance(annotations.get(key), bool):
            return False
    return True


def decide_tool_policy(
    descriptor: McpToolDescriptor,
    policy: McpTrustPolicy,
) -> ToolPolicyDecision:
    """根据本地信任策略，给出该 Tool 的唯一权限决策。

    🔴 唯一出口：调用方只读 `permission`，不要自己拼 `trusted + 名单 + annotations`
       来判断能不能执行 —— 那样迟早漏掉一个条件。

    🔴 默认 CONFIRM：任何一条本地条件不满足，都不会自动执行。
    """
    tool = descriptor.tool_name

    # ---- 1. 本地禁止名单：唯一能产生 BLOCKED 的来源 ----
    # 放在最前面：即使 Server 已信任、工具在允许名单里，也一票否决。
    if tool in policy.blocked_tools:
        return ToolPolicyDecision(
            permission=ToolPermission.BLOCKED,
            reason=f"工具 {tool} 在本地禁止名单中，不允许执行",
            matched_rules=("locally_blocked",),
        )

    # ---- 2. Server 是否被本地信任 ----
    if not policy.trusted:
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason="该 Server 未被本地管理员信任，需要用户确认",
            matched_rules=("server_not_trusted",),
        )

    # ---- 3. 工具是否在允许名单 ----
    if tool not in policy.allowed_tools:
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason=f"工具 {tool} 不在本地允许名单中，需要用户确认",
            matched_rules=("tool_not_allowlisted",),
        )

    # ---- 4. 工具是否被本地人工确认为只读 ----
    # 🔴 这一步是关键：Server 自己说只读（readOnlyHint=True）**不算数**，
    #    必须是本地管理员在 locally_verified_readonly_tools 里确认过。
    if tool not in policy.locally_verified_readonly_tools:
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason=f"工具 {tool} 尚未被本地确认为只读，需要用户确认",
            matched_rules=("readonly_not_locally_verified",),
        )

    # ---- 5. annotations 只能降权，不能提权 ----
    if not _annotations_well_formed(descriptor.annotations):
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason="Tool 的 annotations 格式不合法，无法判断风险，需要用户确认",
            matched_rules=("annotations_malformed",),
        )

    if _annotation_flag(descriptor.annotations, "destructiveHint") is True:
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason="Tool 自行声明为破坏性操作，需要用户确认",
            matched_rules=("destructive_hint",),
        )

    if _annotation_flag(descriptor.annotations, "readOnlyHint") is False:
        return ToolPolicyDecision(
            permission=ToolPermission.CONFIRM,
            reason="Tool 自行声明为非只读，与本地配置不一致，需要用户确认",
            matched_rules=("readonly_hint_false",),
        )

    # ---- 6. 全部本地条件满足 ----
    # 注意：这里没有把 readOnlyHint=True 当作条件 ——
    # 它既不必要也不充分，ALLOWED 完全由本地配置决定。
    return ToolPolicyDecision(
        permission=ToolPermission.ALLOWED,
        reason="Server 已信任、工具在允许名单且已本地确认为只读",
        matched_rules=("server_trusted", "tool_allowlisted", "readonly_verified"),
    )
