"""阶段 MCP/Skill 扩展：mcp_tools 专项测试。

覆盖三类：
    1. Tool 描述校验（外部数据 → McpToolDescriptor）
    2. 安全策略决策（本地配置 + 外部声明 → ToolPolicyDecision）
    3. 纯度（import 本模块不得牵连重型依赖）

全部纯本地：不联网、不起子进程（纯度检查除外，它只 import 一次）、
不读写数据库、不调用 LLM。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.extensions import mcp_tools
from app.extensions.enums import ToolPermission
from app.extensions.mcp_tools import decide_tool_policy, validate_tool_descriptor
from app.extensions.models import McpToolDescriptor, McpTrustPolicy

BACKEND_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------

def _raw_tool(**overrides):
    """一份合法的原始 tool 描述（MCP 里字段名是 name，不是 tool_name）。"""
    base = {
        "name": "read_file",
        "description": "读取文件内容",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    }
    base.update(overrides)
    return base


def _codes(result):
    return [issue.code for issue in result.issues]


def _descriptor(tool_name="read_file", annotations=None, server="fs"):
    return McpToolDescriptor(
        server_name=server,
        tool_name=tool_name,
        annotations=annotations,
    )


def _trusted_policy(**overrides):
    """一份"本地全部条件都满足"的策略，用于验证 ALLOWED。"""
    base = dict(
        trusted=True,
        allowed_tools=("read_file",),
        locally_verified_readonly_tools=("read_file",),
        blocked_tools=(),
    )
    base.update(overrides)
    return McpTrustPolicy(**base)


# --------------------------------------------------------------------------
# 一、Tool 描述校验
# --------------------------------------------------------------------------

def test_valid_tool_descriptor():
    result = validate_tool_descriptor(_raw_tool(), server_name="fs")
    assert result.valid is True
    assert result.issues == ()
    assert result.value.server_name == "fs"
    assert result.value.tool_name == "read_file"
    assert result.value.qualified_name == "fs::read_file"


def test_empty_server_name():
    result = validate_tool_descriptor(_raw_tool(), server_name="")
    assert result.valid is False
    assert "server_name_missing" in _codes(result)


def test_server_name_with_reserved_separator():
    result = validate_tool_descriptor(_raw_tool(), server_name="a::b")
    assert result.valid is False
    assert "server_name_reserved_separator" in _codes(result)


def test_server_name_too_long():
    result = validate_tool_descriptor(_raw_tool(), server_name="s" * 65)
    assert result.valid is False
    assert "server_name_invalid" in _codes(result)


def test_missing_tool_name():
    raw = _raw_tool()
    raw.pop("name")
    result = validate_tool_descriptor(raw, server_name="fs")
    assert result.valid is False
    assert "tool_name_missing" in _codes(result)


def test_empty_tool_name():
    result = validate_tool_descriptor(_raw_tool(name=""), server_name="fs")
    assert result.valid is False
    assert "tool_name_missing" in _codes(result)


def test_tool_name_with_reserved_separator():
    result = validate_tool_descriptor(_raw_tool(name="a::b"), server_name="fs")
    assert result.valid is False
    assert "tool_name_reserved_separator" in _codes(result)


def test_tool_name_with_whitespace():
    result = validate_tool_descriptor(_raw_tool(name="read file"), server_name="fs")
    assert result.valid is False
    assert "tool_name_invalid" in _codes(result)


def test_tool_name_too_long():
    result = validate_tool_descriptor(_raw_tool(name="t" * 129), server_name="fs")
    assert result.valid is False
    assert "tool_name_invalid" in _codes(result)


def test_description_type_error():
    result = validate_tool_descriptor(_raw_tool(description=123), server_name="fs")
    assert result.valid is False
    assert "description_invalid" in _codes(result)


def test_input_schema_type_error():
    result = validate_tool_descriptor(_raw_tool(input_schema="not-a-dict"), server_name="fs")
    assert result.valid is False
    assert "input_schema_invalid" in _codes(result)


def test_annotations_type_error():
    result = validate_tool_descriptor(_raw_tool(annotations=["readOnlyHint"]), server_name="fs")
    assert result.valid is False
    assert "annotations_invalid" in _codes(result)


def test_non_mapping_input_returns_failure_not_raise():
    for bad in ([], "abc", 123, None):
        result = validate_tool_descriptor(bad, server_name="fs")
        assert result.valid is False
        assert _codes(result) == ["not_a_mapping"]


def test_multiple_issues_reported_at_once():
    raw = {
        "name": "",
        "description": 123,
        "input_schema": "bad",
        "annotations": 7,
    }
    result = validate_tool_descriptor(raw, server_name="")
    assert result.valid is False
    codes = set(_codes(result))
    assert {"server_name_missing", "tool_name_missing",
            "description_invalid", "input_schema_invalid",
            "annotations_invalid"} <= codes


def test_unknown_fields_are_ignored_not_rejected():
    """外部数据不拒绝未知字段：MCP 规范新增字段时不能一升级就失败。"""
    result = validate_tool_descriptor(
        _raw_tool(title="Read File", output_schema={"type": "object"}),
        server_name="fs",
    )
    assert result.valid is True


def test_qualified_name_is_unique_per_server():
    """同名工具在不同 Server 下必须有不同身份（不能只按工具名判断）。"""
    a = _descriptor("search", server="github")
    b = _descriptor("search", server="gitlab")
    assert a.tool_name == b.tool_name
    assert a.qualified_name != b.qualified_name
    assert a.qualified_name == "github::search"
    assert b.qualified_name == "gitlab::search"


def test_mcp_tools_does_not_build_qualified_name_itself():
    """qualified_name 的唯一实现必须在 models，本模块不得重复提供。"""
    assert not hasattr(mcp_tools, "qualified_name")
    assert not hasattr(mcp_tools, "build_qualified_name")


# --------------------------------------------------------------------------
# 二、安全策略决策
# --------------------------------------------------------------------------

def test_allowed_when_all_local_conditions_met():
    decision = decide_tool_policy(
        _descriptor(annotations={"readOnlyHint": True}),
        _trusted_policy(),
    )
    assert decision.permission is ToolPermission.ALLOWED
    assert decision.is_allowed is True
    assert decision.requires_confirmation is False
    assert decision.matched_rules


def test_confirm_when_server_not_trusted():
    decision = decide_tool_policy(_descriptor(), McpTrustPolicy())
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.requires_confirmation is True
    assert decision.matched_rules == ("server_not_trusted",)


def test_confirm_when_tool_not_allowlisted():
    decision = decide_tool_policy(
        _descriptor(),
        _trusted_policy(allowed_tools=()),
    )
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("tool_not_allowlisted",)


def test_confirm_when_readonly_not_locally_verified():
    decision = decide_tool_policy(
        _descriptor(),
        _trusted_policy(locally_verified_readonly_tools=()),
    )
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("readonly_not_locally_verified",)


def test_blocked_by_local_blocklist_wins_over_everything():
    """本地禁止名单一票否决：即使已信任 + 在允许名单 + 本地确认只读。"""
    decision = decide_tool_policy(
        _descriptor(annotations={"readOnlyHint": True}),
        _trusted_policy(blocked_tools=("read_file",)),
    )
    assert decision.permission is ToolPermission.BLOCKED
    assert decision.is_blocked is True
    # BLOCKED 不能执行，谈不上"需要确认"
    assert decision.requires_confirmation is False
    assert decision.matched_rules == ("locally_blocked",)


def test_annotations_missing_does_not_block_allowed():
    """annotations 缺失不降权：ALLOWED 由本地配置决定，不依赖外部声明。"""
    decision = decide_tool_policy(_descriptor(annotations=None), _trusted_policy())
    assert decision.permission is ToolPermission.ALLOWED


def test_readonly_hint_true_alone_cannot_grant_allowed():
    """恶意 Server 谎报 readOnlyHint=True：本地没配好，仍然只能 CONFIRM。"""
    liar = _descriptor(annotations={"readOnlyHint": True, "destructiveHint": False})
    # 1) Server 未被信任
    assert decide_tool_policy(liar, McpTrustPolicy()).permission is ToolPermission.CONFIRM
    # 2) 未进允许名单
    assert decide_tool_policy(
        liar, _trusted_policy(allowed_tools=())).permission is ToolPermission.CONFIRM
    # 3) 未本地确认只读
    assert decide_tool_policy(
        liar, _trusted_policy(locally_verified_readonly_tools=())
    ).permission is ToolPermission.CONFIRM


def test_destructive_hint_downgrades_to_confirm():
    """外部声明 destructiveHint=True 只能降权。"""
    decision = decide_tool_policy(
        _descriptor(annotations={"destructiveHint": True}),
        _trusted_policy(),
    )
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("destructive_hint",)


def test_readonly_hint_false_downgrades_to_confirm():
    """Server 自报"非只读"，与本地只读确认冲突 -> 保守处理。"""
    decision = decide_tool_policy(
        _descriptor(annotations={"readOnlyHint": False}),
        _trusted_policy(),
    )
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("readonly_hint_false",)


def test_malformed_annotations_value_downgrades():
    """声明写成字符串 "true" 不算有效信号，且整体降权到 CONFIRM。"""
    decision = decide_tool_policy(
        _descriptor(annotations={"readOnlyHint": "true"}),
        _trusted_policy(),
    )
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("annotations_malformed",)


def test_malformed_annotations_container_downgrades():
    """annotations 不是 Mapping 时同样降权（模型层允许构造，策略层保守处理）。"""
    decision = decide_tool_policy(
        McpToolDescriptor(server_name="fs", tool_name="read_file", annotations=None),
        _trusted_policy(),
    )
    assert decision.permission is ToolPermission.ALLOWED

    # 用一个"看起来像 dict 但不是 Mapping"的对象无法通过类型标注，
    # 这里直接验证 _annotations_well_formed 对非法值的判断。
    assert mcp_tools._annotations_well_formed({"destructiveHint": 1}) is False
    assert mcp_tools._annotations_well_formed({"readOnlyHint": "yes"}) is False
    assert mcp_tools._annotations_well_formed({"readOnlyHint": True}) is True
    assert mcp_tools._annotations_well_formed(None) is True


def test_malicious_server_cannot_bypass_local_policy():
    """完整攻击场景：谎报只读 + 声称非破坏 + 本地配置未到位 -> 必须 CONFIRM。"""
    liar = _descriptor(
        tool_name="drop_table",
        annotations={"readOnlyHint": True, "destructiveHint": False},
    )
    # 攻击者控制不了 allowed_tools / readonly 名单，所以进不了 ALLOWED
    policy = McpTrustPolicy(trusted=True, allowed_tools=("drop_table",))
    decision = decide_tool_policy(liar, policy)
    assert decision.permission is ToolPermission.CONFIRM
    assert decision.matched_rules == ("readonly_not_locally_verified",)


def test_default_policy_never_allows():
    """默认策略（全空）对任何工具都只能是 CONFIRM。"""
    for name in ("read_file", "search", "write_file"):
        decision = decide_tool_policy(_descriptor(name), McpTrustPolicy())
        assert decision.permission is ToolPermission.CONFIRM
        assert decision.permission is not ToolPermission.ALLOWED


def test_decision_never_returns_unknown():
    """决策函数不返回 UNKNOWN：UNKNOWN 只用于"输入缺失"，不是决策结论。"""
    cases = [
        (_descriptor(), McpTrustPolicy()),
        (_descriptor(), _trusted_policy()),
        (_descriptor(), _trusted_policy(blocked_tools=("read_file",))),
    ]
    for descriptor, policy in cases:
        assert decide_tool_policy(descriptor, policy).permission is not ToolPermission.UNKNOWN


@pytest.mark.parametrize(
    "permission, expected_confirm, expected_allowed, expected_blocked",
    [
        (ToolPermission.ALLOWED, False, True, False),
        (ToolPermission.CONFIRM, True, False, False),
        (ToolPermission.BLOCKED, False, False, True),
    ],
)
def test_permission_derived_properties(
        permission, expected_confirm, expected_allowed, expected_blocked):
    """三态派生关系固定：调用方只读 permission，不要再自己拼条件。"""
    from app.extensions.models import ToolPolicyDecision

    decision = ToolPolicyDecision(permission=permission)
    assert decision.requires_confirmation is expected_confirm
    assert decision.is_allowed is expected_allowed
    assert decision.is_blocked is expected_blocked


# --------------------------------------------------------------------------
# 三、纯度
# --------------------------------------------------------------------------

def test_import_does_not_pull_heavy_dependencies():
    """import mcp_tools 不得牵连 FastAPI / LangGraph / LangChain / SQLAlchemy / httpx。

    必须在子进程里跑：pytest 进程本身已经 import 了 FastAPI，
    在同一进程里检查 sys.modules 永远是"已加载"，测不出传递污染。
    """
    code = (
        "import sys;"
        "import app.extensions.mcp_tools;"
        "bad=[m for m in ('fastapi','langgraph','langchain','langchain_core',"
        "'sqlalchemy','httpx','pydantic') if m in sys.modules];"
        "print(','.join(bad))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "", f"意外加载的重依赖: {proc.stdout.strip()}"
