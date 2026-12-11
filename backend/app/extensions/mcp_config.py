"""MCP Server 配置校验（共享纯逻辑 03）。

职责边界
--------
把一份**原始配置 dict** 校验成 `McpServerConfig`；不合格时一次性返回全部问题。

本文件只做校验，不做任何 IO：
    - 不执行 command，不创建子进程；
    - 不解析 env 的值（里面是密钥）；
    - 不访问 url，不联网；
    - 不读文件、不写文件、不查数据库。

两段式校验
----------
1. 语法校验：值本身合不合法，与 transport 无关
   （name 格式、timeout 范围、args 元素类型、env key 格式……）；
2. 业务规则：字段之间的约束，依赖 transport
   （stdio 必须有 command 且不能有 url；http 必须有 url 且不能有 command/args）。

为什么要分开：混在一起会变成层层嵌套的 if，改一处就崩；分开后每段都能单独测。

🔴 错误信息的安全边界
    env 的 **key** 可以出现在错误信息里，**value 绝对不可以**。
    值里是 API Key / Token，一旦进 ValidationIssue.message，
    就会跟着日志和前端响应一起泄露。
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from app.extensions.enums import McpAuthType, McpTransportType
from app.extensions.models import (
    ExtensionConfigError,
    McpHttpAuth,
    McpServerConfig,
    ValidationIssue,
    ValidationResult,
)

# Server 名：字母或数字开头，允许下划线与连字符，总长 1~64
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# 环境变量名：POSIX 风格
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 认证/自定义请求头引用的环境变量名。
# 🔴 强制 MCP_ 前缀：禁止把进程里任意密钥（OPENAI_API_KEY / DB_PASSWORD）
#    通过一个 Server 配置透给外部 URL。
AUTH_ENV_PATTERN = re.compile(r"^MCP_[A-Za-z0-9_]{1,64}$")

# HTTP 请求头名（RFC 7230 token 的子集）
HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")

# 不允许用户自定义的请求头：这些由传输层自己管理，
# 允许覆盖会导致会话串台、认证被降级或协议版本错乱。
RESERVED_HEADERS = frozenset({
    "authorization", "content-type", "accept", "host", "content-length",
    "mcp-session-id", "mcp-protocol-version", "connection",
})

MAX_HEADERS_ENV = 16

# 允许出现的字段。不在表里的键一律视为拼写错误。
# 为什么必须报错：把 timeout_seconds 写成 timout_seconds 如果静默忽略，
# 用户会以为配了 60 秒，实际用的是默认 30 秒。
ALLOWED_KEYS = frozenset({
    "name", "transport", "command", "args", "url",
    "env", "timeout_seconds", "enabled", "description",
    "auth", "headers_env",
})

ALLOWED_SCHEMES = frozenset({"http", "https"})

MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 300.0


def _is_number(value: Any) -> bool:
    """是否是"真数字"。

    🔴 bool 是 int 的子类：isinstance(True, int) 为 True。
       如果只写 isinstance(value, (int, float))，
       timeout_seconds=True 会被当成 1 秒静默通过。
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_url(raw_url: str) -> tuple[str | None, ValidationIssue | None]:
    """校验 HTTP 地址；返回 (规范化后的 url, 问题)。"""
    text = raw_url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None, ValidationIssue("url", "url_invalid", "url 无法解析")

    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return None, ValidationIssue(
            "url", "url_invalid", "url 只支持 http / https")

    if not parts.hostname:
        return None, ValidationIssue("url", "url_invalid", "url 缺少主机名")

    # 🔴 userinfo：https://user:pass@host/... 会把凭据带进日志、异常和前端响应
    if parts.username is not None or parts.password is not None:
        return None, ValidationIssue(
            "url", "url_invalid",
            "url 不能包含用户名或密码，凭据请通过 env 传递")

    return text, None


