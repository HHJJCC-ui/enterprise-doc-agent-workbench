"""Skill 名称校验、元数据校验与选择策略（共享纯逻辑 06）。

职责边界
--------
只做三件事：
    1. 校验 Skill 名称（来自外部输入）；
    2. 校验 Skill 元数据（来自未来的 Skill Loader 解析结果）；
    3. 根据请求名 + 可用列表，决定本轮到底用哪个 Skill。

不负责（都属于后续阶段）：
    读磁盘 / 解析 SKILL.md / 加载 Skill / 执行 Skill / 调 Agent / 联网。

🔴 名称校验不能代替 Loader 的路径检查
   本模块只保证"这个名字**看起来**是安全的合法标识"。
   将来真正去读文件时，Loader 还必须做一次：
       realpath(技能根目录 / name) 必须仍在技能根目录之内
   因为符号链接、大小写不敏感文件系统等问题，光看名字防不住。

🔴 三种"不能用"必须分开
    unavailable（存在但被禁用/缺依赖）、invalid（SKILL.md 解析失败）、
   unknown（没加载过 / 状态字段缺失）——三者的处理与提示都不同。
   尤其 unknown **绝不能**被当成 available。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.extensions.enums import SkillStatus
from app.extensions.models import (
    ExtensionConfigError,
    SkillMetadata,
    SkillSelection,
    ValidationIssue,
    ValidationResult,
)

# 合法 Skill 名：小写字母或数字开头，允许小写字母 / 数字 / 下划线 / 连字符，最长 64。
# 与前端契约里出现的示例（rag-evaluation / document-ingest / legacy-report）一致。
SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1000
MAX_SCENARIO_LENGTH = 200
MAX_SCENARIOS = 20

# 路径分隔符：名称里出现任何一个都说明调用方想把它当路径用
_PATH_SEPARATORS = ("/", "\\", ":")

# Windows 设备名：即使通过了正则，用作目录名也会出问题（如 mkdir con 会失败）
_RESERVED_SKILL_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def validate_skill_name(name: Any) -> ValidationResult[str]:
    """校验一个 Skill 名称。

    返回 `ValidationResult[str]`：成功时 value 就是原名（不做任何改写）。

    检查顺序是有讲究的 —— 越具体的错误越先判，用户才知道到底哪里不对：

        1. 不是字符串 / 为空            -> skill_name_missing
        2. 首尾有空白                  -> skill_name_whitespace
        3. 含 / \\ :                    -> skill_name_path_separator
        4. 含 ..                       -> skill_name_traversal
        5. 是 Windows 设备名           -> skill_name_reserved
        6. 不匹配小写短横线命名        -> skill_name_invalid

    🔴 为什么"首尾空白"直接拒绝而不是自动 strip：
       静默改写会让 `rag-eval ` 和 `rag-eval` 变成同一个名字，
       掩盖调用方的 bug；而且未来如果拿它当目录名，改写过一次就再也对不上。
    """
    if not isinstance(name, str) or not name:
        return ValidationResult.failure([
            ValidationIssue("name", "skill_name_missing", "Skill 名称不能为空")
        ])

    if name != name.strip():
        return ValidationResult.failure([
            ValidationIssue("name", "skill_name_whitespace", "Skill 名称不能包含首尾空白")
        ])

    if any(sep in name for sep in _PATH_SEPARATORS):
        return ValidationResult.failure([
            ValidationIssue(
                "name", "skill_name_path_separator",
                "Skill 名称不能包含路径分隔符（/ \\ :）")
        ])

    if ".." in name:
        return ValidationResult.failure([
            ValidationIssue(
                "name", "skill_name_traversal",
                "Skill 名称不能包含 ..（防止路径穿越）")
        ])

    if name in _RESERVED_SKILL_NAMES:
        return ValidationResult.failure([
            ValidationIssue(
                "name", "skill_name_reserved",
                f"{name} 是系统保留名，不能作为 Skill 名称")
        ])

    if not SKILL_NAME_PATTERN.match(name):
        return ValidationResult.failure([
            ValidationIssue(
                "name", "skill_name_invalid",
                "Skill 名称只能包含小写字母、数字、下划线和连字符，"
                f"以字母或数字开头，最长 {MAX_SKILL_NAME_LENGTH} 个字符")
        ])

    return ValidationResult.success(name)


def _validate_status(raw: Any) -> tuple[SkillStatus, ValidationIssue | None]:
    """校验 status 字段。

    缺失 -> UNKNOWN（"没标状态"就是未知，不是错误）；
    给了但无法识别 -> 记一条 issue，仍按 UNKNOWN 处理。
    """
    if raw is None:
        return SkillStatus.UNKNOWN, None

    if not isinstance(raw, str):
        return SkillStatus.UNKNOWN, ValidationIssue(
            "status", "skill_status_invalid", "status 必须是字符串")

    try:
        # StrEnum 的成员本身也是 str，这里能直接透传
        return SkillStatus(raw.strip().lower()), None
    except ValueError:
        return SkillStatus.UNKNOWN, ValidationIssue(
            "status", "skill_status_invalid",
            f"无法识别的 Skill 状态：{raw!r}（可选 "
            f"{' / '.join(s.value for s in SkillStatus)}）")


def validate_skill_metadata(raw: Mapping[str, Any]) -> ValidationResult[SkillMetadata]:
    """校验一份 Skill 元数据（未来由 Skill Loader 解析 SKILL.md 得到）。

    返回 `ValidationResult[SkillMetadata]`；不合法时一次返回全部问题。

    🔴 非 Mapping 输入返回 failure（不抛异常）：raw 可能来自外部文件解析结果，
       属于数据问题，不该变成 HTTP 500。
    """
    issues: list[ValidationIssue] = []

    if not isinstance(raw, Mapping):
        return ValidationResult.failure([
            ValidationIssue(
                "<root>", "not_a_mapping",
                "Skill 元数据必须是一个对象（dict / JSON object）")
        ])

    # ---- 1. name（必填，复用名称校验）----
    name_result = validate_skill_name(raw.get("name"))
    name: str | None = None
    if name_result.valid:
        name = name_result.value
    else:
        issues.extend(name_result.issues)

    # ---- 2. description ----
    description: str | None = None
    description_raw = raw.get("description")
    if description_raw is not None:
        if not isinstance(description_raw, str):
            issues.append(ValidationIssue(
                "description", "skill_description_invalid", "description 必须是字符串或留空"))
        elif len(description_raw) > MAX_DESCRIPTION_LENGTH:
            issues.append(ValidationIssue(
                "description", "skill_description_too_long",
                f"description 不能超过 {MAX_DESCRIPTION_LENGTH} 个字符"))
        else:
            description = description_raw

    # ---- 3. status ----
    status, status_issue = _validate_status(raw.get("status"))
    if status_issue is not None:
        issues.append(status_issue)

    # ---- 4. scenarios ----
    scenarios: tuple[str, ...] = ()
    scenarios_raw = raw.get("scenarios")
    if scenarios_raw is not None:
        if not isinstance(scenarios_raw, (list, tuple)):
            issues.append(ValidationIssue(
                "scenarios", "skill_scenarios_invalid", "scenarios 必须是字符串列表"))
        elif len(scenarios_raw) > MAX_SCENARIOS:
            issues.append(ValidationIssue(
                "scenarios", "skill_scenarios_too_many",
                f"scenarios 最多 {MAX_SCENARIOS} 项"))
        elif not all(isinstance(item, str) for item in scenarios_raw):
            issues.append(ValidationIssue(
                "scenarios", "skill_scenarios_invalid", "scenarios 的每一项都必须是字符串"))
        elif any(len(item) > MAX_SCENARIO_LENGTH for item in scenarios_raw):
            issues.append(ValidationIssue(
                "scenarios", "skill_scenario_too_long",
                f"scenarios 的每一项不能超过 {MAX_SCENARIO_LENGTH} 个字符"))
        else:
            scenarios = tuple(scenarios_raw)

    # ---- 5. source / updated_at / reason（都可为空）----
    source: str | None = None
    source_raw = raw.get("source")
    if source_raw is not None:
        if not isinstance(source_raw, str):
            issues.append(ValidationIssue(
                "source", "skill_source_invalid", "source 必须是字符串或留空"))
        else:
            source = source_raw

    updated_at: str | None = None
    updated_at_raw = raw.get("updated_at")
    if updated_at_raw is not None:
        if not isinstance(updated_at_raw, str):
            issues.append(ValidationIssue(
                "updated_at", "skill_updated_at_invalid", "updated_at 必须是字符串或留空"))
        else:
            updated_at = updated_at_raw

    reason: str | None = None
    reason_raw = raw.get("reason")
    if reason_raw is not None:
        if not isinstance(reason_raw, str):
            issues.append(ValidationIssue(
                "reason", "skill_reason_invalid", "reason 必须是字符串或留空"))
        else:
            reason = reason_raw

    # ---- 6. 收尾 ----
    if issues:
        return ValidationResult.failure(issues)

    if name is None:
        # 走到这里说明上面漏了分支 —— 编码错误，必须炸
        raise ExtensionConfigError([
            ValidationIssue("<internal>", "validator_incomplete",
                            "校验通过但 name 为空，说明校验逻辑存在遗漏")
        ])

    return ValidationResult.success(SkillMetadata(
        name=name,
        description=description,
        status=status,
        scenarios=scenarios,
        source=source,
        updated_at=updated_at,
        reason=reason,
    ))


def resolve_skill_selection(
    requested: Any,
    available: Mapping[str, SkillMetadata],
) -> SkillSelection:
    """决定本轮到底用哪个 Skill。

    参数
    ----
    requested  请求里带来的 Skill 名（`None` / `""` 都表示未选择）
    available  当前可用的 Skill 元数据表：name -> SkillMetadata

    返回
    ----
    SkillSelection：
        requested  规范化后的请求名（None 表示未选择）
        selected   真正选中的名字；None 表示走默认 Agent
        status     选中项的状态
        reason     为什么是这个结果（可直接展示）

    规则
    ----
    1. 未选择（None / 空串 / 纯空白）-> selected=None，status=UNKNOWN，走默认 Agent；
    2. 名称不合法（含路径分隔符等）  -> selected=None，status=UNAVAILABLE；
    3. 名称合法但不存在              -> selected=None，status=UNAVAILABLE；
    4. 存在且 available              -> 选中；
    5. 存在但 unavailable / invalid / unknown -> 一律不选中。

    🔴 第 5 条是安全底线：**只有 available 才能被选中**。
       不存在的 Skill 也不能"自动替换成默认 Agent 且假装成功"——
       必须返回明确原因，让调用方决定是报错还是降级。
    """
    if not isinstance(available, Mapping):
        raise ExtensionConfigError([
            ValidationIssue("<internal>", "available_not_mapping",
                            "available 必须是 name -> SkillMetadata 的映射")
        ])

    # ---- 1. 未选择 ----
    raw_name = requested.strip() if isinstance(requested, str) else None
    if not raw_name:
        return SkillSelection(
            requested=None,
            selected=None,
            status=SkillStatus.UNKNOWN,
            reason="未选择 Skill，使用默认 Agent",
        )

    # ---- 2. 名称合法性 ----
    name_result = validate_skill_name(raw_name)
    if not name_result.valid:
        return SkillSelection(
            requested=raw_name,
            selected=None,
            status=SkillStatus.UNAVAILABLE,
            reason=f"Skill 名称不合法：{name_result.issues[0].message}",
        )

    # ---- 3. 是否存在 ----
    meta = available.get(raw_name)
    if meta is None:
        return SkillSelection(
            requested=raw_name,
            selected=None,
            status=SkillStatus.UNAVAILABLE,
            reason=f"Skill 不存在：{raw_name}",
        )

    # ---- 4. 只有 available 才能选中 ----
    if meta.status is SkillStatus.AVAILABLE:
        return SkillSelection(
            requested=raw_name,
            selected=raw_name,
            status=SkillStatus.AVAILABLE,
            reason="已选择可用 Skill",
        )

    if meta.status is SkillStatus.INVALID:
        return SkillSelection(
            requested=raw_name,
            selected=None,
            status=SkillStatus.INVALID,
            reason=meta.reason or "Skill 格式异常，不能选择",
        )

    if meta.status is SkillStatus.UNAVAILABLE:
        return SkillSelection(
            requested=raw_name,
            selected=None,
            status=SkillStatus.UNAVAILABLE,
            reason=meta.reason or "Skill 当前不可用",
        )

    # ---- 5. 其余（UNKNOWN）：状态未知，不能选 ----
    return SkillSelection(
        requested=raw_name,
        selected=None,
        status=SkillStatus.UNKNOWN,
        reason=meta.reason or "Skill 状态未知，不能选择",
    )
