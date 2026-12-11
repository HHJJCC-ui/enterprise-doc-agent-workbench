"""Skill 管理接口测试。

🔴 用**真实文件系统**（pytest tmp_path 建真目录真 SKILL.md），
   走真实的 SkillLoader + extensions 校验 + serializers 投影，
   只把"技能根目录在哪"通过环境变量指过去。
   这样验证的是"接口读的是真实文件"，不是"接口读的是我喂给它的假数据"。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.api.dependencies import get_current_user
from app.main import app
from app.mcp.bootstrap import SKILL_ROOT_ENV


class _FakeUser:
    id = 7


def _write_skill(root: Path, name: str, body: str = "步骤一：先看评测集。", **fields) -> None:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    meta = {"name": name, "description": f"{name} 的描述"}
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


def _get(path: str) -> tuple[int, dict]:
    """真的打一次路由（ASGITransport 不触发 lifespan，不需要 checkpointer）。"""
    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(path)
            return response.status_code, response.json()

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
# 列表
# --------------------------------------------------------------------------

def test_list_returns_real_skills(skill_root):
    _write_skill(skill_root, "rag-evaluation", description="RAG 评测", scenarios=["回归"])
    _write_skill(skill_root, "document-ingest", description="入库排查")

    code, body = _get("/api/v1/skills")
    assert code == 200
    names = [item["name"] for item in body["items"]]
    assert names == ["document-ingest", "rag-evaluation"]      # 稳定排序
    first = body["items"][1]
    assert first["status"] == "available"
    assert first["description"] == "RAG 评测"
    assert first["scenarios"] == ["回归"]
    # 来源是相对路径
    assert first["source"] == "skills/rag-evaluation/SKILL.md"


def test_counts_are_computed_from_items(skill_root):
    _write_skill(skill_root, "alpha")
    _write_skill(skill_root, "beta")
    # 一个坏掉的：缺 frontmatter
    broken = skill_root / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("# 没有 frontmatter\n", encoding="utf-8")

    code, body = _get("/api/v1/skills")
    assert code == 200
    assert body["total"] == 3
    assert body["available"] == 2
    assert body["unavailable"] == 1
    # 数字必须与 items 自洽
    assert body["total"] == len(body["items"])
    assert body["available"] + body["unavailable"] == body["total"]


def test_broken_skill_is_not_hidden(skill_root):
    broken = skill_root / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("# 没有 frontmatter\n", encoding="utf-8")

    code, body = _get("/api/v1/skills")
    assert code == 200
    item = body["items"][0]
    assert item["name"] == "broken"
    assert item["status"] == "invalid"
    assert "frontmatter" in (item["reason"] or "")


def test_missing_skill_file_is_unavailable(skill_root):
    (skill_root / "empty-dir").mkdir()
    code, body = _get("/api/v1/skills")
    assert code == 200
    assert body["items"][0]["status"] == "unavailable"


def test_empty_directory_returns_empty_list_not_404(skill_root):
    code, body = _get("/api/v1/skills")
    assert code == 200
    assert body["items"] == []
    assert body["total"] == 0
    assert body["available"] == 0


def test_missing_root_returns_503(skill_root, monkeypatch):
    monkeypatch.setenv(SKILL_ROOT_ENV, str(skill_root / "does-not-exist"))
    code, body = _get("/api/v1/skills")
    assert code == 503
    assert "技能目录不存在" in body["detail"]


def test_response_has_no_absolute_path(skill_root):
    _write_skill(skill_root, "alpha")
    code, body = _get("/api/v1/skills")
    assert code == 200
    dumped = json.dumps(body, ensure_ascii=False)
    # tmp_path 是绝对路径，不能出现在响应里
    assert str(skill_root).replace("\\", "\\\\") not in dumped
    assert "C:\\" not in dumped and "D:\\" not in dumped


def test_response_has_no_internal_fields(skill_root):
    _write_skill(skill_root, "alpha")
    code, body = _get("/api/v1/skills")
    item = body["items"][0]
    # 白名单：只允许这几个键
    assert set(item) == {
        "name", "description", "status", "scenarios",
        "source", "updated_at", "reason",
    }


# --------------------------------------------------------------------------
# 详情 / 正文
# --------------------------------------------------------------------------

def test_content_endpoint_returns_body(skill_root):
    _write_skill(skill_root, "alpha", body="ALPHA-BODY")
    code, body = _get("/api/v1/skills/alpha/content")
    assert code == 200
    assert body["name"] == "alpha"
    assert "ALPHA-BODY" in body["content"]


def test_detail_endpoint_merges_summary_and_content(skill_root):
    _write_skill(skill_root, "alpha", body="ALPHA-BODY")
    code, body = _get("/api/v1/skills/alpha")
    assert code == 200
    assert body["status"] == "available"
    assert "ALPHA-BODY" in body["content"]


def test_unknown_skill_returns_404(skill_root):
    code, _ = _get("/api/v1/skills/ghost/content")
    assert code == 404


def test_traversal_name_is_rejected(skill_root):
    _write_skill(skill_root, "alpha")
    # 路径穿越的名字必须被名称校验拦掉，而不是去读文件
    code, body = _get("/api/v1/skills/..%2F..%2Fetc%2Fpasswd/content")
    assert code == 404


# --------------------------------------------------------------------------
# 认证
# --------------------------------------------------------------------------

def test_requires_authentication(skill_root):
    _write_skill(skill_root, "alpha")

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/v1/skills")

    response = asyncio.run(scenario())
    assert response.status_code == 401