def validate_mcp_server(raw: Mapping[str, Any]) -> ValidationResult[McpServerConfig]:
    """校验一份 MCP Server 原始配置。

    入参契约：Mapping。传入其他类型时返回 failure（而不是抛异常）——
    配置可能来自 JSON/YAML，根类型错误属于用户数据问题，不该变成 HTTP 500。

    🔴 不 fail-fast：所有字段都检查一遍，一次把问题报全。
    """
    issues: list[ValidationIssue] = []

    # ---- 0. 根类型 ----
    if not isinstance(raw, Mapping):
        return ValidationResult.failure([
            ValidationIssue(
                field="<root>",
                code="not_a_mapping",
                message="配置必须是一个对象（JSON object / dict）",
            )
        ])

    # ---- 1. 未知字段 ----
    for key in raw:
        if key not in ALLOWED_KEYS:
            issues.append(ValidationIssue(
                field=str(key),
                code="unknown_field",
                message=f"未知字段 {key!r}，可能是拼写错误",
            ))

    # ---- 2. name ----
    name_value: str | None = None
    name_raw = raw.get("name")
    if not isinstance(name_raw, str) or not name_raw:
        issues.append(ValidationIssue("name", "name_missing", "name 不能为空"))
    elif "::" in name_raw:
        # 单独判一次，是为了给出精确提示（否则会被下面的正则笼统报错）
        issues.append(ValidationIssue(
            "name", "name_reserved_separator",
            "name 不能包含保留分隔符 ::（工具标识用它拼接）"))
    elif not NAME_PATTERN.match(name_raw):
        issues.append(ValidationIssue(
            "name", "name_invalid",
            "name 只能包含字母、数字、下划线、连字符，以字母或数字开头，最长 64 字符"))
    else:
        name_value = name_raw

    # ---- 3. transport ----
    transport_value: McpTransportType | None = None
    transport_raw = raw.get("transport")
    if not isinstance(transport_raw, str) or not transport_raw.strip():
        issues.append(ValidationIssue(
            "transport", "transport_invalid", "transport 不能为空（stdio 或 http）"))
    else:
        try:
            # 只接受配置值 stdio / http。
            # 前端契约里的 "streamable_http" 是展示名，不是配置值，这里不做猜测。
            candidate = McpTransportType(transport_raw.strip().lower())
        except ValueError:
            issues.append(ValidationIssue(
                "transport", "transport_invalid",
                f"不支持的 transport: {transport_raw!r}，只支持 stdio / http"))
        else:
            if candidate is McpTransportType.UNKNOWN:
                # McpTransportType("unknown") 是合法成员，必须显式拒绝
                issues.append(ValidationIssue(
                    "transport", "transport_invalid", "transport 不能是 unknown"))
            else:
                transport_value = candidate

    # ---- 4. 公共字段（与 transport 无关） ----
    timeout_raw = raw.get("timeout_seconds", 30.0)
    timeout_value = 30.0
    if not _is_number(timeout_raw):
        issues.append(ValidationIssue(
            "timeout_seconds", "timeout_invalid",
            "timeout_seconds 必须是数字（不能是布尔值）"))
    elif not (MIN_TIMEOUT <= float(timeout_raw) <= MAX_TIMEOUT):
        issues.append(ValidationIssue(
            "timeout_seconds", "timeout_out_of_range",
            f"timeout_seconds 必须在 {MIN_TIMEOUT}~{MAX_TIMEOUT} 秒之间"))
    else:
        timeout_value = float(timeout_raw)

    enabled_raw = raw.get("enabled", True)
    enabled_value = True
    if not isinstance(enabled_raw, bool):
        issues.append(ValidationIssue(
            "enabled", "enabled_invalid",
            "enabled 必须是 true 或 false（字符串 \"false\" 会被当成真值）"))
    else:
        enabled_value = enabled_raw

    description_raw = raw.get("description")
    description_value: str | None = None
    if description_raw is not None and not isinstance(description_raw, str):
        issues.append(ValidationIssue(
            "description", "description_invalid", "description 必须是字符串或留空"))
    else:
        description_value = description_raw

    args_raw = raw.get("args", ())
    args_value: tuple[str, ...] = ()
    if not isinstance(args_raw, (list, tuple)):
        issues.append(ValidationIssue("args", "args_invalid", "args 必须是字符串列表"))
    elif not all(isinstance(arg, str) for arg in args_raw):
        issues.append(ValidationIssue(
            "args", "args_invalid", "args 的每个元素都必须是字符串"))
    else:
        args_value = tuple(args_raw)

    # ---- 5. env ----
    env_raw = raw.get("env", {})
    env_value: dict[str, str] = {}
    if not isinstance(env_raw, Mapping):
        issues.append(ValidationIssue("env", "env_invalid", "env 必须是键值对象"))
    else:
        for env_key, env_val in env_raw.items():
            if not isinstance(env_key, str) or not ENV_KEY_PATTERN.match(env_key):
                # 🔴 只报 key
                issues.append(ValidationIssue(
                    "env", "env_key_invalid",
                    f"环境变量名 {env_key!r} 不合法（只能字母/数字/下划线，且不以数字开头）"))
                continue
            if not isinstance(env_val, str):
                # 🔴 同样不打印 value
                issues.append(ValidationIssue(
                    "env", "env_invalid", f"环境变量 {env_key!r} 的值必须是字符串"))
                continue
            env_value[env_key] = env_val

    # ---- 6. 业务规则：按 transport 交叉校验 ----
    command_raw = raw.get("command")
    url_raw = raw.get("url")
    command_value: str | None = None
    url_value: str | None = None

    if transport_value is McpTransportType.STDIO:
        if not isinstance(command_raw, str) or not command_raw.strip():
            issues.append(ValidationIssue(
                "command", "command_required", "stdio 传输必须提供非空的 command"))
        else:
            command_value = command_raw
        if url_raw not in (None, ""):
            issues.append(ValidationIssue(
                "url", "transport_conflict", "stdio 传输不能提供 url"))

    elif transport_value is McpTransportType.HTTP:
        if not isinstance(url_raw, str) or not url_raw.strip():
            issues.append(ValidationIssue(
                "url", "url_required", "http 传输必须提供 url"))
        else:
            checked_url, url_issue = _check_url(url_raw)
            if url_issue is not None:
                issues.append(url_issue)
            else:
                url_value = checked_url
        if command_raw not in (None, ""):
            issues.append(ValidationIssue(
                "command", "transport_conflict", "http 传输不能提供 command"))
        if args_value:
            issues.append(ValidationIssue(
                "args", "transport_conflict", "http 传输不能提供 args"))

    # ---- 7. HTTP 认证与自定义请求头（只接受环境变量引用）----
    auth_raw = raw.get("auth")
    auth_value: McpHttpAuth | None = None
    headers_env_raw = raw.get("headers_env", {})
    headers_env_value: dict[str, str] = {}

    if transport_value is not McpTransportType.HTTP:
        if auth_raw not in (None, {}, ""):
            issues.append(ValidationIssue(
                "auth", "transport_conflict", "只有 http 传输支持 auth"))
        if headers_env_raw not in (None, {}):
            issues.append(ValidationIssue(
                "headers_env", "transport_conflict", "只有 http 传输支持 headers_env"))
    else:
        auth_value, auth_issues = _check_auth(auth_raw)
        issues.extend(auth_issues)
        headers_env_value, header_issues = _check_headers_env(headers_env_raw)
        issues.extend(header_issues)

    # ---- 8. 收尾 ----
    if issues:
        return ValidationResult.failure(issues)

    # 走到这里说明每个字段都通过了校验。
    # 如果 name / transport 仍为 None，说明上面的分支漏了 —— 这是编码错误，必须炸。
    if name_value is None or transport_value is None:
        raise ExtensionConfigError([
            ValidationIssue(
                "<internal>", "validator_incomplete",
                "校验通过但关键字段为空，说明校验逻辑存在遗漏")
        ])

    config = McpServerConfig(
        name=name_value,
        transport=transport_value,
        command=command_value,
        args=args_value,
        url=url_value,
        env=env_value,
        timeout_seconds=timeout_value,
        enabled=enabled_value,
        description=description_value,
        auth=auth_value,
        headers_env=headers_env_value,
    )
    return ValidationResult.success(config)


