"""Skill 上传 / 删除：真实 multipart + 真实文件系统。

🔴 不用 Mock 证明文件系统安全：
   路径穿越、重复名、超限、符号链接越界都跑真实目录操作。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.main import app
from app.mcp.bootstrap import SKILL_ROOT_ENV, get_skill_loader
from app.skill_loader import DEFAULT_MAX_BYTES, SkillLoader


class _FakeUser:
    id = 7
    username = "admin"
    is_admin = True
    is_active = True


def _skill_text(name: str, description: str = "示例技能", body: str = "步骤一：先看评测集。") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "scenarios:\n"
        "  - 回归\n"
        "---\n"
        f"{body}\n"
    )


async def _upload(filename: str, content: bytes | str, skill_root: Path):
    data = content.encode("utf-8") if isinstance(content, str) else content
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/skills",
            files={"file": (filename, data, "text/markdown")},
        )
        payload = response.json() if response.content else None
        return response.status_code, payload


async def _delete(name: str):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.delete(f"/api/v1/skills/{name}")
        return response.status_code, (response.json() if response.content else None)


async def _list():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/skills")
        return response.status_code, response.json()


def _run(scenario):
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    try:
        return asyncio.run(scenario())
    finally:
        app.dependency_overrides.clear()


@pytest.fixture()
def skill_root(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setenv(SKILL_ROOT_ENV, str(root))
    return root


# --------------------------------------------------------------------------
# 上传成功
# --------------------------------------------------------------------------

def test_upload_valid_skill_is_written_and_loadable(skill_root):
    code, body = _run(lambda: _upload(
        "SKILL.md", _skill_text("my-skill", "我的技能"), skill_root))

    assert code == 201
    assert body["name"] == "my-skill"
    assert body["status"] == "available"
    assert body["description"] == "我的技能"
    assert body["source"] == "skills/my-skill/SKILL.md"
    assert "步骤一" in body["content"]
    # 绝对路径不外泄
    assert str(skill_root) not in json.dumps(body, ensure_ascii=False)

    saved = skill_root / "my-skill" / "SKILL.md"
    assert saved.is_file()
    assert saved.read_text(encoding="utf-8") == _skill_text("my-skill", "我的技能")

    # 与 Agent 使用同一条路径：能真的被 Loader 加载
    loaded = get_skill_loader().load_one("my-skill")
    assert loaded.valid and loaded.value.metadata.name == "my-skill"

    code, listed = _run(_list)
    assert code == 200
    assert [item["name"] for item in listed["items"]] == ["my-skill"]


def test_upload_accepts_lowercase_filename(skill_root):
    code, body = _run(lambda: _upload("skill.md", _skill_text("lowercase"), skill_root))
    assert code == 201
    assert (skill_root / "lowercase" / "SKILL.md").is_file()
    assert body["name"] == "lowercase"


# --------------------------------------------------------------------------
# 上传失败：都不能落盘
# --------------------------------------------------------------------------

def test_wrong_filename_is_rejected(skill_root):
    code, body = _run(lambda: _upload(
        "notes.md", _skill_text("whatever"), skill_root))
    assert code == 422
    assert "SKILL.md" in body["detail"]
    assert list(skill_root.iterdir()) == []


def test_missing_frontmatter_is_rejected(skill_root):
    code, body = _run(lambda: _upload(
        "SKILL.md", "# 没有 frontmatter\n", skill_root))
    assert code == 422
    assert "frontmatter" in body["detail"]
    assert list(skill_root.iterdir()) == []


def test_invalid_skill_name_is_rejected(skill_root):
    for name in ("BadName", "../escape", "with space", "con"):
        code, body = _run(lambda n=name: _upload("SKILL.md", _skill_text(n), skill_root))
        assert code == 422, name
        assert body["detail"]
    assert list(skill_root.iterdir()) == []


def test_empty_file_is_rejected(skill_root):
    code, body = _run(lambda: _upload("SKILL.md", b"", skill_root))
    assert code == 422
    assert "不能为空" in body["detail"]


def test_oversize_file_is_rejected(skill_root):
    big = _skill_text("huge", "x" * (DEFAULT_MAX_BYTES + 10))
    code, body = _run(lambda: _upload("SKILL.md", big, skill_root))
    assert code == 413
    assert "上限" in body["detail"]
    assert list(skill_root.iterdir()) == []


def test_duplicate_does_not_overwrite(skill_root):
    code, _ = _run(lambda: _upload("SKILL.md", _skill_text("dup", "第一版"), skill_root))
    assert code == 201

    code, body = _run(lambda: _upload("SKILL.md", _skill_text("dup", "第二版"), skill_root))
    assert code == 409
    assert "已存在" in body["detail"]
    saved = (skill_root / "dup" / "SKILL.md").read_text(encoding="utf-8")
    assert "第一版" in saved and "第二版" not in saved


def test_non_utf8_content_is_rejected(skill_root):
    code, body = _run(lambda: _upload(
        "SKILL.md", b"---\nname: gbk\n---\n\xc4\xe3\xba\xc3", skill_root))
    assert code == 422
    assert "UTF-8" in body["detail"] or "frontmatter" in body["detail"]


# --------------------------------------------------------------------------
# 删除
# --------------------------------------------------------------------------

def test_delete_removes_directory_and_list_refreshes(skill_root):
    _run(lambda: _upload("SKILL.md", _skill_text("removable"), skill_root))
    assert (skill_root / "removable").is_dir()

    code, _ = _run(lambda: _delete("removable"))
    assert code == 204
    assert not (skill_root / "removable").exists()

    _, listed = _run(_list)
    assert [item["name"] for item in listed["items"]] == []


def test_delete_unknown_skill_404(skill_root):
    code, body = _run(lambda: _delete("ghost"))
    assert code == 404
    assert "不存在" in body["detail"]


def test_delete_rejects_traversal_and_root(skill_root):
    (skill_root / "keep").mkdir()
    (skill_root / "keep" / "SKILL.md").write_text(_skill_text("keep"), encoding="utf-8")

    loader = SkillLoader(skill_root)
    for name in ("..", "../keep", "keep/../keep"):
        result = loader.delete(name)
        assert not result.valid
        assert result.issues[0].code in {
            "skill_name_traversal", "skill_name_path_separator"}

    # 根目录本身也不能被当作 Skill 删除
    root_result = loader.delete(".")
    assert not root_result.valid
    assert (skill_root / "keep").is_dir()


def test_delete_refuses_symlink_escape(skill_root, tmp_path):
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(_skill_text("outside-skill"), encoding="utf-8")
    link = skill_root / "linked"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建目录符号链接（Windows 需要开发者模式/管理员）")

    result = SkillLoader(skill_root).delete("linked")
    assert not result.valid
    assert result.issues[0].code == "skill_symlink"
    # 链接本身还在，目标目录也还在 —— 没有跟随、没有误删
    assert link.is_symlink()
    assert (outside / "SKILL.md").is_file()


# --------------------------------------------------------------------------
# Loader 层：写入边界（不经过 HTTP）
# --------------------------------------------------------------------------

def test_save_new_supports_trailing_quoted_description(skill_root):
    text = (
        "---\n"
        'name: quoted\n'
        'description: 避免"传上去了但搜不到"\n'
        "---\n"
        "正文\n"
    )
    loader = SkillLoader(skill_root)
    result = loader.save_new(text)
    assert result.valid
    assert result.value.metadata.description == '避免"传上去了但搜不到"'
