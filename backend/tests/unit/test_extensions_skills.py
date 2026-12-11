"""阶段 MCP/Skill 扩展：skills 专项测试。

覆盖三块：
    1. Skill 名称校验（含路径穿越、绝对路径、盘符、URL 编码穿越、保留名）
    2. Skill 元数据校验（类型、必填、多错误同时返回）
    3. Skill 选择策略（只有 available 能被选中；其余一律不选并给出原因）

全部纯本地：不读磁盘、不解析 Markdown、不联网。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.extensions.enums import SkillStatus
from app.extensions.models import ExtensionConfigError, SkillMetadata
from app.extensions.skills import (
    resolve_skill_selection,
    validate_skill_metadata,
    validate_skill_name,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def _codes(result):
    return [issue.code for issue in result.issues]


def _meta(name="rag-evaluation", status=SkillStatus.AVAILABLE, **overrides):
    base = dict(
        name=name,
        description="RAG 效果评测",
        status=status,
        scenarios=("评测集回归",),
        source="skills/rag-evaluation/SKILL.md",
        updated_at="2026-11-28T10:12:00+08:00",
        reason=None,
    )
    base.update(overrides)
    return SkillMetadata(**base)


# --------------------------------------------------------------------------
# 一、Skill 名称校验
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["rag-evaluation", "pdf", "a1", "x_y", "a" * 64])
def test_valid_skill_names(name):
    result = validate_skill_name(name)
    assert result.valid is True
    assert result.value == name


def test_name_missing():
    for bad in (None, "", 123, [], {}):
        result = validate_skill_name(bad)
        assert result.valid is False
        assert _codes(result) == ["skill_name_missing"]


def test_name_with_surrounding_whitespace_rejected():
    result = validate_skill_name(" rag-evaluation ")
    assert result.valid is False
    assert _codes(result) == ["skill_name_whitespace"]


def test_name_path_traversal():
    result = validate_skill_name("../etc/passwd")
    assert result.valid is False
    # 先命中路径分隔符（更具体），不会走到 traversal 分支
    assert _codes(result) == ["skill_name_path_separator"]


def test_name_double_dot_only():
    result = validate_skill_name("a..b")
    assert result.valid is False
    assert _codes(result) == ["skill_name_traversal"]


def test_name_absolute_path():
    for bad in ("/etc/skills", "\\server\\share", "C:\\skills"):
        result = validate_skill_name(bad)
        assert result.valid is False
        assert result.issues[0].code in {
            "skill_name_path_separator", "skill_name_invalid"}


def test_name_url_encoded_traversal():
    """%2e%2e%2f 不会被解码成 ../，但它含 % 与 /，必须被拒。"""
    for bad in ("%2e%2e%2fetc", "..%2f", "%2e%2e"):
        result = validate_skill_name(bad)
        assert result.valid is False


def test_name_illegal_characters():
    for bad in ("Rag-Eval", "rag eval", "rag.eval", "rag@eval", "技能"):
        result = validate_skill_name(bad)
        assert result.valid is False
        assert _codes(result) == ["skill_name_invalid"]


def test_name_too_long():
    result = validate_skill_name("a" * 65)
    assert result.valid is False
    assert _codes(result) == ["skill_name_invalid"]


@pytest.mark.parametrize("reserved", ["con", "prn", "aux", "nul", "com1", "lpt9"])
def test_name_reserved_device_names(reserved):
    result = validate_skill_name(reserved)
    assert result.valid is False
    assert _codes(result) == ["skill_name_reserved"]


# --------------------------------------------------------------------------
# 二、Skill 元数据校验
# --------------------------------------------------------------------------

def test_metadata_valid():
    result = validate_skill_metadata({
        "name": "rag-evaluation",
        "description": "RAG 效果评测",
        "status": "available",
        "scenarios": ["评测集回归", "参数对比"],
        "source": "skills/rag-evaluation/SKILL.md",
    })
    assert result.valid is True
    assert result.value.name == "rag-evaluation"
    assert result.value.status is SkillStatus.AVAILABLE
    assert result.value.scenarios == ("评测集回归", "参数对比")


def test_metadata_non_mapping():
    for bad in ([], "abc", 123, None):
        result = validate_skill_metadata(bad)
        assert result.valid is False
        assert _codes(result) == ["not_a_mapping"]


def test_metadata_status_missing_defaults_to_unknown():
    result = validate_skill_metadata({"name": "rag-evaluation"})
    assert result.valid is True
    assert result.value.status is SkillStatus.UNKNOWN


def test_metadata_status_invalid_string():
    result = validate_skill_metadata({"name": "x", "status": "enabled"})
    assert result.valid is False
    assert "skill_status_invalid" in _codes(result)


def test_metadata_status_accepts_enum_member():
    result = validate_skill_metadata({"name": "x", "status": SkillStatus.INVALID})
    assert result.valid is True
    assert result.value.status is SkillStatus.INVALID


def test_metadata_field_type_errors():
    result = validate_skill_metadata({
        "name": "x",
        "description": 1,
        "scenarios": "not-a-list",
        "source": 2,
        "updated_at": 3,
        "reason": 4,
    })
    assert result.valid is False
    codes = set(_codes(result))
    assert {
        "skill_description_invalid",
        "skill_scenarios_invalid",
        "skill_source_invalid",
        "skill_updated_at_invalid",
        "skill_reason_invalid",
    } <= codes


def test_metadata_multiple_errors_at_once():
    result = validate_skill_metadata({
        "name": "../bad",
        "description": "x" * 1001,
        "scenarios": ["ok", 123],
    })
    assert result.valid is False
    codes = set(_codes(result))
    assert "skill_name_path_separator" in codes
    assert "skill_description_too_long" in codes
    assert "skill_scenarios_invalid" in codes


def test_metadata_scenarios_limits():
    too_many = validate_skill_metadata({"name": "x", "scenarios": ["s"] * 21})
    assert "skill_scenarios_too_many" in _codes(too_many)

    too_long = validate_skill_metadata({"name": "x", "scenarios": ["s" * 201]})
    assert "skill_scenario_too_long" in _codes(too_long)


# --------------------------------------------------------------------------
# 三、Skill 选择策略
# --------------------------------------------------------------------------

def _available(*metas):
    return {m.name: m for m in metas}


def test_selection_default_when_not_requested():
    for requested in (None, "", "   "):
        sel = resolve_skill_selection(requested, _available(_meta()))
        assert sel.requested is None
        assert sel.selected is None
        assert sel.is_default_agent is True
        assert sel.status is SkillStatus.UNKNOWN
        assert "默认 Agent" in sel.reason


def test_selection_available_skill():
    sel = resolve_skill_selection("rag-evaluation", _available(_meta()))
    assert sel.requested == "rag-evaluation"
    assert sel.selected == "rag-evaluation"
    assert sel.is_selected is True
    assert sel.status is SkillStatus.AVAILABLE


def test_selection_unavailable_skill_not_selected():
    sel = resolve_skill_selection(
        "legacy-report",
        _available(_meta("legacy-report", SkillStatus.UNAVAILABLE, reason="依赖服务已下线")),
    )
    assert sel.selected is None
    assert sel.status is SkillStatus.UNAVAILABLE
    assert "依赖服务已下线" in sel.reason


def test_selection_invalid_skill_not_selected():
    sel = resolve_skill_selection(
        "broken-skill",
        _available(_meta("broken-skill", SkillStatus.INVALID, reason="缺少 name 字段")),
    )
    assert sel.selected is None
    assert sel.status is SkillStatus.INVALID
    assert "缺少 name 字段" in sel.reason


def test_selection_unknown_status_not_selected():
    """UNKNOWN 绝不能当成可用 —— 这是本模块最重要的一条。"""
    sel = resolve_skill_selection(
        "mystery",
        _available(_meta("mystery", SkillStatus.UNKNOWN)),
    )
    assert sel.selected is None
    assert sel.status is SkillStatus.UNKNOWN
    assert "状态未知" in sel.reason


def test_selection_not_found():
    sel = resolve_skill_selection("no-such-skill", _available(_meta()))
    assert sel.selected is None
    assert sel.status is SkillStatus.UNAVAILABLE
    assert "不存在" in sel.reason


def test_selection_invalid_name_rejected():
    sel = resolve_skill_selection("../etc/passwd", _available(_meta()))
    assert sel.selected is None
    assert sel.status is SkillStatus.UNAVAILABLE
    assert "名称不合法" in sel.reason


def test_selection_trims_whitespace_but_reports_trimmed_name():
    sel = resolve_skill_selection("  rag-evaluation  ", _available(_meta()))
    assert sel.selected == "rag-evaluation"
    assert sel.requested == "rag-evaluation"


def test_selection_empty_available():
    sel = resolve_skill_selection("rag-evaluation", {})
    assert sel.selected is None
    assert "不存在" in sel.reason


def test_selection_requires_mapping():
    with pytest.raises(ExtensionConfigError):
        resolve_skill_selection("rag-evaluation", ["rag-evaluation"])


def test_selection_result_fields_are_complete():
    """SkillSelection 的四个字段都要有明确值，不能留空让人猜。"""
    sel = resolve_skill_selection("rag-evaluation", _available(_meta()))
    assert isinstance(sel.requested, str)
    assert isinstance(sel.selected, str)
    assert isinstance(sel.status, SkillStatus)
    assert sel.reason


# --------------------------------------------------------------------------
# 四、纯度
# --------------------------------------------------------------------------

def test_import_does_not_pull_heavy_dependencies():
    code = (
        "import sys;"
        "import app.extensions.skills;"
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
