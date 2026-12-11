"""MCP Tool 调用参数的本地 JSON Schema 校验（MCP-02）。

为什么必须在后端本地校验
------------------------
    1. **LLM 生成的参数不可信** —— 可能幻觉、可能被提示注入影响；
    2. **前端校验不可信** —— 可以被绕过；
    3. **远程 MCP Server 声明的 Schema 本身也不可信** —— 可能畸形、过大、
       或者用 `$ref` 指向外部文档。

    所以：Schema 无法安全解释时**拒绝执行**，而不是"尽力校验后放行"。
    校验失败**绝不静默删除非法参数后继续执行**，而是直接返回错误。

支持的子集
----------
    type / properties / required / additionalProperties / enum / const
    items / minItems / maxItems / uniqueItems
    minLength / maxLength
    minimum / maximum / exclusiveMinimum / exclusiveMaximum / multipleOf
    anyOf / allOf / oneOf / not
    nullable（OpenAPI 扩展）

🔴 明确不支持、**遇到即拒绝执行**的关键字
----------------------------------------
    $ref / $dynamicRef / $defs / definitions / $schema / $id / $anchor
    （外部引用会带来 SSRF / 无限递归 / 不可判定问题）
    pattern（不可信正则 + 不可信输入 = ReDoS 风险，Python `re` 没有超时）

只做**注解**、不做约束的关键字（忽略，不影响安全）
------------------------------------------------
    title / description / default / examples / $comment / deprecated
    readOnly / writeOnly / format

硬限制（防止资源耗尽）
--------------------
    MAX_DEPTH / MAX_TOTAL_NODES / MAX_SERIALIZED_BYTES
    MAX_STRING_LENGTH / MAX_ARRAY_ITEMS / MAX_OBJECT_KEYS / MAX_SCHEMA_BYTES
    MAX_SCHEMA_NODES

为什么不引入 `jsonschema` 依赖
------------------------------
    本项目没有该依赖，且它对 `$ref` / 远程引用 / 复杂 `pattern` 的处理
    在"Schema 不可信"的前提下并不安全。这里用一份可审计的最小实现，
    遇到任何无法安全解释的东西就拒绝执行。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from app.extensions.models import ValidationIssue

# ---------------------------------------------------------------------------
# 硬限制
# ---------------------------------------------------------------------------

MAX_DEPTH = 16                 # 参数 / Schema 的最大嵌套深度
MAX_TOTAL_NODES = 5000         # 一次校验最多访问的节点数
MAX_SERIALIZED_BYTES = 256 * 1024   # 参数 JSON 序列化后的最大字节数
MAX_STRING_LENGTH = 65536      # 单个字符串最大长度
MAX_ARRAY_ITEMS = 1024         # 单个数组最大元素数
MAX_OBJECT_KEYS = 256          # 单个对象最大键数
MAX_SCHEMA_BYTES = 256 * 1024  # Schema JSON 序列化后的最大字节数
MAX_SCHEMA_NODES = 2000        # Schema 最多节点数

# ---------------------------------------------------------------------------
# 关键字分类
# ---------------------------------------------------------------------------

# 会带来 SSRF / 无限递归 / ReDoS 的关键字：出现即拒绝执行
_UNSUPPORTED_KEYWORDS = frozenset({
    "$ref", "$dynamicRef", "$dynamicAnchor", "$anchor",
    "$defs", "definitions", "$schema", "$id", "$vocabulary",
    "pattern", "patternProperties", "propertyNames", "dependentSchemas",
    "unevaluatedProperties", "unevaluatedItems", "if", "then", "else",
})

# 只做注解、不构成约束的关键字：忽略
_ANNOTATION_KEYWORDS = frozenset({
    "title", "description", "default", "examples", "$comment",
    "deprecated", "readOnly", "writeOnly", "format",
})

# 会被实际求值的关键字
_CONSTRAINT_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties",
    "enum", "const", "nullable",
    "items", "minItems", "maxItems", "uniqueItems",
    "minLength", "maxLength",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "anyOf", "allOf", "oneOf", "not",
})

_KNOWN_KEYWORDS = _CONSTRAINT_KEYWORDS | _ANNOTATION_KEYWORDS

_TYPE_NAMES = frozenset({
    "object", "array", "string", "number", "integer", "boolean", "null",
})


class _Ctx:
    """一次校验的共享计数器（防止资源耗尽）。

    🔴 必须是可变对象：校验过程会递增计数，不能用 frozen dataclass。
    """

    __slots__ = ("nodes", "schema_nodes")

    def __init__(self) -> None:
        self.nodes = 0
        self.schema_nodes = 0

    def bump(self) -> str | None:
        self.nodes += 1
        if self.nodes > MAX_TOTAL_NODES:
            return "arguments_too_large"
        return None


def _issue(path: str, code: str, message: str) -> ValidationIssue:
    return ValidationIssue(field=path, code=code, message=message)


def _serialized_size(value: Any) -> int | None:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return None


def _type_matches(value: Any, name: str) -> bool:
    """JSON Schema 的类型判断。

    🔴 Python 里 `bool` 是 `int` 的子类，必须先判 bool，
       否则 `True` 会被当成合法的 integer / number。
    """
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and not math.isnan(value)
            and not math.isinf(value)
        )
    if name == "string":
        return isinstance(value, str)
    if name == "array":
        return isinstance(value, (list, tuple))
    if name == "object":
        return isinstance(value, Mapping)
    return False


def _check_schema_shape(schema: Any, path: str, ctx: _Ctx, depth: int) -> list[ValidationIssue]:
    """Schema 本身是否可安全解释；不可解释时返回问题（调用方据此拒绝执行）。"""
    issues: list[ValidationIssue] = []
    if depth > MAX_DEPTH:
        return [_issue(path, "schema_too_deep", "Input Schema 嵌套过深，无法安全校验")]
    ctx.schema_nodes += 1
    if ctx.schema_nodes > MAX_SCHEMA_NODES:
        return [_issue(path, "schema_too_large", "Input Schema 过大，无法安全校验")]

    if isinstance(schema, bool):
        # JSON Schema 允许布尔 schema（true = 任意值，false = 不允许任何值）。
        # true 等于"不做任何约束"，在"Schema 不可信"的前提下无法保证安全 → 拒绝。
        return [_issue(path, "schema_boolean_unsupported",
                       "Input Schema 使用布尔 schema，无法安全校验参数")]

    if not isinstance(schema, Mapping):
        return [_issue(path, "schema_not_object", "Input Schema 必须是 JSON 对象")]

    for key in schema:
        if key in _UNSUPPORTED_KEYWORDS:
            issues.append(_issue(
                path, "schema_unsupported_keyword",
                f"Input Schema 使用了不受支持的关键字（{key}），无法安全校验参数"))
        elif key not in _KNOWN_KEYWORDS:
            issues.append(_issue(
                path, "schema_unknown_keyword",
                f"Input Schema 含无法识别的关键字（{key}），无法安全校验参数"))

    declared = schema.get("type")
    if declared is not None:
        names = [declared] if isinstance(declared, str) else declared
        if not isinstance(names, (list, tuple)) or not names:
            issues.append(_issue(path, "schema_type_invalid", "Input Schema 的 type 非法"))
        else:
            for name in names:
                if not isinstance(name, str) or name not in _TYPE_NAMES:
                    issues.append(_issue(
                        path, "schema_type_invalid", "Input Schema 的 type 含无法识别的取值"))

    for key in ("properties",):
        sub = schema.get(key)
        if sub is not None:
            if not isinstance(sub, Mapping):
                issues.append(_issue(path, "schema_properties_invalid",
                                     "Input Schema 的 properties 必须是对象"))
            else:
                for name, sub_schema in sub.items():
                    issues.extend(_check_schema_shape(
                        sub_schema, f"{path}.properties.{name}", ctx, depth + 1))

    required = schema.get("required")
    if required is not None:
        if not isinstance(required, (list, tuple)) or any(
                not isinstance(item, str) for item in required):
            issues.append(_issue(path, "schema_required_invalid",
                                 "Input Schema 的 required 必须是字符串数组"))

    additional = schema.get("additionalProperties")
    if additional is not None and not isinstance(additional, bool):
        issues.extend(_check_schema_shape(
            additional, f"{path}.additionalProperties", ctx, depth + 1))

    items = schema.get("items")
    if items is not None:
        issues.extend(_check_schema_shape(items, f"{path}.items", ctx, depth + 1))

    for key in ("anyOf", "allOf", "oneOf"):
        sub = schema.get(key)
        if sub is not None:
            if not isinstance(sub, (list, tuple)) or not sub:
                issues.append(_issue(path, f"schema_{key}_invalid",
                                     f"Input Schema 的 {key} 必须是非空数组"))
            else:
                for index, sub_schema in enumerate(sub):
                    issues.extend(_check_schema_shape(
                        sub_schema, f"{path}.{key}[{index}]", ctx, depth + 1))

    negated = schema.get("not")
    if negated is not None:
        issues.extend(_check_schema_shape(negated, f"{path}.not", ctx, depth + 1))

    enum = schema.get("enum")
    if enum is not None and not isinstance(enum, (list, tuple)):
        issues.append(_issue(path, "schema_enum_invalid", "Input Schema 的 enum 必须是数组"))

    return issues


def _validate_node(
    schema: Mapping[str, Any], value: Any, path: str, ctx: _Ctx, depth: int,
) -> list[ValidationIssue]:
    if depth > MAX_DEPTH:
        return [_issue(path, "arguments_too_deep", "参数嵌套过深，已拒绝")]
    over = ctx.bump()
    if over:
        return [_issue(path, over, "参数体积超过上限，已拒绝")]

    issues: list[ValidationIssue] = []

    # ---- nullable（OpenAPI 扩展）----
    if value is None and schema.get("nullable") is True:
        return issues

    # ---- type ----
    declared = schema.get("type")
    if declared is not None:
        names = [declared] if isinstance(declared, str) else list(declared)
        if not any(_type_matches(value, name) for name in names):
            issues.append(_issue(path, "type_mismatch", "参数类型与 Input Schema 不符"))
            return issues  # 类型都不对，后面的约束没有意义

    # ---- const / enum ----
    if "const" in schema and value != schema["const"]:
        issues.append(_issue(path, "const_mismatch", "参数值与 Input Schema 的 const 不符"))
    enum = schema.get("enum")
    if enum is not None and not any(value == item for item in enum):
        issues.append(_issue(path, "enum_mismatch", "参数值不在 Input Schema 允许的枚举范围内"))

    # ---- 字符串 ----
    if isinstance(value, str):
        if len(value) > MAX_STRING_LENGTH:
            issues.append(_issue(path, "string_too_long", "字符串参数超过长度上限，已拒绝"))
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and not isinstance(max_length, bool) \
                and len(value) > max_length:
            issues.append(_issue(path, "max_length_exceeded", "字符串长度超过 maxLength"))
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and not isinstance(min_length, bool) \
                and len(value) < min_length:
            issues.append(_issue(path, "min_length_violated", "字符串长度小于 minLength"))

    # ---- 数值 ----
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) \
                and value > maximum:
            issues.append(_issue(path, "maximum_exceeded", "数值超过 maximum"))
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) \
                and value < minimum:
            issues.append(_issue(path, "minimum_violated", "数值小于 minimum"))
        exclusive_max = schema.get("exclusiveMaximum")
        if isinstance(exclusive_max, (int, float)) and not isinstance(exclusive_max, bool) \
                and value >= exclusive_max:
            issues.append(_issue(path, "exclusive_maximum_exceeded",
                                 "数值不满足 exclusiveMaximum"))
        exclusive_min = schema.get("exclusiveMinimum")
        if isinstance(exclusive_min, (int, float)) and not isinstance(exclusive_min, bool) \
                and value <= exclusive_min:
            issues.append(_issue(path, "exclusive_minimum_violated",
                                 "数值不满足 exclusiveMinimum"))
        multiple_of = schema.get("multipleOf")
        if isinstance(multiple_of, (int, float)) and not isinstance(multiple_of, bool) \
                and multiple_of > 0:
            quotient = value / multiple_of
            if not math.isclose(quotient, round(quotient), rel_tol=0.0, abs_tol=1e-9):
                issues.append(_issue(path, "multiple_of_violated",
                                     "数值不是 multipleOf 的整数倍"))

    # ---- 数组 ----
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_ARRAY_ITEMS:
            issues.append(_issue(path, "array_too_long", "数组参数超过元素数上限，已拒绝"))
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and not isinstance(max_items, bool) \
                and len(value) > max_items:
            issues.append(_issue(path, "max_items_exceeded", "数组元素数超过 maxItems"))
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and not isinstance(min_items, bool) \
                and len(value) < min_items:
            issues.append(_issue(path, "min_items_violated", "数组元素数小于 minItems"))
        if schema.get("uniqueItems") is True:
            seen: list[Any] = []
            for item in value:
                if any(item == other for other in seen):
                    issues.append(_issue(path, "unique_items_violated",
                                         "数组元素不满足 uniqueItems"))
                    break
                seen.append(item)
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            for index, item in enumerate(value):
                issues.extend(_validate_node(
                    items_schema, item, f"{path}[{index}]", ctx, depth + 1))

    # ---- 对象 ----
    if isinstance(value, Mapping):
        if len(value) > MAX_OBJECT_KEYS:
            issues.append(_issue(path, "object_too_many_keys", "对象参数键数超过上限，已拒绝"))
        properties = schema.get("properties")
        properties = properties if isinstance(properties, Mapping) else {}
        for name in schema.get("required") or ():
            if name not in value:
                issues.append(_issue(
                    f"{path}.{name}" if path else str(name),
                    "required_missing", "缺少 Input Schema 声明的必填参数"))
        additional = schema.get("additionalProperties")
        for name, item in value.items():
            child_path = f"{path}.{name}" if path else str(name)
            if name in properties:
                issues.extend(_validate_node(
                    properties[name], item, child_path, ctx, depth + 1))
            elif additional is False:
                issues.append(_issue(
                    child_path, "additional_property_not_allowed",
                    "参数含 Input Schema 未定义的字段（additionalProperties=false）"))
            elif isinstance(additional, Mapping):
                issues.extend(_validate_node(
                    additional, item, child_path, ctx, depth + 1))
            # additional 缺省 / True：按 JSON Schema 语义放行（Schema 规则如此）

    # ---- 组合 ----
    for key in ("allOf", "anyOf", "oneOf"):
        sub = schema.get(key)
        if not isinstance(sub, (list, tuple)) or not sub:
            continue
        results = [
            _validate_node(item, value, path, ctx, depth + 1) for item in sub
            if isinstance(item, Mapping)
        ]
        if key == "allOf":
            for result in results:
                issues.extend(result)
        elif key == "anyOf":
            if not any(not result for result in results):
                issues.append(_issue(path, "any_of_not_matched",
                                     "参数不满足 anyOf 中的任何一个分支"))
        else:  # oneOf
            matched = sum(1 for result in results if not result)
            if matched != 1:
                issues.append(_issue(path, "one_of_not_matched",
                                     "参数必须恰好满足 oneOf 中的一个分支"))

    negated = schema.get("not")
    if isinstance(negated, Mapping):
        if not _validate_node(negated, value, path, ctx, depth + 1):
            issues.append(_issue(path, "not_matched", "参数命中了 Input Schema 的 not 分支"))

    return issues


def validate_tool_arguments(
    schema: Mapping[str, Any] | None, arguments: Any,
) -> tuple[ValidationIssue, ...]:
    """按工具声明的 Input Schema 校验参数。

    返回问题元组；**空元组表示通过**。

    🔴 安全策略（全部 fail closed）：
      * Schema 缺失 / 不是对象 / 含不受支持或无法识别的关键字 → 拒绝执行；
      * Schema 过大 / 过深 → 拒绝执行；
      * 参数不是对象 / 体积或嵌套超限 → 拒绝执行；
      * 任何约束不满足 → 拒绝执行，**绝不静默删除非法参数后继续**。
    """
    if schema is None:
        return (_issue(
            "<root>", "schema_missing",
            "该工具没有声明 Input Schema，无法校验参数，已拒绝执行"),)

    if isinstance(schema, bool):
        return (_issue(
            "<root>", "schema_boolean_unsupported",
            "该工具的 Input Schema 使用布尔 schema，无法安全校验参数，已拒绝执行"),)

    if not isinstance(schema, Mapping):
        return (_issue("<root>", "schema_not_object",
                       "该工具的 Input Schema 不是 JSON 对象，已拒绝执行"),)

    schema_size = _serialized_size(schema)
    if schema_size is None or schema_size > MAX_SCHEMA_BYTES:
        return (_issue("<root>", "schema_too_large",
                       "该工具的 Input Schema 过大，无法安全校验，已拒绝执行"),)

    ctx = _Ctx()
    shape_issues = _check_schema_shape(schema, "<root>", ctx, 0)
    if shape_issues:
        return tuple(shape_issues)

    # MCP 工具参数必须是对象
    root_type = schema.get("type")
    if root_type is not None:
        names = [root_type] if isinstance(root_type, str) else list(root_type)
        if "object" not in names:
            return (_issue("<root>", "schema_root_not_object",
                           "该工具的 Input Schema 根类型不是 object，已拒绝执行"),)

    if not isinstance(arguments, Mapping):
        return (_issue("<root>", "arguments_not_object",
                       "工具参数必须是 JSON 对象，已拒绝执行"),)

    size = _serialized_size(arguments)
    if size is None or size > MAX_SERIALIZED_BYTES:
        return (_issue("<root>", "arguments_too_large",
                       "工具参数体积超过上限，已拒绝执行"),)

    return tuple(_validate_node(schema, arguments, "", ctx, 0))


def describe_issues(issues: Sequence[ValidationIssue], *, limit: int = 5) -> str:
    """把问题列表拼成给用户/模型看的一句话（不含参数原文）。"""
    if not issues:
        return ""
    head = "；".join(f"{item.field or '<root>'}: {item.message}" for item in issues[:limit])
    if len(issues) > limit:
        head += f"（另有 {len(issues) - limit} 处问题未列出）"
    return head
