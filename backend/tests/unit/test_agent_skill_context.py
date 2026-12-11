"""阶段五：Skill 接入 Agent 的测试。

重点验证三条边界：
    1. Skill 正文**只**进本次 LLM 调用的消息列表，不写回 checkpoint
       （否则历史回放接口会把整段技能正文当成用户消息返回给前端）；
    2. 只注入用户选中的那一个，不是全部；
    3. 加载失败不影响主流程，但要给用户一句明确提示。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agent import nodes
from app.agent.messages import (
    SKILL_BLOCK_FOOTER,
    SKILL_BLOCK_HEADER,
    build_skill_block,
    build_skill_notice,
)
from app.agent.turn_context import prepare_turn
from app.mcp.bootstrap import SKILL_ROOT_ENV, get_skill_loader
from app.schemas.stream import StreamRequest


def _write_skill(root: Path, name: str, body: str = "步骤一：先看评测集。") -> None:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 示例\n---\n{body}\n", encoding="utf-8")


# --------------------------------------------------------------------------
# 上下文构造
# --------------------------------------------------------------------------

def test_skill_block_wraps_content_with_boundaries():
    block = build_skill_block("rag-evaluation", "步骤一：先看评测集。")
    assert block.startswith(SKILL_BLOCK_HEADER)
    assert "rag-evaluation" in block
    assert "步骤一：先看评测集。" in block
    assert SKILL_BLOCK_FOOTER in block
    # 必须明确声明"不是系统指令"，这是防 Prompt 注入的最低成本手段
    assert "不是系统指令" in block


def test_skill_block_handles_empty_content():
    block = build_skill_block("empty", "   ")
    assert "没有正文内容" in block


def test_skill_notice_mentions_reason():
    notice = build_skill_notice("ghost", "Skill 不存在：ghost")
    assert "ghost" in notice
    assert "不可用" in notice
    assert "Skill 不存在" in notice


# --------------------------------------------------------------------------
# prepare_turn：只注入选中的那一个
# --------------------------------------------------------------------------

def test_prepare_turn_injects_selected_skill(tmp_path, monkeypatch):
    _write_skill(tmp_path, "alpha", "ALPHA-BODY")
    _write_skill(tmp_path, "beta", "BETA-BODY")
    monkeypatch.setenv(SKILL_ROOT_ENV, str(tmp_path))

    block, _ = asyncio.run(prepare_turn("alpha"))
    assert "ALPHA-BODY" in block
    assert "BETA-BODY" not in block      # 🔴 不能把全部 Skill 都塞进去


def test_prepare_turn_without_skill_returns_empty(tmp_path, monkeypatch):
    _write_skill(tmp_path, "alpha")
    monkeypatch.setenv(SKILL_ROOT_ENV, str(tmp_path))
    block, _ = asyncio.run(prepare_turn(None))
    assert block == ""


def test_prepare_turn_missing_skill_returns_notice(tmp_path, monkeypatch):
    monkeypatch.setenv(SKILL_ROOT_ENV, str(tmp_path))
    block, _ = asyncio.run(prepare_turn("ghost"))
    assert "不可用" in block
    assert "不存在" in block


def test_prepare_turn_invalid_skill_returns_notice(tmp_path, monkeypatch):
    """frontmatter 损坏的 Skill 不能被使用，只能给提示。"""
    directory = tmp_path / "broken"
    directory.mkdir()
    (directory / "SKILL.md").write_text("# 没有 frontmatter\n", encoding="utf-8")
    monkeypatch.setenv(SKILL_ROOT_ENV, str(tmp_path))

    block, _ = asyncio.run(prepare_turn("broken"))
    assert "不可用" in block
    assert "frontmatter" in block


def test_prepare_turn_without_skill_root(tmp_path, monkeypatch):
    """技能目录不存在时给"未配置"提示，而不是含糊的"Skill 不存在"。

    🔴 loader 现在永远有值（默认指向 backend/data/skills），
       所以这里用"指向一个不存在的目录"来构造该场景，而不是 delenv。
    """
    missing = tmp_path / "no-such-dir"
    monkeypatch.setenv(SKILL_ROOT_ENV, str(missing))

    assert get_skill_loader().root.is_dir() is False

    block, _ = asyncio.run(prepare_turn("alpha"))
    assert "不可用" in block
    assert "未配置" in block


def test_prepare_turn_rejects_traversal_name(tmp_path, monkeypatch):
    monkeypatch.setenv(SKILL_ROOT_ENV, str(tmp_path))
    block, _ = asyncio.run(prepare_turn("../etc/passwd"))
    assert "不可用" in block
    # 不合法名称不会注入任何正文
    assert "步骤" not in block


# --------------------------------------------------------------------------
# 注入位置：进消息列表，但不写回 state
# --------------------------------------------------------------------------

class _FakeLLM:
    """记录本次调用看到的完整消息列表。"""

    def __init__(self) -> None:
        self.seen: list = []

    def bind_tools(self, tools):  # noqa: ARG002 - 只要不报错
        return self

    async def ainvoke(self, messages):
        self.seen = list(messages)
        return AIMessage(content="ok")


def test_agent_node_injects_skill_but_not_into_state(monkeypatch):
    fake = _FakeLLM()
    monkeypatch.setattr(nodes, "get_llm", lambda: fake)

    state = {
        "messages": [
            SystemMessage(content="旧系统提示", id="system"),
            HumanMessage(content="用户问题", id="q1"),
        ],
        "tool_rounds": 0,
        "skill_block": build_skill_block("alpha", "ALPHA-BODY"),
    }

    node = nodes.make_agent_node([])
    out = asyncio.run(node(state))

    # 1) 系统提示仍然只有一条，且是当前 SYSTEM_PROMPT（P0-02 约束不变）
    system_msgs = [m for m in fake.seen if isinstance(m, SystemMessage)]
    assert len(system_msgs) == 1
    assert system_msgs[0].content == nodes.SYSTEM_PROMPT

    # 2) Skill 以 HumanMessage 形式插在系统提示之后、问题之前
    assert len(fake.seen) == 3
    assert isinstance(fake.seen[1], HumanMessage)
    assert "ALPHA-BODY" in fake.seen[1].content
    assert fake.seen[2].content == "用户问题"

    # 3) 🔴 不写回 state：返回的消息里没有技能正文
    assert "skill_block" not in out
    for message in out["messages"]:
        assert "ALPHA-BODY" not in (message.content or "")


def test_agent_node_without_skill_keeps_two_messages(monkeypatch):
    fake = _FakeLLM()
    monkeypatch.setattr(nodes, "get_llm", lambda: fake)

    state = {
        "messages": [
            SystemMessage(content="旧系统提示", id="system"),
            HumanMessage(content="用户问题", id="q1"),
        ],
        "tool_rounds": 0,
    }

    asyncio.run(nodes.make_agent_node([])(state))
    assert len(fake.seen) == 2          # 不注入时行为与改造前一致


# --------------------------------------------------------------------------
# 请求契约
# --------------------------------------------------------------------------

def test_stream_request_accepts_skill_name():
    payload = StreamRequest(question="问题", thread_id="t1", skill_name="rag-evaluation")
    assert payload.skill_name == "rag-evaluation"


def test_stream_request_skill_name_optional():
    payload = StreamRequest(question="问题", thread_id="t1")
    assert payload.skill_name is None


def test_stream_request_rejects_overlong_skill_name():
    with pytest.raises(Exception):
        StreamRequest(question="问题", thread_id="t1", skill_name="x" * 65)