def _check_auth(raw: object) -> tuple[McpHttpAuth | None, list[ValidationIssue]]:
    """校验 `auth` 对象；返回 (配置, 问题)。

    🔴 只接受 `{type, token_env}` 两个键。
    🔴 不允许出现 `token` / `value` / `secret` 这类键：那意味着用户想把
       明文密钥写进配置，必须明确拒绝并告诉他改用环境变量。
    """
    issues: list[ValidationIssue] = []

    if raw in (None, {}, ""):
        return None, issues

    if not isinstance(raw, Mapping):
        issues.append(ValidationIssue("auth", "auth_invalid", "auth 必须是对象"))
        return None, issues

    for key in raw:
        if key not in {"type", "token_env"}:
            issues.append(ValidationIssue(
                "auth", "auth_unknown_field",
                f"auth 不支持字段 {key!r}；密钥请放在环境变量里，配置只写 token_env"))

    raw_type = raw.get("type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        issues.append(ValidationIssue(
            "auth.type", "auth_type_missing", "auth.type 不能为空（none 或 bearer）"))
        return None, issues

    try:
        auth_type = McpAuthType(raw_type.strip().lower())
    except ValueError:
        issues.append(ValidationIssue(
            "auth.type", "auth_type_invalid",
            f"不支持的认证方式：{raw_type!r}（当前只支持 none / bearer）"))
        return None, issues

    token_env = raw.get("token_env")
    if auth_type is McpAuthType.NONE:
        if token_env not in (None, ""):
            issues.append(ValidationIssue(
                "auth.token_env", "auth_conflict", "auth.type=none 时不能提供 token_env"))
        return McpHttpAuth(type=McpAuthType.NONE), issues

    if not isinstance(token_env, str) or not token_env.strip():
        issues.append(ValidationIssue(
            "auth.token_env", "auth_token_env_required",
            "bearer 认证必须提供 token_env（存放令牌的环境变量名）"))
        return None, issues

    name = token_env.strip()
    if not AUTH_ENV_PATTERN.match(name):
        issues.append(ValidationIssue(
            "auth.token_env", "auth_token_env_invalid",
            "token_env 必须以 MCP_ 开头，且只能包含字母、数字、下划线（最长 68 字符）"))
        return None, issues

    return McpHttpAuth(type=McpAuthType.BEARER, token_env=name), issues


