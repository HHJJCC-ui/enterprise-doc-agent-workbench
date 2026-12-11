"""MCP / Skill 的启动期装配（配置来源）。

为什么需要它
------------
    `McpRegistry` 本身只是容器，不负责"配置从哪来"。
    本阶段没有管理接口、也不改数据库，所以配置只能来自环境变量。

    🔴 与项目既有惯例一致：`app/rag/evidence_snapshot.py` 也是用
       `os.getenv(SNAPSHOT_DIR_ENV)` 读路径，没有进 `core/config.py`。
       等阶段六做管理接口时，这两个环境变量会被数据库配置取代。

两个环境变量 + 一个可选配置文件
--------------------------------
    MCP_SERVERS_JSON   一个 JSON 数组，每项是一个 Server 的连接配置
                       （可额外带 trusted / allowed_tools /
                         locally_verified_readonly_tools / blocked_tools）
    SKILL_ROOT         Skill 根目录；不设则 Skill 功能关闭
    MCP_SERVERS_FILE   动态配置 JSON（管理接口写入）；默认 backend/data/mcp_servers.json

    🔴 环境变量是"运维配置"，权限更高（可授予信任策略）；
       文件是"管理页写入"，一律默认不信任、工具全部需要用户确认。

🔴 启动期绝不因为配置错误而崩
    JSON 写错、字段非法、目录不存在 —— 一律只记日志、跳过该项。
    一个写错的 MCP 配置不该让整个后端起不来。
"""

from __future__ import annotations

import json
import logging
import os

from app.extensions.enums import McpTransportType
from app.extensions.mcp_config import validate_mcp_server
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.config_store import ConfigStoreError, get_store
from app.mcp.stdio_policy import check_stdio_allowed
# 🔴 Skill 的 provider 属于 Skill 域（app/skill_loader.py），这里只是**再导出**，
#    让旧调用点（测试、脚本）继续可用。新代码请直接 import app.skill_loader。
from app.skill_loader import (  # noqa: F401 - 兼容再导出
    SKILL_ROOT_ENV,
    SkillLoader,
    get_skill_loader,
    resolve_skill_root,
)

logger = logging.getLogger(__name__)

MCP_SERVERS_ENV = "MCP_SERVERS_JSON"

# 默认技能根目录：backend/data/skills
# 为什么给默认值：SKILL_ROOT 是环境变量，而 pydantic-settings 只把 .env 读进 Settings，
# 不会写进 os.environ —— 用户把 SKILL_ROOT 写进 .env 反而读不到，很容易踩坑。
# 给一个约定位置，开箱即用；需要换位置时再设环境变量覆盖。
DEFAULT_SKILL_ROOT = resolve_skill_root()

# 只属于"本地信任策略"的键。它们**不是**连接配置，
# 必须先摘掉再交给 validate_mcp_server（后者会拒绝未知字段）。
_TRUST_KEYS = ("trusted", "allowed_tools", "locally_verified_readonly_tools", "blocked_tools")


def _split_trust(raw: dict) -> tuple[dict, McpTrustPolicy]:
    """把一份原始配置拆成（连接配置, 信任策略）。

    🔴 这一步体现的正是 extensions 的设计：连接参数与本地信任策略是**两回事**。
       配置校验器不认识 trusted / allowed_tools，它们属于策略。
    """
    config_part = {key: value for key, value in raw.items() if key not in _TRUST_KEYS}

    def _as_tuple(value: object) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(str(item) for item in value)

    policy = McpTrustPolicy(
        trusted=raw.get("trusted") is True,
        allowed_tools=_as_tuple(raw.get("allowed_tools")),
        locally_verified_readonly_tools=_as_tuple(raw.get("locally_verified_readonly_tools")),
        blocked_tools=_as_tuple(raw.get("blocked_tools")),
    )
    return config_part, policy


def load_mcp_servers_from_env() -> tuple[list[tuple[McpServerConfig, McpTrustPolicy]], list[str]]:
    """解析环境变量，返回 (合法配置, 错误说明)。

    不抛异常：任何一项出错都只记录到第二个返回值里。
    """
    raw_text = (os.getenv(MCP_SERVERS_ENV) or "").strip()
    if not raw_text:
        return [], []

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        return [], [f"{MCP_SERVERS_ENV} 不是合法 JSON：{exc}"]

    if not isinstance(data, list):
        return [], [f"{MCP_SERVERS_ENV} 必须是 JSON 数组"]

    accepted: list[tuple[McpServerConfig, McpTrustPolicy]] = []
    errors: list[str] = []

    for index, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"[{index}] 不是对象")
            continue
        config_part, policy = _split_trust(item)
        result = validate_mcp_server(config_part)
        if not result.valid:
            first = result.issues[0]
            errors.append(f"[{index}] {first.field}: {first.message}")
            continue
        assert result.value is not None
        config = result.value
        if config.transport is McpTransportType.STDIO:
            reason = check_stdio_allowed(config.command or "", config.args)
            if reason is not None:
                errors.append(f"[{index}] command: {reason}")
                continue
        accepted.append((config, policy))

    return accepted, errors


def register_mcp_servers_from_env(registry) -> int:
    """把环境变量里的 Server 注册进注册表（只登记，不连接）。返回登记数量。"""
    servers, errors = load_mcp_servers_from_env()
    for message in errors:
        logger.warning("MCP 配置被跳过 | %s", message)
    for config, policy in servers:
        registry.register(config, policy, source="env")
    if servers:
        logger.info("已登记 %d 个 MCP Server（懒连接，首次使用时才连）", len(servers))
    return len(servers)


def register_mcp_servers(registry) -> int:
    """登记全部 Server：环境变量（运维配置）优先，文件里的动态配置其次。

    🔴 同名冲突时保留 env 版本并跳过文件版本：
       运维在 MCP_SERVERS_JSON 里显式配置的凭据/信任策略不能被
       管理页写入的同名配置覆盖。
    🔴 文件配置一律使用**默认信任策略**（全拒绝 -> 需用户确认）：
       通过前端创建的 Server 不允许自带 `trusted=true`。
    """
    count = register_mcp_servers_from_env(registry)

    try:
        configs, errors = get_store().load_configs()
    except ConfigStoreError as exc:  # 防御性：load 本身不抛，保留分支
        logger.warning("MCP 动态配置读取失败 | %s", exc)
        return count

    for message in errors:
        logger.warning("MCP 动态配置被跳过 | %s", message)

    added = 0
    for config in configs:
        if config.name in registry.names():
            logger.warning(
                "MCP 动态配置与已有 Server 同名，已忽略 | name=%s", config.name)
            continue
        if config.transport is McpTransportType.STDIO:
            reason = check_stdio_allowed(config.command or "", config.args)
            if reason is not None:
                logger.warning("MCP 动态配置 STDIO 命令未通过白名单 | name=%s", config.name)
                continue
        registry.register(config, McpTrustPolicy(), source="file")
        added += 1

    if added:
        logger.info("已登记 %d 个动态 MCP Server（来自配置文件）", added)
    return count + added
