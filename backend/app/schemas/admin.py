"""管理员中心出入参。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class AdminUserOut(BaseModel):
    """用户管理列表项；不包含 password_hash。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    is_admin: bool
    is_active: bool
    created_at: datetime


class AdminUserListOut(BaseModel):
    items: list[AdminUserOut]
    total: int
    page: int
    page_size: int
    summary: dict[str, int]


class AdminFlagUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_admin: bool = Field(description="true=授予管理员，false=撤销管理员")


class AdminDeleteOut(BaseModel):
    id: int
    username: str
    is_active: bool


class AdminRestoreOut(BaseModel):
    """恢复停用用户的结果。"""

    id: int
    username: str
    is_active: bool
    is_admin: bool


class AdminPermanentDeleteOut(BaseModel):
    """永久删除任务受理结果；成功提交后返回任务状态快照。"""

    task_id: int
    user_id: int
    username: str
    status: str
    stage: str
    attempts: int


class DeletionPreviewCounts(BaseModel):
    """删除影响各项数量；无法可靠统计时为 None（未知），绝不伪造 0。"""

    documents: int
    conversations: int
    agent_requests: int
    thread_execution: int
    checkpoints: int | None
    vectors: int | None
    files: int | None
    redis_keys: int | None


class DeletionPreviewOut(BaseModel):
    user_id: int
    username: str
    is_active: bool
    is_admin: bool
    counts: DeletionPreviewCounts
    has_pending_task: bool