def _check_headers_env(raw: object) -> tuple[dict[str, str], list[ValidationIssue]]:
    """校验 `headers_env`：请求头名 -> 环境变量名。"""
    issues: list[ValidationIssue] = []
    result: dict[str, str] = {}

    if raw in (None, {}, ""):
        return result, issues

    if not isinstance(raw, Mapping):
        issues.append(ValidationIssue(
            "headers_env", "headers_env_invalid", "headers_env 必须是键值对象"))
        return result, issues

    if len(raw) > MAX_HEADERS_ENV:
        issues.append(ValidationIssue(
            "headers_env", "headers_env_too_many",
            f"headers_env 最多 {MAX_HEADERS_ENV} 项"))
        return result, issues

    for header_name, env_name in raw.items():
        if not isinstance(header_name, str) or not HEADER_NAME_PATTERN.match(header_name):
            issues.append(ValidationIssue(
                "headers_env", "header_name_invalid",
                f"请求头名 {header_name!r} 不合法"))
            continue
        if header_name.lower() in RESERVED_HEADERS:
            issues.append(ValidationIssue(
                "headers_env", "header_name_reserved",
                f"请求头 {header_name} 由传输层管理，不能自定义"))
            continue
        if not isinstance(env_name, str) or not AUTH_ENV_PATTERN.match(env_name.strip()):
            issues.append(ValidationIssue(
                "headers_env", "header_env_invalid",
                f"请求头 {header_name} 引用的环境变量必须以 MCP_ 开头"))
            continue
        result[header_name] = env_name.strip()

    return result, issues
