"""Skill 上传失败清理、Junction 安全与并发删除的定点测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.mcp.bootstrap import resolve_skill_root, SKILL_ROOT_ENV
from app.skill_loader import SkillLoader, SkillLoadError


def _skill_text(name: str = "alpha", description: str = "示例") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n正文\n"


@pytest.fixture()
def loader(tmp_path, monkeypatch) -> SkillLoader:
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setenv(SKILL_ROOT_ENV, str(root))
    return SkillLoader(root)


def test_upload_success_creates_loadable_skill(loader):
    result = loader.save_new(_skill_text("alpha"))
    assert result.valid
    assert (loader.root / "alpha" / "SKILL.md").is_file()
    assert loader.load_one("alpha").valid


def test_duplicate_upload_does_not_delete_existing_skill(loader):
    first = loader.save_new(_skill_text("alpha", "第一版"))
    assert first.valid
    second = loader.save_new(_skill_text("alpha", "第二版"))
    assert not second.valid
    assert second.issues[0].code == "skill_exists"
    assert "第一版" in (loader.root / "alpha" / "SKILL.md").read_text(encoding="utf-8")


def test_directory_create_failure_leaves_no_directory(loader, monkeypatch):
    def fail_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        raise OSError("mkdir blocked")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    result = loader.save_new(_skill_text("alpha"))
    assert not result.valid
    assert result.issues[0].code == "skill_write_error"
    assert not (loader.root / "alpha").exists()


def test_file_create_failure_cleans_created_directory(loader, monkeypatch):
    target = loader.root / "alpha"
    real_open = Path.open

    def fail_open(self, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if self == target / "SKILL.md":
            raise OSError("open blocked")
        return real_open(self, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)
    result = loader.save_new(_skill_text("alpha"))
    assert not result.valid
    assert result.issues[0].code == "skill_write_error"
    assert not target.exists()


def test_metadata_validation_failure_cleans_created_directory(loader, monkeypatch):
    def fail_load(self, directory):
        return SkillLoadError(
            name=directory.name, code="name_mismatch",
            message="强制校验失败", path=str(directory),
        )

    monkeypatch.setattr(SkillLoader, "_load_dir", fail_load)
    result = loader.save_new(_skill_text("alpha"))
    assert not result.valid
    assert result.issues[0].code == "name_mismatch"
    assert not (loader.root / "alpha").exists()


def test_failed_upload_can_retry_successfully(loader, monkeypatch):
    real_open = Path.open
    target = loader.root / "alpha"

    def fail_once(self, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if self == target / "SKILL.md" and not self.exists():
            raise OSError("first attempt blocked")
        return real_open(self, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_once)
    first = loader.save_new(_skill_text("alpha"))
    assert not first.valid
    assert not target.exists()

    monkeypatch.undo()
    second = loader.save_new(_skill_text("alpha"))
    assert second.valid
    assert target.is_dir()


def test_concurrent_same_name_upload_has_one_success(loader):
    async def scenario():
        return await asyncio.gather(
            asyncio.to_thread(loader.save_new, _skill_text("alpha")),
            asyncio.to_thread(loader.save_new, _skill_text("alpha")),
        )

    results = asyncio.run(scenario())
    assert sum(result.valid for result in results) == 1
    assert (loader.root / "alpha" / "SKILL.md").is_file()


def test_duplicate_delete_returns_not_found_not_error(loader):
    assert loader.save_new(_skill_text("alpha")).valid

    async def scenario():
        return await asyncio.gather(
            asyncio.to_thread(loader.delete, "alpha"),
            asyncio.to_thread(loader.delete, "alpha"),
        )

    first, second = asyncio.run(scenario())
    assert first.valid
    assert not second.valid
    assert second.issues[0].code == "skill_not_found"
    assert not (loader.root / "alpha").exists()


def test_concurrent_delete_different_skills_do_not_cross_delete(loader):
    for name in ("alpha", "beta"):
        assert loader.save_new(_skill_text(name)).valid

    async def scenario():
        return await asyncio.gather(
            asyncio.to_thread(loader.delete, "alpha"),
            asyncio.to_thread(loader.delete, "beta"),
        )

    results = asyncio.run(scenario())
    assert all(result.valid for result in results)
    assert list(loader.root.iterdir()) == []


def test_empty_residual_directory_can_be_recovered(loader):
    residual = loader.root / "legacy"
    residual.mkdir()
    result = loader.delete("legacy")
    assert result.valid
    assert not residual.exists()


def test_nonempty_invalid_skill_is_not_automatically_deleted(loader):
    broken = loader.root / "broken"
    broken.mkdir()
    (broken / "unknown.bin").write_bytes(b"not owned by upload flow")
    result = loader.delete("broken")
    assert not result.valid
    assert result.issues[0].code == "skill_file_missing"
    assert (broken / "unknown.bin").is_file()


def test_symlink_escape_is_not_followed(loader, tmp_path):
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(_skill_text("outside"), encoding="utf-8")
    link = loader.root / "outside"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")

    result = loader.delete("outside")
    assert not result.valid
    assert result.issues[0].code == "skill_symlink"
    assert link.is_symlink()
    assert (outside / "SKILL.md").is_file()


@pytest.mark.skipif(
    sys.platform != "win32" or not hasattr(Path, "is_junction"),
    reason="仅 Windows 且 Python 支持 Path.is_junction 时执行",
)
@pytest.mark.parametrize("inside_root", [False, True])
def test_windows_junction_is_rejected_without_following_target(tmp_path, inside_root):
    outside = tmp_path / "junction-target"
    outside.mkdir()
    (outside / "SKILL.md").write_text(_skill_text("target"), encoding="utf-8")
    root = tmp_path / "skills"
    root.mkdir()

    if inside_root:
        real = root / "real"
        real.mkdir()
        (real / "SKILL.md").write_text(_skill_text("real"), encoding="utf-8")
        target = outside
    else:
        target = outside

    alias = root / "alias"
    try:
        import _winapi
    except ImportError:
        pytest.skip("当前 Python 未暴露 Windows Junction 创建接口")
    try:
        _winapi.CreateJunction(str(target), str(alias))
    except OSError:
        pytest.skip("当前环境没有创建 Junction 的权限")

    loader = SkillLoader(root)
    assert alias.is_junction()

    result = loader.delete("alias")
    assert not result.valid
    assert result.issues[0].code == "skill_reparse"

    # Junction 本身仍在；目标目录与文件没有被递归删除。
    assert alias.exists() or alias.is_junction()
    if inside_root:
        assert (root / "real" / "SKILL.md").is_file()
    assert (outside / "SKILL.md").is_file()

    discovered = loader.discover()
    assert all(error.code == "skill_reparse" for error in discovered.errors)
    assert all(skill.metadata.name != "alias" for skill in discovered.skills)

    # 清理测试资源：只删 Junction 本身，不动目标。
    if alias.exists():
        os.rmdir(alias)


def test_upload_and_delete_same_name_has_consistent_outcome(loader):
    assert loader.save_new(_skill_text("alpha")).valid

    async def scenario():
        return await asyncio.gather(
            asyncio.to_thread(loader.delete, "alpha"),
            asyncio.to_thread(loader.save_new, _skill_text("alpha", "recreated")),
        )

    deleted, uploaded = asyncio.run(scenario())
    target = loader.root / "alpha" / "SKILL.md"
    if deleted.valid:
        assert uploaded.valid
        assert target.is_file()
    else:
        assert uploaded.issues[0].code == "skill_exists"
        assert target.is_file()


def test_delete_permission_error_is_reported_and_directory_remains(loader, monkeypatch):
    assert loader.save_new(_skill_text("alpha")).valid

    def fail_rmtree(path):
        raise PermissionError("delete blocked")

    monkeypatch.setattr("app.skill_loader._safe_rmtree", fail_rmtree)
    result = loader.delete("alpha")
    assert not result.valid
    assert result.issues[0].code == "skill_delete_error"
    assert (loader.root / "alpha" / "SKILL.md").is_file()
