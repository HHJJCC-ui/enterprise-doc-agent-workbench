"""每轮问答开始前的上下文装配：Skill 上下文 + MCP 工具。

为什么抽出来
------------
    SSE 路由（`/chat/stream`）和非流式路由（`/chat/agent`）都要这两样东西。
    写在两处必然漂移（一边加了超时、另一边忘了），所以收敛到这里。

🔴 降级原则：任何一步失败都不抛异常
    - Skill 加载失败 → 注入一句"该 Skill 不可用"的提示，继续回答；
    - MCP 连接失败 → 本轮没有 MCP 工具，继续用内置工具回答。
    MCP / Skill 是**增强**，不是主链路；它们挂了不该让问答 500。
"""

from __future__ import annotations

import logging

from langchain_core.tools import BaseTool

from app.agent.mcp_tools import build_mcp_tools_from_registry
from app.agent.messages import build_skill_block, build_skill_notice
from app.mcp import registry as registry_module
# 🔴 Skill provider 属于 Skill 域，不再从 app.mcp.bootstrap 取
from app.skill_loader import get_skill_loader

logger = logging.getLogger(__name__)


def _build_skill_context(skill_name: str | None) -> str:
    """把选中的 Skill 变成一段受控上下文；未选择返回空串。"""
    name = (skill_name or "").strip()
    if not name:
        return ""

    loader = get_skill_loader()
    # 🔴 loader 永远存在（默认指向 backend/data/skills），
    #    所以"没配置"要看目录在不在，而不是判 None。
    if not loader.root.is_dir():
        return build_skill_notice(name, "服务端未配置技能目录")

    result = loader.load_one(name)
    if result.valid:
        assert result.value is not None
        return build_skill_block(result.value.metadata.name, result.value.content)

    # 不存在 / 名称非法 / 格式异常：都走提示，不注入任何正文
    reason = result.issues[0].message if result.issues else "未知原因"
    logger.info("Skill 加载失败，按默认 Agent 回答 | name=%s reason=%s", name, reason)
    return build_skill_notice(name, reason)


async def prepare_turn(
    skill_name: str | None = None,
    request_id: str | None = None,
    *,
    user_id: int | None = None,
) -> tuple[str, list[BaseTool]]:
    """返回 (skill_block, mcp_tools)。

    skill_block 为空串表示本轮没有 Skill 上下文；
    mcp_tools 为空列表表示本轮没有可用的 MCP 工具。

    request_id 传了就表示"允许暂停等确认"（工具层会调用 interrupt）；
    不传则退化成"只提示需要确认、不暂停"——非流式降级路径就是这种情况。

    🔴 AGT-04：user_id 传给每个 MCP 工具的执行边界，
    工具执行前会重新确认该用户仍然有效（停用 / 永久删除中一律拒绝）。
    """
    skill_block = _build_skill_context(skill_name)

    try:
        # 🔴 延迟取单例：模块级 `from ... import registry` 会把对象绑死在导入时刻，
        #    测试与将来的依赖注入都无法替换它。
        mcp_tools = await build_mcp_tools_from_registry(
            registry_module.registry,
            confirm_request_id=request_id,
            user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001 - 工具装配失败不能拖垮问答
        logger.warning("MCP 工具装配失败，本轮降级 | type=%s", type(exc).__name__)
        mcp_tools = []

    return skill_block, mcp_tools
