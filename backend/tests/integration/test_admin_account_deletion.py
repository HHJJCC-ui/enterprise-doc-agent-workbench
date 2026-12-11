"""管理员永久删除的 MySQL 集成验证（隔离测试库）—— HIGH-4 真实 Service 版。

🔴 与旧版的本质区别：本模块调用**真实的 AccountDeletionService 完整流程**
   （start → quiesce → run_purge），使用真实的 UserRepository /
   UserDeletionRepository / AccountDataRepository 与真实 MySQL 行锁、
   user_deletions.active_lock 生成列唯一约束。
   外部存储清理器使用显式标识的 FakeCleaner（仅 checkpoint 阶段为真实实现），
   绝不触碰真实 Milvus / Redis / 上传文件。

🔴 只允许在名字包含 `test` 的隔离数据库运行，且必须显式设置：
       ADMIN_DELETION_TEST=1 DB_DATABASE=ai_project_del_test pytest ...
   未设置时整模块跳过，绝不触碰真实业务库 ai_project。
   测试库需先执行迁移：DB_DATABASE=ai_project_del_test alembic upgrade head

权限（401/403/404/409）测试通过 ASGITransport **真实调用 HTTP 路由**，
使用真实 JWT 认证链（get_current_user 真实查库），不 mock 依赖。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, text

from app.db.session import AsyncSessionLocal, engine
from app.models.user import User
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.repositories.user_repository import UserRepository
from app.services import deletion_fence, write_gate
from app.services.account_deletion_service import (
    REDIS_SKIPPED_UNKNOWN,
    AccountDeletionService,
    DefaultExternalCleaner,
)
from app.services.admin_service import AdminOperationError, AdminService
from app.services.deletion_fence import DeletionFencedError

pytestmark = pytest.mark.integration

if os.getenv("ADMIN_DELETION_TEST") != "1":
    pytest.skip("未设置 ADMIN_DELETION_TEST=1", allow_module_level=True)


# ---------------------------------------------------------------------------
# 外部清理器：🔴 显式标识的 Fake（仅 checkpoint 为真实实现）
# ---------------------------------------------------------------------------

class IntegrationFakeCleaner(DefaultExternalCleaner):
    """🔴 这是 Fake：Milvus / 文件 / Redis 三个外部通道被替换为记录调用，
    不访问真实 Milvus Lite .db、不上传目录、不连 Redis。
    checkpoint 清理继承真实实现（作用于隔离测试库的 checkpoint* 表），
    用于验证「只删目标 thread_id」的真实 SQL 行为。"""

    def __init__(self):
        self.calls: list = []

    async def delete_vectors(self, document_ids):
        self.calls.append(f"fake-vectors:{document_ids}")

    async def delete_vectors_for_user(self, document_ids, *, user_id):
        """严格协议替身：逐篇 + owner 限定 + 残留复核（恒为 0）。"""
        cleaned = []
        for document_id in document_ids:
            self.calls.append(f"fake-vectors:{[int(document_id)]}")
            self.calls.append(f"fake-owner:{int(user_id)}")
            cleaned.append(int(document_id))
        return {"cleaned": cleaned, "residual": 0}

    async def delete_files(self, user_id, storage_paths):
        self.calls.append(f"fake-files:{user_id}:{storage_paths}")

    async def delete_redis_keys(self, user_id):
        self.calls.append(f"fake-redis:{user_id}")
        return REDIS_SKIPPED_UNKNOWN  # 测试环境 Redis 未启用：UNKNOWN


def _make_deletion_service(session) -> tuple[AdminService, IntegrationFakeCleaner]:
    """按 dependencies.get_admin_service 的真实装配方式构造完整服务链。"""
    user_repo = UserRepository(session)
    deletion_repo = UserDeletionRepository(session)
    from app.repositories.account_data_repository import AccountDataRepository
    data_repo = AccountDataRepository(session)
    cleaner = IntegrationFakeCleaner()
    deletion_service = AccountDeletionService(user_repo, deletion_repo, data_repo, cleaner)
    return AdminService(user_repo, deletion_service=deletion_service,
                        deletion_repo=deletion_repo), cleaner


# ---------------------------------------------------------------------------
# 环境与数据工具
# ---------------------------------------------------------------------------

async def _assert_isolated_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


async def _create_user(session, username, *, is_admin=False, is_active=True) -> User:
    user = User(
        username=username, password_hash="integration-not-a-real-hash",
        is_admin=is_admin, is_active=is_active,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _cleanup(prefix: str) -> None:
    """清理隔离数据：业务行随 users 级联；user_deletions 无 FK 需单独删。"""
    async with AsyncSessionLocal() as session:
        ids = (await session.execute(
            text("SELECT id FROM users WHERE username LIKE :p"),
            {"p": f"{prefix}%"},
        )).scalars().all()
        await session.execute(text(
            "DELETE FROM user_deletions WHERE username LIKE :p"), {"p": f"{prefix}%"})
        await session.execute(delete(User).where(User.username.like(f"{prefix}%")))
        await session.commit()
        return set(ids)


async def _reset_admin_flags() -> None:
    """全局管理员标志重置（专用测试库，沿用 test_admin_concurrency.py 模式）。

    管理员保护按“全库有效管理员数”判断（生产语义正确），
    因此依赖该判断的测试需要先把测试库恢复到已知状态。
    """
    async with AsyncSessionLocal() as session:
        await session.execute(text("UPDATE users SET is_admin = 0"))
        await session.commit()


async def _ensure_checkpoint_tables() -> None:
    """用官方 saver.setup() 幂等创建 checkpoint* 表。

    Alembic 迁移刻意排除 checkpoint 表（由第三方 checkpointer 管理，
    生产环境在应用 lifespan 里 setup）。依赖 checkpoint 阶段的集成测试
    必须先保证表存在，否则真实 checkpoint 清理会因缺表失败。
    """
    from app.db.checkpointer import setup_checkpoint_tables
    await setup_checkpoint_tables()


async def _count_prefix_active_admins(prefix: str) -> int:
    """统计指定前缀测试用户中的有效管理员数（隔离断言，不受遗留数据影响）。"""
    async with AsyncSessionLocal() as session:
        return int(await session.scalar(text(
            "SELECT COUNT(*) FROM users "
            "WHERE username LIKE :p AND is_admin = 1 AND is_active = 1"),
            {"p": f"{prefix}%"},
        ) or 0)


def _run(coro):
    return asyncio.run(coro)


async def _count_rows(user_id: int) -> dict[str, int]:
    from app.models.agent_request import AgentRequest
    from app.models.conversation import Conversation
    from app.models.document import Document
    from app.models.thread_execution import ThreadExecution
    from sqlalchemy import func, select
    async with AsyncSessionLocal() as s:
        out = {}
        for model in (Document, Conversation, AgentRequest, ThreadExecution):
            out[model.__tablename__] = int(await s.scalar(
                select(func.count()).select_from(model).where(model.user_id == user_id)
            ) or 0)
        return out


async def _get_task(user_id: int):
    async with AsyncSessionLocal() as s:
        repo = UserDeletionRepository(s)
        from app.models.user_deletion import UserDeletion
        rows = (await s.execute(
            text("SELECT id, status, stage, attempts, last_error, owner_token, payload "
                 "FROM user_deletions WHERE user_id = :u ORDER BY id DESC LIMIT 1"),
            {"u": user_id},
        )).fetchone()
        return rows


# ---------------------------------------------------------------------------
# 场景 1：正常用户永久删除完整流程
# ---------------------------------------------------------------------------

def test_01_normal_user_full_deletion():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del01_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, cleaner = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert task.stage == "done"
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None  # 用户行已物理删除
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


def uuid4_prefix() -> str:
    return uuid.uuid4().hex[:8]


# ---------------------------------------------------------------------------
# 场景 2：最后一个有效管理员受到保护（精确判断）
# ---------------------------------------------------------------------------

def test_02_last_active_admin_protected():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            await _reset_admin_flags()  # 全库恢复到无管理员状态（专用测试库）
            prefix = f"del02_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                # 系统只有 target 一个有效管理员；actor 为**已停用**管理员。
                # 第四阶段：actor 复核先于管理员数量检查 —— 停用账号不能作为
                # 永久删除执行者（403），因此最后管理员在结构上不可能被删除。
                target = await _create_user(s, prefix + "sole", is_admin=True)
                actor = await _create_user(s, prefix + "actor",
                                           is_admin=True, is_active=False)
            async with AsyncSessionLocal() as s:
                actor_obj = await s.get(User, actor.id)
                service, cleaner = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as e:
                    await service.permanent_delete_user(actor_obj, target.id)
                assert e.value.status_code == 403
                assert "停用" in e.value.detail
            async with AsyncSessionLocal() as s:
                assert await s.get(User, target.id) is not None  # 未被删除
                assert target.is_active  # 未被停用
            assert await _count_prefix_active_admins(prefix) >= 1
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 3：两个管理员并发永久删除对方
# ---------------------------------------------------------------------------

def test_03_two_admins_concurrent_permanent_delete():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            await _reset_admin_flags()
            for round_no in range(3):
                prefix = f"del03_{uuid4_prefix()}_"
                async with AsyncSessionLocal() as s:
                    a = await _create_user(s, prefix + "a", is_admin=True)
                    b = await _create_user(s, prefix + "b", is_admin=True)

                async def delete_one(actor_id, target_id):
                    async with AsyncSessionLocal() as s:
                        actor = await s.get(User, actor_id)
                        service, _ = _make_deletion_service(s)
                        return await service.permanent_delete_user(actor, target_id)

                results = await asyncio.gather(
                    delete_one(a.id, b.id), delete_one(b.id, a.id),
                    return_exceptions=True,
                )
                successes = [r for r in results if not isinstance(r, BaseException)]
                # 第四阶段：并发互删时，失败方可能是「目标已删除 → 409」，
                # 也可能是「执行者自身已被删除/撤权 → 403」。二者都必须被拒绝，
                # 但绝不允许两个都成功。
                rejected = [r for r in results
                            if isinstance(r, AdminOperationError)
                            and r.status_code in (403, 409)]
                assert len(successes) == 1, (round_no, results)
                assert len(rejected) == 1, (round_no, results)
                # 恰有一个用户行被物理删除
                async with AsyncSessionLocal() as s:
                    left = (await s.execute(
                        text("SELECT COUNT(*) FROM users WHERE username LIKE :p"),
                        {"p": f"{prefix}%"},
                    )).scalar()
                    assert left == 1, left
                assert await _count_prefix_active_admins(prefix) >= 1  # 场景 13
                await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 4：删除已停用管理员的正确行为（不得误拒绝）
# ---------------------------------------------------------------------------

def test_04_delete_inactive_admin_allowed():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del04_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "active", is_admin=True)
                old_admin = await _create_user(s, prefix + "old",
                                               is_admin=True, is_active=False)
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, old_admin.id)
            assert task.status == "completed"
            async with AsyncSessionLocal() as s:
                assert await s.get(User, old_admin.id) is None
            assert await _count_prefix_active_admins(prefix) == 1  # 剩余 active 管理员
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 5：外部清理失败后重试（Fake 失败注入，明确标识）
# ---------------------------------------------------------------------------

def test_05_external_failure_then_retry():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            prefix = f"del05_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                from app.models.conversation import Conversation
                from app.models.document import Document
                s.add(Conversation(user_id=victim.id,
                                   thread_id=f"u{victim.id}:t{uuid4_prefix()}"))
                # 🔴 严格协议下向量清理是**逐篇**的：必须真的有一篇文档，
                #    milvus 通道的失败注入才会被触发（没有文档时无可清理对象）。
                s.add(Document(user_id=victim.id, title="del05-doc",
                               content="正文", status="ready"))
                await s.commit()

            # 第一次：失败注入清理器（显式标识 Fake，仅 milvus 通道失败）
            class FailingCleaner(IntegrationFakeCleaner):
                async def delete_vectors_for_user(self, document_ids, *, user_id):
                    self.calls.append("fake-vectors-fail")
                    raise RuntimeError("fake milvus failure (injected)")

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                # 🔴 注入点必须是编排服务的 cleaner（AdminService 只是薄委托层）
                service.deletion_service.cleaner = FailingCleaner()
                with pytest.raises(AdminOperationError) as e:
                    await service.permanent_delete_user(actor, victim.id)
                assert e.value.status_code == 500
                assert "可重试" in e.value.detail

            # 失败留痕 + MySQL 数据未删
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is not None
                task_row = (await s.execute(
                    text("SELECT status, stage, last_error, owner_token FROM user_deletions "
                         "WHERE user_id = :u"), {"u": victim.id})).fetchone()
                assert task_row[0] == "failed"
                assert "milvus" in task_row[2]
                assert task_row[3] is None  # owner_token 已释放，允许重试

            # 第二次：清理器恢复，重试成功完成
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, cleaner = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert task.attempts >= 2
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 6：删除过程中恢复账号被拒绝（CRITICAL-2）
# ---------------------------------------------------------------------------

def test_06_restore_rejected_during_deletion():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del06_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            # start() 之后任务进入 in_progress：用户停用 + 任务存在
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                _, task, _token = await service.deletion_service.start(actor, victim.id)
                assert task.status == "in_progress"

            # 此时恢复账号必须 409
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as e:
                    await service.restore_user(actor, victim.id)
                assert e.value.status_code == 409
            async with AsyncSessionLocal() as s:
                stored = await s.get(User, victim.id)
                assert stored.is_active is False  # 未被恢复

            # 授予管理员 / 停用同样被拒
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as e:
                    await service.set_admin(actor, victim.id, True)
                assert e.value.status_code == 409
                with pytest.raises(AdminOperationError) as e:
                    await service.delete_user(actor, victim.id)
                assert e.value.status_code == 409

            # 完成删除后，恢复账号返回 404（用户行已物理删除）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
                assert task.status == "completed"
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as e:
                    await service.restore_user(actor, victim.id)
                assert e.value.status_code == 404
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 7：两个管理员同时点击删除同一目标（防重）
# ---------------------------------------------------------------------------

def test_07_concurrent_duplicate_delete_reuses_task():
    """缺口六修复：三轮请求全部真实执行，每轮独立 prefix 并断言任务数与终态。"""
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            await _ensure_checkpoint_tables()
            executed_prefixes: set[str] = set()
            for round_no in range(3):
                prefix = f"del07_{uuid4_prefix()}_"
                executed_prefixes.add(prefix)
                async with AsyncSessionLocal() as s:
                    a = await _create_user(s, prefix + "a", is_admin=True)
                    b = await _create_user(s, prefix + "b", is_admin=True)
                    victim = await _create_user(s, prefix + "victim")

                    async def delete_victim(actor_id):
                        async with AsyncSessionLocal() as s:
                            actor = await s.get(User, actor_id)
                            service, _ = _make_deletion_service(s)
                            return await service.permanent_delete_user(actor, victim.id)

                    results = await asyncio.gather(
                        delete_victim(a.id), delete_victim(b.id),
                        return_exceptions=True,
                    )
                successes = [r for r in results if not isinstance(r, BaseException)]
                others = [r for r in results if isinstance(r, BaseException)]
                assert len(successes) == 1, (round_no, results)
                # 另一个请求要么复用后完成、要么因任务终态 / 用户已删而业务报错，
                # 但绝不能产生第二个任务或重复清理。
                async with AsyncSessionLocal() as s:
                    task_rows = (await s.execute(
                        text("SELECT id, status FROM user_deletions WHERE user_id = :u"),
                        {"u": victim.id},
                    )).fetchall()
                assert len(task_rows) == 1, (round_no, task_rows)   # 只有一个任务
                assert task_rows[0][1] == "completed", (round_no, task_rows)
                async with AsyncSessionLocal() as s:
                    assert await s.get(User, victim.id) is None
                await _cleanup(prefix)
            # 三轮均真实执行（每轮 prefix 唯一），不是只跑一轮。
            assert len(executed_prefixes) == 3
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8：删除期间真实业务写路径被拒绝（缺口六：不得只测 fence 函数）
# ---------------------------------------------------------------------------

def test_08_business_writes_rejected_during_deletion(tmp_path, monkeypatch):
    """删除开始后，逐条调用**真实 Service / 路由**验证写入被拒绝。

    覆盖审计要求的路径：
      ① 文档上传（落盘 + 建行）  ② 创建 Conversation
      ③ Agent 请求               ④ SSE 生成器
      ⑤ Ingest / Milvus 写入前的许可
    外部边界只替换：上传目录 → tmp_path；Milvus 写入函数 → 记录器（绝不真实写）。
    """
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del08_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                from app.models.document import Document
                doc = Document(
                    user_id=victim.id, title="victim-doc", content="hello",
                    storage_path=None,
                )
                s.add(doc)
                await s.commit()
                doc_id = doc.id

            # 上传目录隔离到 tmp_path（不触碰真实 data/uploads）
            monkeypatch.setattr(
                "app.services.upload_service.resolve_upload_dir", lambda: tmp_path
            )
            # Milvus 写入是外部边界：替换为记录器，验证"许可拒绝发生在写入之前"
            vector_calls = []
            monkeypatch.setattr(
                "app.services.ingest_service._index_documents",
                lambda *a, **k: vector_calls.append(a) or ([], 0),
            )

            # ① 开始删除（start 提交后 fence + 写许可关闭）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                _, task, token = await service.deletion_service.start(actor, victim.id)
            assert deletion_fence.is_fenced(victim.id)
            assert write_gate.is_closed(victim.id)

            from app.repositories.document_repository import DocumentRepository
            from app.services.document_service import DocumentService
            from app.services.upload_service import UploadService
            from app.services.ingest_service import IngestService
            from app.schemas.documents import DocumentCreate
            from app.schemas.conversation import ConversationCreate
            from app.api.routes.conversations import create_conversation
            from app.api.routes.agent import _run_agent_fenced
            from app.api.routes.stream import _events
            from starlette.datastructures import UploadFile
            import io

            async with AsyncSessionLocal() as s:
                doc_repo = DocumentRepository(s)

                # ① 上传：真实 UploadService（读入 → 落盘 → 解析 → 建行）
                upload = UploadService(doc_repo)
                with pytest.raises(DeletionFencedError):
                    await upload.create_from_upload(
                        UploadFile(file=io.BytesIO(b"hello world"), filename="a.txt"),
                        user_id=victim.id,
                    )
                assert list(tmp_path.rglob("*")) == []  # 一个文件都没落盘

                # ② 创建文档：真实 DocumentService.create
                doc_service = DocumentService(doc_repo)
                with pytest.raises(DeletionFencedError):
                    await doc_service.create(
                        DocumentCreate(title="blocked", content="x"),
                        user_id=victim.id,
                    )

                # ③ 创建会话：真实路由函数
                conv_repo = ConversationRepository(s)
                victim_orm = await s.get(User, victim.id)
                with pytest.raises(HTTPException) as conv_exc:
                    await create_conversation(
                        ConversationCreate(title="blocked"), victim_orm, conv_repo
                    )
                assert conv_exc.value.status_code == 409

                # ④ Ingest：真实 IngestService，Milvus 写入必须一次都没发生
                ingest = IngestService(doc_repo)
                with pytest.raises(DeletionFencedError):
                    await ingest.ingest(doc_id, user_id=victim.id)
                assert vector_calls == []

                # ⑤ Agent：真实 _run_agent_fenced（非流式执行包装）
                pending_coro = asyncio.sleep(0.01)
                try:
                    with pytest.raises(DeletionFencedError):
                        await _run_agent_fenced(pending_coro, victim.id)
                finally:
                    pending_coro.close()  # 许可被拒时协程未被 await，显式关闭

                # ⑥ SSE：真实生成器必须给出明确 error 帧，而不是断流
                gen = _events(
                    "q", victim.id, f"u{victim.id}:t", svc=None, claim=None
                )
                first = await gen.__anext__()
                assert "event: error" in first
                await gen.aclose()

                # 以上路径均未产生新行
                from sqlalchemy import func, select
                from app.models.conversation import Conversation
                from app.models.document import Document
                doc_count = await s.scalar(
                    select(func.count()).select_from(Document)
                    .where(Document.user_id == victim.id)
                )
                conv_count = await s.scalar(
                    select(func.count()).select_from(Conversation)
                    .where(Conversation.user_id == victim.id)
                )
                assert doc_count == 1      # 只有测试预置的那一篇
                assert conv_count == 0

            # ② 正常完成删除：fence 解除、许可重新开放、业务行清零
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.permanent_delete_user(actor, victim.id)
            assert not deletion_fence.is_fenced(victim.id)
            assert write_gate.is_closed(victim.id) is False
            deletion_fence.ensure_writable(victim.id)  # 不抛

            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8b：actor 认证后被撤权 → 真实库中必须 403 且不建任务
# ---------------------------------------------------------------------------

def test_08b_actor_revoked_between_auth_and_start(tmp_path):
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del08b_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                actor = await _create_user(s, prefix + "actor", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            # 请求认证时拿到的 ORM 对象（is_admin=True）
            async with AsyncSessionLocal() as s:
                stale_actor = await s.get(User, actor.id)
                assert stale_actor.is_admin is True

            # 另一个管理员在请求执行前撤销其权限
            async with AsyncSessionLocal() as s:
                row = await s.get(User, actor.id)
                row.is_admin = False
                await s.commit()

            # 旧请求继续执行永久删除 → 必须 403
            async with AsyncSessionLocal() as s:
                service, cleaner = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as exc:
                    await service.deletion_service.start(stale_actor, victim.id)
            assert exc.value.status_code == 403
            assert cleaner.calls == []

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is not None
                assert (await s.execute(text(
                    "SELECT COUNT(*) FROM user_deletions WHERE user_id = :u"),
                    {"u": victim.id})).scalar() == 0
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8c：owner_token 接管 —— 旧执行者不能覆盖新执行者
# ---------------------------------------------------------------------------

def test_08c_owner_takeover_isolates_old_executor():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del08c_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            # A 获取任务（token A）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                _, task, token_a = await service.deletion_service.start(
                    actor, victim.id
                )
                task_id = task.id

            # B 接管（重试路径：复用任务并重置 owner_token）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                _, task_b, token_b = await service.deletion_service.start(
                    actor, victim.id
                )
                assert task_b.id == task_id
            assert token_b != token_a
            assert deletion_fence.owner_token_of(victim.id) == token_b

            # A 恢复执行：mark_failed / unregister / finalize 全部必须被拒绝
            async with AsyncSessionLocal() as s:
                repo = UserDeletionRepository(s)
                assert await repo.mark_failed_by_id(
                    task_id, "milvus", "OldExecutor", token_a
                ) is False
                await s.commit()
                assert await repo.has_owner(task_id, token_a) is False
                assert await repo.has_owner(task_id, token_b) is True

            assert deletion_fence.unregister(victim.id, token_a) is False
            assert deletion_fence.is_fenced(victim.id) is True

            async with AsyncSessionLocal() as s:
                from app.models.user_deletion import UserDeletion
                row = await s.get(UserDeletion, task_id)
                assert row.status == "in_progress"
                assert row.owner_token == token_b

            # B 正常完成
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.permanent_delete_user(actor, victim.id)
            async with AsyncSessionLocal() as s:
                from app.models.user_deletion import UserDeletion
                row = await s.get(UserDeletion, task_id)
                assert row.status == "completed"
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8e：模拟应用重启 —— 进程内 fence/gate 丢失后，停用用户仍被 DB 拦截
# ---------------------------------------------------------------------------

def test_08e_restart_still_blocks_inactive_user():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from app.core.security import create_access_token
            from app.api.dependencies import get_current_user
            from fastapi.security import HTTPAuthorizationCredentials

            prefix = f"del08e_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                victim_token = create_access_token(victim.id)

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.deletion_service.start(actor, victim.id)

            # 模拟应用重启：进程内 fence / write_gate 注册表全部丢失
            deletion_fence._fenced.clear()
            write_gate.reset_for_test()
            assert not deletion_fence.is_fenced(victim.id)
            assert not write_gate.is_closed(victim.id)

            # 但数据库里的 is_active=False 仍然拦截旧 JWT（每次请求查库）
            async with AsyncSessionLocal() as s:
                creds = HTTPAuthorizationCredentials(
                    scheme="Bearer", credentials=victim_token
                )
                with pytest.raises(HTTPException) as exc:
                    await get_current_user(creds, UserRepository(s))
            assert exc.value.status_code == 401

            # 收尾：重新走完整删除（start 会复用未完成任务）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.permanent_delete_user(actor, victim.id)
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8f：无业务行关联、但 `u{uid}:` 前缀可归属的 checkpoint 必须清理
# ---------------------------------------------------------------------------

def test_08f_checkpoint_without_business_row_is_cleaned():
    async def scenario():
        await engine.dispose()
        try:
            name = await _assert_isolated_db()
            import aiomysql
            from app.core.config import settings
            from app.db.checkpointer import count_checkpoints_by_threads

            prefix = f"del08f_{uuid4_prefix()}_"
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            orphan_thread = f"u{victim.id}:orphan{uuid4_prefix()}"
            other_thread = f"u999999:t{uuid4_prefix()}"
            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=name, autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    for tid in (orphan_thread, other_thread):
                        await cur.execute(
                            "INSERT INTO checkpoints "
                            "(thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata, checkpoint_ns_hash) "
                            "VALUES (%s, '', %s, '{}', '{}', UNHEX(MD5('')))",
                            (tid, uuid.uuid4().hex[:16]),
                        )
            finally:
                conn.close()

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"

            # 前缀可证明归属 → 删除；不属于该用户 → 保留
            assert await count_checkpoints_by_threads([orphan_thread]) == 0
            assert await count_checkpoints_by_threads([other_thread]) == 1

            # 归属策略必须留痕（UNKNOWN 不删除）
            async with AsyncSessionLocal() as s:
                payload = (await s.execute(text(
                    "SELECT payload FROM user_deletions WHERE user_id = :u"),
                    {"u": victim.id})).scalar()
            import json as _json
            payload = payload if isinstance(payload, dict) else _json.loads(payload)
            assert payload["checkpoint_cleanup"] == "autocommit_non_transactional"
            assert payload["checkpoint_attribution"]["unattributed"] == "unknown_left_untouched"

            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=name, autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM checkpoints WHERE thread_id IN (%s, %s)",
                        (orphan_thread, other_thread),
                    )
            finally:
                conn.close()
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8g：Checkpointer 阶段失败 → 任务 failed → 重试可安全完成
# ---------------------------------------------------------------------------

def test_08g_checkpoint_failure_then_retry():
    async def scenario():
        await engine.dispose()
        try:
            name = await _assert_isolated_db()
            import aiomysql
            from app.core.config import settings
            from app.db.checkpointer import count_checkpoints_by_threads
            from app.repositories.account_data_repository import AccountDataRepository

            prefix = f"del08g_{uuid4_prefix()}_"
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                from app.models.conversation import Conversation
                thread_id = f"u{victim.id}:t{uuid4_prefix()}"
                s.add(Conversation(user_id=victim.id, thread_id=thread_id))
                await s.commit()

            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=name, autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO checkpoints "
                        "(thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata, checkpoint_ns_hash) "
                        "VALUES (%s, '', %s, '{}', '{}', UNHEX(MD5('')))",
                        (thread_id, uuid.uuid4().hex[:16]),
                    )
            finally:
                conn.close()

            class _FlakyCleaner(IntegrationFakeCleaner):
                fail_once = True

                async def delete_checkpoints(self, thread_ids):
                    if self.fail_once:
                        self.fail_once = False
                        raise RuntimeError("checkpoint transient failure")
                    await super().delete_checkpoints(thread_ids)

            def build(session, cleaner):
                user_repo = UserRepository(session)
                deletion_repo = UserDeletionRepository(session)
                data_repo = AccountDataRepository(session)
                deletion = AccountDeletionService(
                    user_repo, deletion_repo, data_repo, cleaner
                )
                return AdminService(
                    user_repo, deletion_service=deletion, deletion_repo=deletion_repo
                )

            # 第一次：checkpoint 阶段失败 → 任务 failed，绝不返回成功
            cleaner = _FlakyCleaner()
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = build(s, cleaner)
                with pytest.raises(AdminOperationError) as exc:
                    await service.permanent_delete_user(actor, victim.id)
            assert exc.value.status_code == 500

            async with AsyncSessionLocal() as s:
                row = (await s.execute(text(
                    "SELECT status, stage, attempts, last_error FROM user_deletions "
                    "WHERE user_id = :u ORDER BY id DESC LIMIT 1"),
                    {"u": victim.id})).fetchone()
            assert row[0] == "failed"
            # 🔴 账号删除一致性修复后：各阶段进度**已经提交**，失败不会丢弃
            #    已完成阶段的进度。stage 停在最后一个成功阶段（redis），
            #    重试只补做未完成的 checkpoint 阶段，不必重做已经清理过的
            #    外部资源（各阶段本身仍然幂等，重做也安全）。
            #    修复前：整个窗口回滚 → stage 退回 collect，重试从头再来，
            #    且窗口回滚会让「向量已删、数据库行恢复」的不一致无法恢复。
            assert row[1] == "redis"
            assert "RuntimeError" in (row[3] or "")
            # checkpoint 未被删除（失败发生在删除之前）
            assert await count_checkpoints_by_threads([thread_id]) == 1

            # 第二次：重试从 checkpoint 阶段继续，完成删除
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service = build(s, cleaner)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert await count_checkpoints_by_threads([thread_id]) == 0
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None

            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8h：证据快照按 user_id 精确清理，其他用户完整保留
# ---------------------------------------------------------------------------

def test_08h_evidence_snapshots_deleted_for_target_only():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from app.rag.evidence_snapshot import build_base_snapshot, get_default_store, safe_write

            write_gate.reset_for_test()
            prefix = f"del08h_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            store = get_default_store()
            for i in range(2):
                assert safe_write(store, build_base_snapshot(
                    request_id=f"ev-a{i}", user_id=victim.id, question="q", query="q",
                ))
            assert safe_write(store, build_base_snapshot(
                request_id="ev-b0", user_id=admin.id, question="q", query="q",
            ))

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, cleaner = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"

            rows = store.read_all()
            assert {r["user_id"] for r in rows} == {admin.id}
            assert {r["request_id"] for r in rows} == {"ev-b0"}

            async with AsyncSessionLocal() as s:
                payload = (await s.execute(text(
                    "SELECT payload FROM user_deletions WHERE user_id = :u"),
                    {"u": victim.id})).scalar()
            import json as _json
            payload = payload if isinstance(payload, dict) else _json.loads(payload)
            assert payload["evidence_cleanup"]["removed"] == 2
            assert payload["evidence_cleanup"]["unknown"] == 0

            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8i：UNKNOWN 历史快照阻断 COMPLETE；处理后可重试完成
# ---------------------------------------------------------------------------

def test_08i_unknown_evidence_blocks_completion_then_retry():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from app.rag.evidence_snapshot import build_base_snapshot, get_default_store, safe_write

            write_gate.reset_for_test()
            prefix = f"del08i_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")

            store = get_default_store()
            assert safe_write(store, build_base_snapshot(
                request_id="ev-a0", user_id=victim.id, question="q", query="q",
            ))
            assert safe_write(store, build_base_snapshot(
                request_id="ev-b0", user_id=admin.id, question="q", query="q",
            ))
            # 历史 UNKNOWN 行（没有 user_id）：无法归属，必须保留并阻断
            with store.path.open("a", encoding="utf-8") as f:
                f.write('{"request_id":"legacy-unknown","question":"q"}\n')

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, cleaner = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as exc:
                    await service.permanent_delete_user(actor, victim.id)
            assert exc.value.status_code == 500
            assert "证据" in exc.value.detail
            assert cleaner.calls == []          # evidence 在最前，后续清理一次都没跑

            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is not None   # 未删除
                row = (await s.execute(text(
                    "SELECT status, stage, last_error FROM user_deletions "
                    "WHERE user_id = :u ORDER BY id DESC LIMIT 1"),
                    {"u": victim.id})).fetchone()
            assert row[0] == "failed"
            assert "EvidenceAttributionUnknown" in (row[2] or "")
            rows = store.read_all()
            assert any(r.get("request_id") == "ev-b0" for r in rows)
            assert any(r.get("request_id") == "legacy-unknown" for r in rows)
            # 发现 UNKNOWN 时一条都不删，保留完整证据供人工排查
            assert any(r.get("request_id") == "ev-a0" for r in rows)

            # 人工处理 UNKNOWN 后重试：完成删除，B 仍然保留
            lines = [
                ln for ln in store.path.read_text(encoding="utf-8").splitlines()
                if "legacy-unknown" not in ln
            ]
            store.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert {r["request_id"] for r in store.read_all()} == {"ev-b0"}

            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8j：MySQL 命名锁真实阻止第二个实例成为删除执行者
# ---------------------------------------------------------------------------

def test_08j_mysql_named_lock_prevents_second_instance():
    async def scenario():
        await _assert_isolated_db()
        import aiomysql
        from app.core.config import settings
        from app.services.instance_guard import lock_name

        name = lock_name()

        async def connect():
            return await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=settings.db.database, autocommit=True, connect_timeout=5,
            )

        first = await connect()
        second = await connect()
        try:
            async with first.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, 0)", (name,))
                assert (await cur.fetchone())[0] == 1
            async with second.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, 0)", (name,))
                assert (await cur.fetchone())[0] == 0   # 第二个实例拿不到锁
            async with first.cursor() as cur:
                await cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
            async with second.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, 0)", (name,))
                assert (await cur.fetchone())[0] == 1   # 释放后可接管
                await cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
        finally:
            await first.ensure_closed()
            await second.ensure_closed()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 8d：租约续期 —— 过期前续租，quiesce 必须继续等待而不是误判退出
# ---------------------------------------------------------------------------

def test_08d_lease_renewal_keeps_request_executing():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from datetime import datetime, timedelta
            from app.services.idempotency_service import IdempotencyService
            from app.repositories.account_data_repository import AccountDataRepository

            prefix = f"del08d_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                thread_id = f"u{victim.id}:t{uuid4_prefix()}"

                svc = IdempotencyService(s)
                claim = await svc.claim(
                    user_id=victim.id, request_id=uuid4_prefix(),
                    thread_id=thread_id, question_hash="h" * 16,
                )
                assert claim.status.value == "claimed"
                record_id = claim.record_id

                # 模拟已运行 119 秒：租约只剩 1 秒
                await s.execute(text(
                    "UPDATE agent_requests SET lease_expires_at = :t WHERE id = :i"),
                    {"t": datetime.now() + timedelta(seconds=1), "i": record_id},
                )
                await s.commit()

                data_repo = AccountDataRepository(s)
                # 未续租：立即过期 → unknown
                await s.execute(text(
                    "UPDATE agent_requests SET lease_expires_at = :t WHERE id = :i"),
                    {"t": datetime.now() - timedelta(seconds=1), "i": record_id},
                )
                await s.commit()
                states = await data_repo.classify_inflight_requests(victim.id)
                assert states == {"executing": 0, "unknown": 1}

                # 心跳续期后：重新变为 executing（120 秒窗口从续期时刻重新计算）
                ok = await svc.renew_lease(
                    record_id=record_id, owner_id=claim.owner_id,
                    version=claim.version,
                )
                assert ok is True
                states = await data_repo.classify_inflight_requests(victim.id)
                assert states["executing"] == 1 and states["unknown"] == 0

            # 清理该用户的 agent_requests / thread_execution（按 user_id 精确）
            async with AsyncSessionLocal() as s:
                await s.execute(text("DELETE FROM agent_requests WHERE user_id = :u"),
                                {"u": victim.id})
                await s.execute(text("DELETE FROM thread_execution WHERE user_id = :u"),
                                {"u": victim.id})
                await s.commit()
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 9：删除后 MySQL 专属数据正确清理 + 场景 11：其他用户数据保留
# ---------------------------------------------------------------------------

def test_09_mysql_data_cleaned_other_users_kept():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from app.models.agent_request import AgentRequest
            from app.models.conversation import Conversation
            from app.models.document import Document
            from app.models.thread_execution import ThreadExecution

            prefix = f"del09_{uuid4_prefix()}_"
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                other = await _create_user(s, prefix + "other")
                thread = f"u{victim.id}:t{uuid4_prefix()}"
                now = datetime.now()
                s.add_all([
                    Document(user_id=victim.id, title="t", content="c"),
                    Conversation(user_id=victim.id, thread_id=thread),
                    # 历史请求记录：终态 completed（quiesce 只把
                    # status='processing' 且租约未过期的记录视为在途 ——
                    # 若插入默认 processing 会被删除流程正确地拒绝）
                    AgentRequest(
                        user_id=victim.id, request_id=uuid.uuid4().hex[:16],
                        thread_id=thread, question_hash="h", owner_id="o",
                        status="completed",
                        lease_expires_at=now + timedelta(hours=1),
                        expires_at=now + timedelta(days=1),
                    ),
                    ThreadExecution(user_id=victim.id, thread_id=thread),
                    Document(user_id=other.id, title="keep", content="keep"),
                    Conversation(user_id=other.id, thread_id=f"u{other.id}:keep"),
                ])
                await s.commit()
                victim_id, other_id = victim.id, other.id

            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim_id)
            assert task.status == "completed"

            # 场景 9：目标用户全部业务行清零
            counts = await _count_rows(victim_id)
            assert all(v == 0 for v in counts.values()), counts
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim_id) is None

            # 场景 11：其他用户数据完整保留
            counts_other = await _count_rows(other_id)
            assert counts_other["documents"] == 1
            assert counts_other["conversations"] == 1
            async with AsyncSessionLocal() as s:
                assert await s.get(User, other_id) is not None
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 10：Checkpointer 只删除目标 thread_id（真实 checkpoint 清理实现）
# ---------------------------------------------------------------------------

def test_10_checkpoint_exact_delete():
    async def scenario():
        await engine.dispose()
        try:
            name = await _assert_isolated_db()
            import aiomysql
            from app.core.config import settings
            from app.db.checkpointer import count_checkpoints_by_threads

            prefix = f"del10_{uuid4_prefix()}_"
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                from app.models.conversation import Conversation
                victim_thread = f"u{victim.id}:t{uuid4_prefix()}"
                other_thread = f"u999999:t{uuid4_prefix()}"
                s.add(Conversation(user_id=victim.id, thread_id=victim_thread))
                await s.commit()

            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=name, autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    for tid in (victim_thread, other_thread):
                        await cur.execute(
                            "INSERT INTO checkpoints "
                            "(thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata, checkpoint_ns_hash) "
                            "VALUES (%s, '', %s, '{}', '{}', UNHEX(MD5('')))",
                            (tid, uuid.uuid4().hex[:16]),
                        )
                    await cur.execute("SELECT COUNT(*) FROM checkpoint_migrations")
                    migrations_before = (await cur.fetchone())[0]
            finally:
                conn.close()

            # 完整删除流程（checkpoint 阶段是真实实现）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, cleaner = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"

            assert await count_checkpoints_by_threads([victim_thread]) == 0
            assert await count_checkpoints_by_threads([other_thread]) == 1

            # 清理注入的 checkpoint + 不触碰 migrations
            conn = await aiomysql.connect(
                host=settings.db.host, port=settings.db.port,
                user=settings.db.username,
                password=settings.db.password.get_secret_value(),
                db=name, autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT COUNT(*) FROM checkpoint_migrations")
                    assert (await cur.fetchone())[0] == migrations_before
                    await cur.execute("DELETE FROM checkpoints WHERE thread_id IN (%s, %s)",
                                      (victim_thread, other_thread))
            finally:
                conn.close()
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 12：任务完成状态正确 + 留痕记录保留
# ---------------------------------------------------------------------------

def test_12_task_completion_state_and_audit_trail():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            prefix = f"del12_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                task = await service.permanent_delete_user(actor, victim.id)
            assert task.status == "completed"
            assert task.stage == "done"
            assert task.last_error is None
            assert task.owner_token is None
            assert task.attempts == 1

            # 任务记录在用户行删除后仍存在（无 FK，独立留痕）
            row = await _get_task(victim.id)
            assert row is not None
            assert row[1] == "completed" and row[2] == "done"
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 场景 13：最终管理员始终保留（停用路径 + 永久删除路径综合）
# ---------------------------------------------------------------------------

def test_13_active_admin_always_preserved():
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            await _reset_admin_flags()
            prefix = f"del13_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                a = await _create_user(s, prefix + "a", is_admin=True)
                b = await _create_user(s, prefix + "b", is_admin=True)

            # 停用路径：并发停用对方（沿用行锁串行化）
            async def deactivate(actor_id, target_id):
                async with AsyncSessionLocal() as s:
                    actor = await s.get(User, actor_id)
                    service, _ = _make_deletion_service(s)
                    return await service.delete_user(actor, target_id)

            results = await asyncio.gather(
                deactivate(a.id, b.id), deactivate(b.id, a.id),
                return_exceptions=True,
            )
            successes = [r for r in results if not isinstance(r, BaseException)]
            conflicts = [r for r in results
                         if isinstance(r, AdminOperationError) and r.status_code == 409]
            assert len(successes) == 1 and len(conflicts) == 1, results
            assert await _count_prefix_active_admins(prefix) >= 1

            # 永久删除路径：剩余有效管理员不可被删除（唯一有效管理员保护）
            async with AsyncSessionLocal() as s:
                remain = (await s.execute(
                    text("SELECT id FROM users WHERE username LIKE :p "
                         "AND is_admin = 1 AND is_active = 1"),
                    {"p": f"{prefix}%"},
                )).scalar()
            # 用停用账号作为 actor 直调 service 层：
            # 第四阶段 actor 复核必须先拒绝（403），管理员数量检查不会被绕过。
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, a.id if remain == b.id else b.id)
                service, _ = _make_deletion_service(s)
                with pytest.raises(AdminOperationError) as e:
                    await service.permanent_delete_user(actor, remain)
                assert e.value.status_code == 403
            assert await _count_prefix_active_admins(prefix) >= 1
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 权限：真实 HTTP 路由 + 真实 JWT 认证链
# ---------------------------------------------------------------------------

def test_14_route_requires_authentication():
    """未认证（无 Authorization）→ 401；真实路由 + 真实依赖链。"""
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            import httpx
            from app.main import app
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as client:
                resp = await client.delete("/api/v1/admin/users/1/permanent")
            assert resp.status_code == 401
        finally:
            await engine.dispose()

    _run(scenario())


def test_15_route_rejects_non_admin_with_real_jwt():
    """非管理员真实 JWT → 403（真实 get_current_user 查库认证链）。"""
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from app.core.security import create_access_token
            prefix = f"del15_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                normal = await _create_user(s, prefix + "normal")
                token = create_access_token(normal.id)

            import httpx
            from app.main import app
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as client:
                resp = await client.delete(
                    f"/api/v1/admin/users/{normal.id}/permanent",
                    headers={"Authorization": f"Bearer {token}"},
                )
            assert resp.status_code == 403
            assert "管理员" in resp.json()["detail"]
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


def test_16_route_full_deletion_with_real_admin_jwt():
    """管理员真实 JWT 完整删除链路：路由 → Service → 真实仓库 → 隔离库。
    目标用户无文档（document_ids 为空），不触碰真实 Milvus / 文件系统。"""
    async def scenario():
        await engine.dispose()
        try:
            name = await _assert_isolated_db()
            from app.core.security import create_access_token
            prefix = f"del16_{uuid4_prefix()}_"
            await _ensure_checkpoint_tables()
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                victim = await _create_user(s, prefix + "victim")
                from app.models.conversation import Conversation
                s.add(Conversation(user_id=victim.id,
                                   thread_id=f"u{victim.id}:t{uuid4_prefix()}"))
                await s.commit()
                admin_token = create_access_token(admin.id)

            import httpx
            from app.main import app
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as client:
                resp = await client.delete(
                    f"/api/v1/admin/users/{victim.id}/permanent",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["status"] == "completed"
            assert body["user_id"] == victim.id
            assert "password_hash" not in resp.text
            async with AsyncSessionLocal() as s:
                assert await s.get(User, victim.id) is None
                counts = (await s.execute(text(
                    "SELECT COUNT(*) FROM conversations WHERE user_id = :u"),
                    {"u": victim.id})).scalar()
                assert counts == 0
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())


# ---------------------------------------------------------------------------
# 恢复与 JWT（原有行为保持）
# ---------------------------------------------------------------------------

def test_17_restore_reactivates_old_jwt():
    """恢复（无删除任务时）后，停用前的旧 JWT 重新可用。"""
    async def scenario():
        await engine.dispose()
        try:
            await _assert_isolated_db()
            from fastapi import HTTPException
            from fastapi.security import HTTPAuthorizationCredentials
            from app.api.dependencies import get_current_user
            from app.core.security import create_access_token

            prefix = f"del17_{uuid4_prefix()}_"
            async with AsyncSessionLocal() as s:
                admin = await _create_user(s, prefix + "admin", is_admin=True)
                target = await _create_user(s, prefix + "target")
                token = create_access_token(target.id)
                target_id = target.id
            # 停用
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.delete_user(actor, target_id)
            # 停用期间 JWT 被拒
            async with AsyncSessionLocal() as s:
                cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
                with pytest.raises(HTTPException) as e:
                    await get_current_user(cred, UserRepository(s))
                assert e.value.status_code == 401
            # 恢复（无删除任务 → 允许）
            async with AsyncSessionLocal() as s:
                actor = await s.get(User, admin.id)
                service, _ = _make_deletion_service(s)
                await service.restore_user(actor, target_id)
            # 恢复后同一旧 JWT 可用
            async with AsyncSessionLocal() as s:
                cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
                user = await get_current_user(cred, UserRepository(s))
                assert user.id == target_id
            await _cleanup(prefix)
        finally:
            await engine.dispose()

    _run(scenario())
