"""Skill 管理接口。

职责边界
--------
    读：`GET /skills`、`GET /skills/{name}`、`GET /skills/{name}/content`
    写：`POST /skills`（上传 SKILL.md）、`DELETE /skills/{name}`

    🔴 写入与删除都走 `SkillLoader.save_new` / `delete`，路由层只做
       HTTP 语义（状态码、文件大小、multipart）与错误映射，不自己拼路径。

🔴 全部复用现有实现，不重写一套解析器：
    - 发现与解析：`app/skill_loader.SkillLoader`
    - 名称/元数据校验：`app.extensions.skills`（由 loader 内部调用）
    - 对外投影与脱敏：`app.extensions.serializers.skill_to_public`

🔴 三种"没有数据"必须区分清楚：
    1. 技能目录不存在        -> 503（配置问题，不是"没有 Skill"）
    2. 目录存在但一个都没有  -> 200 + items=[]（真的没有）
    3. 目录里有但全部非法    -> 200 + 每条带 invalid/unavailable 与原因（不隐藏）

🔴 安全：响应里不出现服务器绝对路径。
    `skill_to_public` 会把绝对路径的 source 置 None；loader 本身给的是相对路径。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Response, UploadFile, status

from app.api.dependencies import AdminUser, CurrentUser
from app.extensions.enums import SkillStatus
from app.extensions.models import SkillMetadata
from app.extensions.serializers import skill_to_public
from app.schemas.skills import (
    SkillContentOut,
    SkillDetailOut,
    SkillListOut,
    SkillSummaryOut,
)
# 🔴 Skill 路由只依赖 Skill 域自己的 provider，不再经过 app.mcp.bootstrap：
#    Skills API 与 MCP 的 HTTP/STDIO 初始化没有任何关系。
from app.skill_loader import (
    DEFAULT_MAX_BYTES,
    SKILL_FILENAME,
    SkillLoader,
    get_skill_loader,
)

router = APIRouter(prefix="/skills", tags=["Skills"])

# 这些错误码表示"文件读不到/目录不可用"，其余一律视为"内容不合法"。
# 区分它们是为了让前端把"被禁用"和"格式坏了"显示成不同状态。
_UNAVAILABLE_CODES = frozenset({"skill_file_missing", "read_error", "path_error"})

# 上传文件名必须是它（大小写不敏感）；磁盘上一律写成 SKILL.md。
_UPLOAD_FILENAME = SKILL_FILENAME.lower()


def _status_for(code: str) -> SkillStatus:
    return SkillStatus.UNAVAILABLE if code in _UNAVAILABLE_CODES else SkillStatus.INVALID


def _require_loader() -> SkillLoader:
    """拿到 loader，并确认技能根目录真的存在。

    🔴 目录不存在返回 503 而不是 200+空列表：
       "没有配置技能目录"和"配置了但里面没有 Skill"是两件完全不同的事，
       前者要人去改配置，后者只需要去建技能。混成空列表会让人一直查不出原因。
    """
    loader = get_skill_loader()
    if not loader.root.is_dir():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="技能目录不存在，请检查 SKILL_ROOT 配置（默认应为 backend/data/skills）",
        )
    return loader


@router.get("", response_model=SkillListOut, summary="Skill 列表")
async def list_skills(current_user: CurrentUser):
    """列出技能根目录下的全部 Skill（含加载失败的）。"""
    loader = _require_loader()
    result = loader.discover()

    items: list[dict] = []

    # 1) 加载成功的
    for loaded in result.skills:
        items.append(skill_to_public(loaded.metadata))

    # 2) 加载失败的：**不隐藏**，带上状态与原因让前端能显示"这个坏了"
    for error in result.errors:
        # root_missing 是整体问题，上面已经用 503 拦掉了，不会走到这里
        if error.code == "root_missing":
            continue
        items.append(skill_to_public(SkillMetadata(
            name=error.name or "(未命名)",
            status=_status_for(error.code),
            reason=error.message,
        )))

    # 稳定排序，避免文件系统遍历顺序导致前端列表跳动
    items.sort(key=lambda item: item["name"])

    total = len(items)
    available = sum(1 for item in items if item["status"] == SkillStatus.AVAILABLE.value)
    return SkillListOut(
        items=[SkillSummaryOut(**item) for item in items],
        total=total,
        available=available,
        unavailable=total - available,
    )


@router.post(
    "",
    response_model=SkillDetailOut,
    status_code=status.HTTP_201_CREATED,
    summary="上传并创建 Skill",
)
async def create_skill(
    current_user: AdminUser,
    file: UploadFile = File(..., description="SKILL.md 文件"),
):
    """上传一份 SKILL.md，由后端校验后写入技能根目录。

    执行顺序（任何一步失败都不落盘）：
        文件名 -> 大小 -> UTF-8 解码 -> frontmatter/名称/元数据 -> 落盘 -> 回读验证

    🔴 上传成功 ≠ 校验通过：只有 `SkillLoader.save_new` 回读成功才返回 201，
       它同时会把失败建好的目录清掉，不会在列表里留下半个 Skill。
    """
    loader = _require_loader()

    filename = Path(file.filename or "").name
    if not filename or filename.lower() != _UPLOAD_FILENAME:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"只接受文件名为 {SKILL_FILENAME} 的 Markdown 文件（当前：{filename or '未提供'}）",
        )

    # file.size 是 multipart 解析时记录的字节数；没有就靠读取上限兜底
    size = getattr(file, "size", None)
    if isinstance(size, int) and size > DEFAULT_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"SKILL.md 超过 {DEFAULT_MAX_BYTES} 字节上限",
        )

    raw = await file.read(DEFAULT_MAX_BYTES + 1)
    if len(raw) > DEFAULT_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"SKILL.md 超过 {DEFAULT_MAX_BYTES} 字节上限",
        )

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="SKILL.md 必须是 UTF-8 编码的文本文件",
        )

    result = loader.save_new(text)
    if not result.valid:
        issue = result.issues[0]
        code = (
            status.HTTP_409_CONFLICT
            if issue.code == "skill_exists"
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(status_code=code, detail=issue.message)

    assert result.value is not None
    summary = skill_to_public(result.value.metadata)
    return SkillDetailOut(**summary, content=result.value.content)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT, summary="删除 Skill")
async def delete_skill(name: str, current_user: AdminUser):
    """删除一个 Skill 目录。

    🔴 删除失败不会假装成功：404 / 409 / 500 都带明确原因。
    🔴 正在被 Agent 使用的 Skill：Agent 每轮都重新 `load_one`，没有长期句柄；
       删除后本轮会降级成"该 Skill 不可用"提示，不会打断正在生成的回答。
    """
    loader = _require_loader()
    result = loader.delete(name)
    if not result.valid:
        issue = result.issues[0]
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
        if issue.code == "skill_not_found":
            code = status.HTTP_404_NOT_FOUND
        elif issue.code == "skill_delete_error":
            code = status.HTTP_500_INTERNAL_SERVER_ERROR
        elif issue.code in {"skill_symlink", "path_escape", "root_missing"}:
            code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=code, detail=issue.message)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{name}", response_model=SkillDetailOut, summary="Skill 详情")
async def get_skill(name: str, current_user: CurrentUser):
    """按名称取单个 Skill（摘要 + 正文）。"""
    loader = _require_loader()
    result = loader.load_one(name)
    if not result.valid:
        issue = result.issues[0]
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=issue.message,
        )

    assert result.value is not None
    summary = skill_to_public(result.value.metadata)
    return SkillDetailOut(**summary, content=result.value.content)


@router.get("/{name}/content", response_model=SkillContentOut, summary="Skill 正文")
async def get_skill_content(name: str, current_user: CurrentUser):
    """只取正文（列表不返回正文，避免几十个 Skill 一次拉几百 KB）。"""
    loader = _require_loader()
    result = loader.load_one(name)
    if not result.valid:
        issue = result.issues[0]
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=issue.message,
        )

    assert result.value is not None
    return SkillContentOut(
        name=result.value.metadata.name,
        content=result.value.content,
    )
