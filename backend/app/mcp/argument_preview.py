"""工具参数的审批展示投影（MCP-02）。

为什么需要它
------------
    旧实现里 `pending_public_payload` 明确**不下发参数原文**，只给
    `arguments_hash`。这样确实不会泄露密钥，但用户是在**完全看不到参数**
    的情况下批准一次可能写文件、删数据、发请求的工具调用 —— 批准不构成
    知情同意。

    本模块把参数投影成"可以安全展示给用户"的形式：
      * 非敏感值**原样保留**（用户看到的就是将要执行的）；
      * 敏感值（password / token / secret / api_key / authorization /
        credential 等）替换成脱敏占位，只保留长度；
      * 值本身长得像密钥（JWT / Bearer / sk- / ghp_ / 带密码的 URL）也脱敏。

🔴 安全边界
-----------
    * 展示用的预览与实际执行的参数**不是同一份数据**：预览是脱敏投影。
    * 一致性由 `hash_tool_arguments()` 保证 —— 摘要永远对**原始参数**计算，
      确认接口校验的也是原始参数的摘要；恢复执行时用的是同一个闭包里的
      原始参数，前端无法偷换。
    * 本模块**不修改**原始参数，只产出展示副本。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# 键名里出现这些词（按非字母数字切词后）即视为敏感
_SENSITIVE_TOKENS = frozenset({
    "password", "passwd", "pwd", "secret", "token", "authorization",
    "credential", "credentials", "cookie", "session", "bearer", "auth",
    "apikey", "privatekey", "accesskey", "clientsecret", "secretkey",
})

# 键名去掉分隔符后包含这些子串即视为敏感（覆盖 api_key / access_token 等复合词）
_SENSITIVE_SUBSTRINGS = (
    "password", "passwd", "secret", "token", "apikey", "privatekey",
    "accesskey", "authorization", "credential",
)

# 值本身长得像密钥
_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}$"),  # JWT
    re.compile(r"^\s*Bearer\s+\S{8,}$", re.IGNORECASE),
    re.compile(r"^(sk|pk|rk)-[A-Za-z0-9_-]{16,}$"),
    re.compile(r"^(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}$"),
    re.compile(r"^github_pat_[A-Za-z0-9_]{20,}$"),
    re.compile(r"^xox[abprs]-[A-Za-z0-9-]{10,}$"),
    re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"),           # 带密码的 URL
)

_MASK_TEMPLATE = "***（已脱敏，长度 {length}）"

# 展示副本的最大嵌套深度与节点数（防止把超大结构塞进 SSE 帧）
_MAX_PREVIEW_DEPTH = 16
_MAX_PREVIEW_NODES = 5000


def is_sensitive_key(key: Any) -> bool:
    """键名是否敏感。

    判定规则（两条，任一命中即敏感）：
      1. 按非字母数字切词后，**某个完整 token** 命中 `_SENSITIVE_TOKENS`
         （`password` / `token` / `secret` / `apikey` / `privatekey` …）；
      2. **连续若干个 token 拼接后**命中 `_SENSITIVE_SUBSTRINGS`
         （`api_key` → `api`+`key` = `apikey`；`private_key` → `privatekey`）。

    🔴 两条都必须**保序**且**按 token 边界**：
       * 不能用 `"".join(set)` —— set 迭代顺序不保证，`{'api','key'}` 可能拼成
         `keyapi`，导致 `api_key` 随机地不被脱敏；
       * 不能做裸子串匹配 —— `tokenizer` 会被 `token` 误伤，
         `author` 会被 `auth` 误伤。宁可漏判一个生僻字段，也不误判常见字段。
    """
    text = str(key or "").lower()
    if not text:
        return False
    tokens = [item for item in re.split(r"[^a-z0-9]+", text) if item]
    if not tokens:
        return False
    if any(token in _SENSITIVE_TOKENS for token in tokens):
        return True
    for start in range(len(tokens)):
        joined = ""
        for end in range(start, len(tokens)):
            joined += tokens[end]
            if joined in _SENSITIVE_SUBSTRINGS:
                return True
    return False


def is_sensitive_value(value: Any) -> bool:
    """值本身是否长得像密钥。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or len(text) > 4096:
        return False
    return any(pattern.search(text) for pattern in _SENSITIVE_VALUE_PATTERNS)


def _mask(value: Any) -> str:
    try:
        length = len(value) if isinstance(value, (str, list, tuple, Mapping)) else len(str(value))
    except TypeError:
        length = 0
    return _MASK_TEMPLATE.format(length=length)


def redact_tool_arguments(arguments: Any) -> dict[str, Any]:
    """把工具参数投影成可安全展示的副本。

    🔴 只读：不修改入参；非敏感值原样保留，敏感值替换成脱敏占位。
    结构不是对象时返回 `{"<root>": <脱敏后的值>}`，由调用方决定是否展示。
    """
    if not isinstance(arguments, Mapping):
        return {"<root>": _mask(arguments) if arguments is not None else None}

    counter = {"nodes": 0}

    def _walk(value: Any, depth: int) -> Any:
        counter["nodes"] += 1
        if counter["nodes"] > _MAX_PREVIEW_NODES or depth > _MAX_PREVIEW_DEPTH:
            return "（结构过大，已省略）"
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for key, item in value.items():
                name = str(key)
                if is_sensitive_key(name):
                    out[name] = _mask(item)
                else:
                    out[name] = _walk(item, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            return [_walk(item, depth + 1) for item in value]
        if is_sensitive_value(value):
            return _mask(value)
        return value

    return _walk(dict(arguments), 0)
