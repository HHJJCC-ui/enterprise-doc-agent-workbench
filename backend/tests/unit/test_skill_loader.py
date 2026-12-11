"""Skill Loader：真实文件系统测试。

用 pytest 的 `tmp_path` 建真实目录与真实 SKILL.md，
不 mock 任何文件操作 —— 路径安全、大小上限、frontmatter 解析都必须真跑。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.extensions.enums import SkillStatus
from app.extensions.skills import resolve_skill_selection
from app.skill_loader import (
    DEFAULT_MAX_BYTES,
    SkillLoadError,
    SkillLoader,
    parse_frontmatter,
)


def _write_skill(root: Path, dir_name: str, body: str = "# 标题\n\n正文", **fields) -> Path:
    directory = root / dir_name
    directory.mkdir(parents=True, exist_ok=True)
    meta = {"name": dir_name, "description": "示例技能"}
    meta.update(fields)
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, (list, tuple)):
            lines.append(f"{key}:")
            lines.extend(f"  - {item}" for item in value)
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    (directory / "SKILL.md").write_text("\n".join(lines) + "\n" + body, encoding="utf-8")
    return directory


# --------------------------------------------------------------------------
# frontmatter 解析
# --------------------------------------------------------------------------

def test_parse_frontmatter_scalars_and_list():
    text = (
        "---\n"
        "name: rag-evaluation\n"
        "description: RAG 效果评测\n"
        "scenarios:\n"
        "  - 评测集回归\n"
        "  - 参数对比\n"
        "---\n"
        "# 正文\n"
    )
    fields, body = parse_frontmatter(text)
    assert fields["name"] == "rag-evaluation"
    assert fields["scenarios"] == ("评测集回归", "参数对比")
    assert body.strip() == "# 正文"


def test_parse_frontmatter_absent_returns_original():
    fields, body = parse_frontmatter("# 只有正文")
    assert fields == {}
    assert body == "# 只有正文"


def test_parse_frontmatter_unclosed_returns_original():
    fields, body = parse_frontmatter("---\nname: x\n")
    assert fields == {}
    assert body == "---\nname: x\n"


# --------------------------------------------------------------------------
# 发现
# --------------------------------------------------------------------------

def test_discover_valid_skill(tmp_path):
    _write_skill(tmp_path, "rag-evaluation", description="RAG 评测", scenarios=["回归"])
    result = SkillLoader(tmp_path).discover()

    assert result.errors == ()
    assert len(result.skills) == 1
    skill = result.skills[0]
    assert skill.metadata.name == "rag-evaluation"
    assert skill.metadata.status is SkillStatus.AVAILABLE
    assert skill.metadata.scenarios == ("回归",)
    assert "# 标题" in skill.content


def test_discover_multiple_skills(tmp_path):
    _write_skill(tmp_path, "alpha")
    _write_skill(tmp_path, "beta")
    result = SkillLoader(tmp_path).discover()
    assert sorted(s.metadata.name for s in result.skills) == ["alpha", "beta"]


def test_discover_ignores_plain_files(tmp_path):
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    _write_skill(tmp_path, "alpha")
    result = SkillLoader(tmp_path).discover()
    assert [s.metadata.name for s in result.skills] == ["alpha"]


def test_discover_ignores_nested_directories(tmp_path):
    """只扫一层：skills/a/b/SKILL.md 不算技能，避免同名歧义。"""
    nested = tmp_path / "outer" / "inner"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_text("---\nname: inner\n---\n", encoding="utf-8")
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    # outer 缺 SKILL.md -> 记为错误
    assert any(e.code == "skill_file_missing" for e in result.errors)


def test_discover_missing_root(tmp_path):
    result = SkillLoader(tmp_path / "nope").discover()
    assert result.skills == ()
    assert result.errors[0].code == "root_missing"


# --------------------------------------------------------------------------
# 各类拒绝
# --------------------------------------------------------------------------

def test_missing_skill_file(tmp_path):
    (tmp_path / "empty-skill").mkdir()
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "skill_file_missing"


def test_invalid_directory_name(tmp_path):
    bad = tmp_path / "Bad Name"
    bad.mkdir()
    (bad / "SKILL.md").write_text("---\nname: Bad Name\n---\n", encoding="utf-8")
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "name_invalid"


def test_name_mismatch_rejected(tmp_path):
    """目录叫 alpha，frontmatter 写 beta —— 身份混淆，必须拒。"""
    directory = tmp_path / "alpha"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: beta\ndescription: x\n---\n正文\n", encoding="utf-8")
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "name_mismatch"


def test_missing_frontmatter_rejected(tmp_path):
    directory = tmp_path / "alpha"
    directory.mkdir()
    (directory / "SKILL.md").write_text("# 没有 frontmatter\n", encoding="utf-8")
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "frontmatter_missing"


def test_oversized_skill_rejected(tmp_path):
    directory = tmp_path / "alpha"
    directory.mkdir()
    body = "x" * (DEFAULT_MAX_BYTES + 10)
    (directory / "SKILL.md").write_text(
        f"---\nname: alpha\ndescription: d\n---\n{body}", encoding="utf-8")
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "too_large"


def test_invalid_metadata_rejected(tmp_path):
    """description 超长会被 extensions 的元数据校验拦下。"""
    _write_skill(tmp_path, "alpha", description="d" * 1001)
    result = SkillLoader(tmp_path).discover()
    assert result.skills == ()
    assert result.errors[0].code == "skill_description_too_long"


def test_bom_file_is_accepted(tmp_path):
    directory = tmp_path / "alpha"
    directory.mkdir()
    (directory / "SKILL.md").write_bytes(
        b"\xef\xbb\xbf---\nname: alpha\ndescription: d\n---\n\xe6\xad\xa3\xe6\x96\x87\n")
    result = SkillLoader(tmp_path).discover()
    assert len(result.skills) == 1
    assert "正文" in result.skills[0].content


def test_symlink_escape_rejected(tmp_path):
    """符号链接指向根目录之外时必须拒绝（Windows 需要开发者模式，失败则跳过）。"""
    outside = tmp_path.parent / "outside-skill"
    outside.mkdir(exist_ok=True)
    (outside / "SKILL.md").write_text(
        "---\nname: evil\ndescription: d\n---\n", encoding="utf-8")

    root = tmp_path / "skills"
    root.mkdir()
    link = root / "evil"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")

    result = SkillLoader(root).discover()
    assert result.skills == ()
    assert result.errors[0].code == "path_escape"


# --------------------------------------------------------------------------
# 单个加载
# --------------------------------------------------------------------------

def test_load_one_success(tmp_path):
    _write_skill(tmp_path, "alpha", description="描述")
    result = SkillLoader(tmp_path).load_one("alpha")
    assert result.valid is True
    assert result.value.metadata.name == "alpha"
    assert "标题" in result.value.content


def test_load_one_rejects_traversal(tmp_path):
    _write_skill(tmp_path, "alpha")
    loader = SkillLoader(tmp_path)
    for bad in ("../alpha", "a/b", "..", "/etc"):
        result = loader.load_one(bad)
        assert result.valid is False
        assert result.issues[0].code.startswith("skill_name")


def test_load_one_not_found(tmp_path):
    result = SkillLoader(tmp_path).load_one("ghost")
    assert result.valid is False
    assert result.issues[0].code == "skill_not_found"


def test_load_one_invalid_skill_returns_failure(tmp_path):
    directory = tmp_path / "alpha"
    directory.mkdir()
    (directory / "SKILL.md").write_text("# 无 frontmatter\n", encoding="utf-8")
    result = SkillLoader(tmp_path).load_one("alpha")
    assert result.valid is False
    assert result.issues[0].code == "frontmatter_missing"


# --------------------------------------------------------------------------
# 与选择策略衔接
# --------------------------------------------------------------------------

def test_discovered_skills_can_be_selected(tmp_path):
    _write_skill(tmp_path, "alpha")
    result = SkillLoader(tmp_path).discover()
    selection = resolve_skill_selection("alpha", result.metadata_map())
    assert selection.selected == "alpha"
    assert selection.status is SkillStatus.AVAILABLE


def test_missing_skill_cannot_be_selected(tmp_path):
    result = SkillLoader(tmp_path).discover()
    selection = resolve_skill_selection("ghost", result.metadata_map())
    assert selection.selected is None
    assert "不存在" in selection.reason
