"""管理员中心：用户列表、授予/撤销管理员、逻辑删除用户。

所有接口依赖数据库 `users.is_admin`，不再读取环境变量白名单。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dependencies import AdminUser, get_admin_service
from app.schemas.admin import (
    AdminDeleteOut,
    AdminFlagUpdate,
    AdminPermanentDeleteOut,
    AdminRestoreOut,
    AdminUserListOut,
    AdminUserOut,
    DeletionPreviewOut,
)
from app.services.admin_service import AdminOperationError, AdminService

router = APIRouter(prefix="/admin", tags=["Admin"])


def _raise(exc: AdminOperationError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/users", response_model=AdminUserListOut, summary="用户管理列表")
async def list_users(
    current_user: AdminUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: AdminService = Depends(get_admin_service),
) -> AdminUserListOut:
    users, total, summary = await service.list_users(page, page_size)
    return AdminUserListOut(
        items=[AdminUserOut.model_validate(user) for user in users],
        total=total,
        page=page,
        page_size=page_size,
        summary=summary,
    )


@router.patch(
    "/users/{user_id}/admin",
    response_model=AdminUserOut,
    summary="授予或撤销管理员权限",
)
async def set_admin(
    user_id: int,
    payload: AdminFlagUpdate,
    current_user: AdminUser,
    service: AdminService = Depends(get_admin_service),
) -> AdminUserOut:
    try:
        user = await service.set_admin(current_user, user_id, payload.is_admin)
    except AdminOperationError as exc:
        _raise(exc)
    return AdminUserOut.model_validate(user)


@router.delete(
    "/users/{user_id}",
    response_model=AdminDeleteOut,
    summary="停用用户（原逻辑删除，历史数据保留，可恢复）",
)
async def delete_user(
    user_id: int,
    current_user: AdminUser,
    service: AdminService = Depends(get_admin_service),
) -> AdminDeleteOut:
    try:
        user = await service.delete_user(current_user, user_id)
    except AdminOperationError as exc:
        _raise(exc)
    return AdminDeleteOut(id=user.id, username=user.username, is_active=user.is_active)


@router.post(
    "/users/{user_id}/restore",
    response_model=AdminRestoreOut,
    summary="恢复已停用用户",
)
async def restore_user(
    user_id: int,
    current_user: AdminUser,
    service: AdminService = Depends(get_admin_service),
) -> AdminRestoreOut:
    try:
        user = await service.restore_user(current_user, user_id)
    except AdminOperationError as exc:
        _raise(exc)
    return AdminRestoreOut(
        id=user.id, username=user.username,
        is_active=user.is_active, is_admin=user.is_admin,
    )


@router.get(
    "/users/{user_id}/deletion-preview",
    response_model=DeletionPreviewOut,
    summary="永久删除影响预览（只读）",
)
async def deletion_preview(
    user_id: int,
    current_user: AdminUser,
    service: AdminService = Depends(get_admin_service),
) -> DeletionPreviewOut:
    try:
        data = await service.deletion_preview(user_id)
    except AdminOperationError as exc:
        _raise(exc)
    return DeletionPreviewOut(**data)


@router.delete(
    "/users/{user_id}/permanent",
    response_model=AdminPermanentDeleteOut,
    summary="永久删除用户及专属数据（不可恢复）",
)
async def permanent_delete_user(
    user_id: int,
    current_user: AdminUser,
    service: AdminService = Depends(get_admin_service),
) -> AdminPermanentDeleteOut:
    try:
        task = await service.permanent_delete_user(current_user, user_id)
    except AdminOperationError as exc:
        _raise(exc)
    return AdminPermanentDeleteOut(
        task_id=task.id, user_id=task.user_id, username=task.username,
        status=task.status, stage=task.stage, attempts=task.attempts,
    )
