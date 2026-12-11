"""管理员最后一个账号保护的 MySQL 并发验证。

🔴 只允许在名字包含 `test` 的隔离数据库运行：
       ADMIN_CONCURRENCY_TEST=1 DB_DATABASE=<..._test> pytest ...
   未设置环境变量时跳过，避免误连真实业务库。
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, text

from app.db.session import AsyncSessionLocal, engine
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.services.admin_service import AdminOperationError, AdminService

pytestmark = pytest.mark.integration

if os.getenv("ADMIN_CONCURRENCY_TEST") != "1":
    pytest.skip("未设置 ADMIN_CONCURRENCY_TEST=1", allow_module_level=True)


async def _assert_isolated_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


async def _reset_admin_flags() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("UPDATE users SET is_admin = 0"))
        await session.commit()


async def _create_user(username: str, *, is_admin: bool) -> int:
    async with AsyncSessionLocal() as session:
        user = User(
            username=username,
            password_hash="integration-test-not-a-real-hash",
            is_admin=is_admin,
            is_active=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _revoke(actor_id: int, target_id: int) -> None:
    async with AsyncSessionLocal() as session:
        actor = await session.get(User, actor_id)
        service = AdminService(UserRepository(session))
        await service.set_admin(actor, target_id, False)


async def _delete(actor_id: int, target_id: int) -> None:
    async with AsyncSessionLocal() as session:
        actor = await session.get(User, actor_id)
        service = AdminService(UserRepository(session))
        await service.delete_user(actor, target_id)


async def _count_active_admins() -> int:
    async with AsyncSessionLocal() as session:
        return await UserRepository(session).count_active_admins()


async def _cleanup(prefix: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(User).where(User.username.like(f"{prefix}%")))
        await session.commit()


async def _scenario(kind: str) -> None:
    await engine.dispose()
    try:
        await _assert_isolated_db()
        for _ in range(3):
            prefix = f"admin_conc_{kind}_{uuid4().hex[:8]}_"
            await _reset_admin_flags()
            a = await _create_user(prefix + "a", is_admin=True)
            b = await _create_user(prefix + "b", is_admin=True)

            operation = _revoke if kind == "revoke" else _delete
            results = await asyncio.gather(
                operation(a, b), operation(b, a), return_exceptions=True)
            successes = [r for r in results if not isinstance(r, Exception)]
            conflicts = [
                r for r in results
                if isinstance(r, AdminOperationError) and r.status_code == 409
            ]
            assert len(successes) == 1, results
            assert len(conflicts) == 1, results
            assert await _count_active_admins() >= 1

            await _cleanup(prefix)
    finally:
        await engine.dispose()


def test_two_admins_revoke_each_other_never_leaves_zero() -> None:
    asyncio.run(_scenario("revoke"))


def test_two_admins_delete_each_other_never_leaves_zero() -> None:
    asyncio.run(_scenario("delete"))


async def _deletion_scenario() -> None:
    await engine.dispose()
    try:
        await _assert_isolated_db()
        from fastapi import HTTPException
        from fastapi.security import HTTPAuthorizationCredentials
        from app.api.dependencies import get_current_user
        from app.core.security import create_access_token, hash_password
        from app.models.conversation import Conversation
        from app.models.document import Document
        from app.services.auth_service import AuthService

        prefix = f"admin_conc_deletejwt_{uuid4().hex[:8]}_"
        async with AsyncSessionLocal() as session:
            admin = User(username=prefix + "admin", password_hash=hash_password("Passw0rd!2026"),
                         is_admin=True, is_active=True)
            normal = User(username=prefix + "user", password_hash=hash_password("Passw0rd!2026"),
                          is_admin=False, is_active=True)
            session.add_all([admin, normal])
            await session.commit()
            await session.refresh(admin)
            await session.refresh(normal)
            conversation = Conversation(user_id=normal.id, thread_id=prefix + "thread")
            document = Document(user_id=normal.id, title="保留数据", content="历史内容")
            session.add_all([conversation, document])
            await session.commit()
            normal_id, admin_id = normal.id, admin.id
            token = create_access_token(normal_id)

        # 删除前：登录与 JWT 都可用
        async with AsyncSessionLocal() as session:
            assert await AuthService(UserRepository(session)).login(
                type("P", (), {"username": normal.username, "password": "Passw0rd!2026"})()
            ) is not None
            actor = await session.get(User, admin_id)
            await AdminService(UserRepository(session)).delete_user(actor, normal_id)

        # 删除后：记录仍在，但登录/JWT 都被拒绝
        async with AsyncSessionLocal() as session:
            stored = await session.get(User, normal_id)
            assert stored is not None and stored.is_active is False
            assert await session.get(Conversation, conversation.id) is not None
            assert await session.get(Document, document.id) is not None
            assert await AuthService(UserRepository(session)).login(
                type("P", (), {"username": normal.username, "password": "Passw0rd!2026"})()
            ) is None
            credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            try:
                await get_current_user(credentials, UserRepository(session))
            except HTTPException as exc:
                assert exc.status_code == 401
            else:
                raise AssertionError("旧 JWT 在用户停用后仍然可用")

        await _cleanup(prefix)
    finally:
        await engine.dispose()


def test_deletion_keeps_history_and_invalidates_login_and_jwt() -> None:
    asyncio.run(_deletion_scenario())
