"""账号永久删除编排：隔离 → 外部幂等清理 → MySQL 删除 → 失败留痕重试。

第二阶段修复后的关键顺序（CRITICAL-1 / HIGH-3 / MEDIUM-5）
---------------------------------------
    ① start()    事务内（users 全表行锁）：管理员安全检查 → 建任务 →
                 停用用户 → commit → 注册进程内删除 fence
    ② quiesce()  无锁等待在途业务请求退出（权威依据：agent_requests 表
                 status='processing' 且租约未过期）；超时则任务标 failed，
                 明确报错可重试，绝不带病继续清理。
    ③ run_purge() 三段式，**每段各自提交**（账号删除一致性修复）：
                 A. 准备 + 文档批量标记 deleting（CAS）→ commit
                    🔴 这一步提交成功之前，绝不触碰 Milvus / 文件等
                       无法随 MySQL 回滚的外部数据；
                 B. 外部资源清理（证据 → 向量 → 文件 → Redis → checkpoint），
                    每阶段 / 每篇文档提交进度，失败可从断点继续；
                 C. 最终删除 MySQL 业务行 + 用户行 → 任务 completed → commit，
                    只在全部外部资源确认清理完成后执行。

    🔴 为什么不能再用「同一个事务窗口 + 最后 commit 一次」：
       Milvus 删除无法随 MySQL 回滚。最终提交失败 / 进程退出时窗口回滚，
       用户行与文档行恢复，但向量已经被删除 —— 出现「数据库显示正常、
       向量已丢失」且无法恢复的状态。拆成多段提交后，任何外部副作用
       之前都已有持久化的删除状态作为恢复依据。

    管理员保护（CRITICAL-1）：
      - 判断依据是「删除后的有效管理员数量」，不是简单的 `count <= 1`：
            admins_after = count_active_admins()
                           - (1 if 目标是有效管理员 else 0)
        目标是**已停用的管理员**时，删除不减少有效管理员数，不应误拒绝；
        系统只有 1 个有效管理员时，删除它（无论此前它是 active 还是 inactive
        ——inactive 意味着有效管理员本来就不是它）都会被拒绝。
      - 检查发生在 start() 事务（外部清理之前），A 段与 C 段各自再次复查。
        🔴 拆段后 users 全表行锁不再跨越整个外部清理阶段：若 C 段复查被拒，
        账号保持停用、文档保持 deleting 且已隔离、任务保留可重试 ——
        绝不会出现「账号恢复正常但向量已丢失」。

    并发写入隔离（HIGH-3）：
      - 新请求：start() 停用用户后，get_current_user 每次查库 → 401；
      - 在途请求：fence（app/services/deletion_fence.py）在 SSE / Agent /
        上传 / 索引 / 文档写入等关键写入节点被检查，触发即中止；
      - 窗口开始前 quiesce() 确认在途请求已退出；
      - 最终快照 = 原快照 ∪ 重新采集，兜底覆盖隔离间隙产生的新数据；
      - 文档被批量标记为 deleting（RAG-01 状态机）后不可检索、不可更新、
        不可重新索引。

    失败留痕（不虚报成功）：
      - 任一阶段失败 → 该阶段事务回滚（已完成阶段的进度已提交，不丢失）→
        独立事务写 status=failed + 阶段 + 错误类型 → 抛 ExternalCleanupError，
        绝不返回成功；管理员稍后重试从任务当前状态继续。
      - 向量残留非零 / 任一篇文档失败 → 不得进入 C 段最终删除，
        文档行与用户行作为恢复依据必须保留。
      - quiesce 超时同样标 failed 并抛 ExternalCleanupError。

🔴 归属边界：
    - 只按 user_id（业务行）/ document_id **且** user_id（向量）/
      thread_id（checkpoint）精确删除；
    - 目标 Collection 必须与配置一致，传入其它名字一律拒绝；
    - 文件按 data/uploads/{user_id}/ 目录整目录删除，user_id 为 int 无路径穿越风险，
      仍做 resolve 后“必须是上传根目录的直接子目录”校验；
    - Redis 只删 idem:lock:{uid}:* 与 idem:state:{uid}:*（hash tag 精确匹配），
      禁止 FLUSHDB / FLUSHALL / KEYS *；
    - 不删 checkpoint_migrations；不删公共 MCP / Skill 配置。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
import uuid
from pathlib import Path
from typing import Protocol, runtime_checkable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.core.files import unlink_quiet
from app.core.storage import StoragePathResolver, resolve_upload_dir
from app.db import checkpointer as checkpoint_db
from app.models.agent_request import AgentRequest
from app.models.document import STATUS_DELETING
from app.models.user import User
from app.models.user_deletion import (
    ACTIVE_LOCK_STATUSES,
    STAGE_CHECKPOINT,
    STAGE_COLLECT,
    STAGE_DONE,
    STAGE_EVIDENCE,
    STAGE_FILES,
    STAGE_ISOLATE,
    STAGE_MILVUS,
    STAGE_MYSQL,
    STAGE_REDIS,
    STAGES,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    UserDeletion,
)
from app.rag import deletion_visibility
from app.rag.evidence_snapshot import delete_user_snapshots
from app.repositories.account_data_repository import AccountDataRepository
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.repositories.user_repository import UserRepository
from app.rag.vectorstore import (
    count_document_vectors,
    delete_by_document,
    delete_document_vectors,
)
from app.services import deletion_fence
from app.services import write_gate
from app.services.deletion_fence import DeletionFencedError
from app.services.deployment_guard import ensure_deletion_allowed

logger = logging.getLogger(__name__)

# 外部清理阶段（按执行顺序），MySQL 删除放在最后。
# 🔴 evidence 最前：无法归属的历史快照必须阻断后续破坏性清理。
_EXTERNAL_STAGES = (
    STAGE_EVIDENCE, STAGE_MILVUS, STAGE_FILES, STAGE_REDIS, STAGE_CHECKPOINT,
)
_STAGE_INDEX = {name: i for i, name in enumerate(STAGES)}

# 在途请求退出等待上限。超时后任务标 failed（InflightBusy），管理员可稍后重试。
_QUIESCE_TIMEOUT_SECONDS = 60.0
_QUIESCE_POLL_SECONDS = 0.5

# Redis 清理结果语义（MEDIUM-6）：未启用时无法确认是否存在用户数据，必须 UNKNOWN。
REDIS_CLEANED = "cleaned"
REDIS_SKIPPED_UNKNOWN = "skipped_redis_disabled_unknown"


class ExternalCleanupError(RuntimeError):
    """外部资源清理 / 在途退出失败；调用方必须转成 5xx，不能返回成功。"""


class CleanerProtocolError(RuntimeError):
    """注入的清理器不满足**严格向量清理协议**；账号永久删除必须 fail closed。

    🔴 账号永久删除**不允许**因为 DI 注入变化而自动降级到旧协议
    （`delete_vectors(document_ids)`：无 owner 限定、无残留复核）。
    不合规时在任何状态变更与外部副作用之前抛出，调用方必须转成 503。
    """


class EvidenceAttributionUnknown(RuntimeError):
    """存在无法归属的历史证据快照：不能声称用户内容已清理，必须 fail closed。"""

    def __init__(self, counts: dict) -> None:
        super().__init__("evidence snapshots contain unattributable records")
        self.counts = counts


@runtime_checkable
class StrictVectorCleaner(Protocol):
    """账号永久删除**强制**要求的向量清理协议。

    与旧协议 `delete_vectors(document_ids)` 的本质区别（缺一不可）：
      - 逐篇处理，范围同时限定 `document_id` 与 `user_id`；
      - 删除后必须复核残留条数；
      - 返回值必须包含整数 `residual`（残留条数），由编排层判为
        「清理未完成」并保留恢复依据。

    🔴 这不是可选增强：账号删除流程在 `start()` 与 `run_purge()` 入口
       都会强制校验，不合规一律 fail closed。
    """

    async def delete_vectors_for_user(
        self, document_ids: list[int], *, user_id: int
    ) -> dict: ...


class ExternalCleaner(Protocol):
    """外部资源清理器；测试用 Fake 替换，避免真实 Milvus / Redis / 文件 IO。

    🔴 `delete_vectors` 是**旧协议**：无 owner 限定、无残留复核。
    账号永久删除流程**不再调用**它；向量清理必须实现
    `StrictVectorCleaner.delete_vectors_for_user`。
    """

    async def delete_evidence_snapshots(self, user_id: int) -> dict: ...

    async def delete_vectors(self, document_ids: list[int]) -> None: ...

    async def delete_files(self, user_id: int, storage_paths: list[str]) -> None: ...

    async def delete_redis_keys(self, user_id: int) -> str:
        """返回 REDIS_CLEANED；Redis 未启用无法确认时返回 REDIS_SKIPPED_UNKNOWN。"""
        ...

    async def delete_checkpoints(self, thread_ids: list[str]) -> None: ...

    async def count_vectors(self, document_ids: list[int]) -> int | None: ...

    async def count_redis_keys(self, user_id: int) -> int | None: ...

    async def count_files(self, user_id: int) -> int | None: ...


class DefaultExternalCleaner:
    """真实外部资源清理器。

    🔴 注意：本类只实现**旧**向量协议 `delete_vectors(document_ids)`
       （无 owner 限定、无残留复核）。账号永久删除流程**不会**使用它做
       向量清理 —— 编排层强制要求 `StrictVectorCleaner` 协议，不合规即
       fail closed。生产默认装配使用 `StrictExternalCleaner`。
    """

    async def delete_evidence_snapshots(self, user_id: int) -> dict:
        """按 user_id 精确过滤 JSONL；UNKNOWN/损坏行保留并计数。

        🔴 无法归属的历史行绝不被删除，也绝不被当作“已清理”。
        """
        return await run_in_threadpool(delete_user_snapshots, int(user_id))

    async def delete_vectors(self, document_ids: list[int]) -> None:
        for document_id in document_ids:
            # delete_by_document 幂等：集合不存在 / 无匹配返回 0，不抛异常。
            await run_in_threadpool(delete_by_document, int(document_id))

    def _user_upload_dir(self, user_id: int) -> Path:
        base = resolve_upload_dir().resolve()
        target = (base / str(int(user_id))).resolve()
        if target.parent != base or target == base:
            raise ValueError("上传目录路径校验失败")
        return target

    async def delete_files(self, user_id: int, storage_paths: list[str]) -> None:
        # ① 删除该用户上传目录（整目录，但严格限定为 上传根目录的直接子目录）
        user_dir = self._user_upload_dir(user_id)
        if user_dir.exists():
            await run_in_threadpool(shutil.rmtree, user_dir)
        # ② 清理可能落在目录外的历史绝对路径（storage_path 快照）
        for value in storage_paths:
            path = StoragePathResolver.from_stored(value)
            if path is None:
                continue
            resolved = path.resolve()
            # 只删除上传根目录内的文件，绝不跟随到配置根目录之外。
            try:
                resolved.relative_to(resolve_upload_dir().resolve())
            except ValueError:
                logger.warning("跳过上传根目录之外的 storage_path")
                continue
            await run_in_threadpool(unlink_quiet, resolved)

    async def delete_redis_keys(self, user_id: int) -> str:
        from app.core.redis_coordinator import get_client

        client = get_client()
        if client is None:
            # MEDIUM-6：当前运行环境未启用 Redis（REDIS_ENABLED=false 时应用
            # 自身也不会写任何 Redis 键），但“历史上是否留有该用户的数据”
            # 无法在代码层确认 → 明确标记 UNKNOWN，绝不声称清理 PASS。
            logger.warning(
                "Redis 未启用，无法确认并清理用户 %s 的专属键；结果标记 UNKNOWN",
                user_id,
            )
            return REDIS_SKIPPED_UNKNOWN
        deleted = 0
        for prefix in ("idem:lock:", "idem:state:"):
            pattern = f"{prefix}{{{user_id}}}:*"
            async for key in client.scan_iter(match=pattern, count=100):
                await client.delete(key)
                deleted += 1
        logger.info("Redis 用户专属键清理 | user_id=%s deleted=%d", user_id, deleted)
        return REDIS_CLEANED

    async def delete_checkpoints(self, thread_ids: list[str]) -> None:
        await checkpoint_db.delete_checkpoints_by_threads(thread_ids)

    async def count_vectors(self, document_ids: list[int]) -> int | None:
        if not document_ids:
            return 0
        try:
            from app.rag.vectorstore import get_milvus_client, settings as _settings

            client = get_milvus_client()
            name = _settings.vectorstore.collection_name
            if not client.has_collection(name):
                return 0

            def _query() -> int:
                result = client.query(
                    collection_name=name,
                    filter="document_id in [" + ",".join(str(int(d)) for d in document_ids) + "]",
                    output_fields=["pk"],
                    limit=16384,
                )
                return len(result) if isinstance(result, list) else 0

            return await run_in_threadpool(_query)
        except Exception:
            return None

    async def count_redis_keys(self, user_id: int) -> int | None:
        from app.core.redis_coordinator import get_client

        client = get_client()
        if client is None:
            # Redis 未启用：无法确认是否存在该用户数据 → UNKNOWN（None），
            # 不返回 0 冒充“确认无数据”。
            return None
        try:
            total = 0
            for prefix in ("idem:lock:", "idem:state:"):
                pattern = f"{prefix}{{{user_id}}}:*"
                async for _ in client.scan_iter(match=pattern, count=100):
                    total += 1
            return total
        except Exception:
            return None

    async def count_files(self, user_id: int) -> int | None:
        try:
            user_dir = self._user_upload_dir(user_id)
            if not user_dir.exists():
                return 0

            def _count() -> int:
                return sum(1 for p in user_dir.rglob("*") if p.is_file())

            return await run_in_threadpool(_count)
        except Exception:
            return None


class StrictExternalCleaner(DefaultExternalCleaner):
    """账号删除一致性：严格向量清理器（**生产默认**）。

    与 `DefaultExternalCleaner.delete_vectors` 的本质区别：
      - 逐篇删除，范围**同时**限定 `document_id` 与 `user_id`（复用 RAG-01 的
        `delete_document_vectors`），绝不使用不带 owner 限定的宽泛条件；
      - 显式核对目标 Collection；
      - 删除后**复核残留条数**（`count_document_vectors`），由编排层判为
        「清理未完成」并保留恢复依据。

    🔴 本类是**生产默认**清理器，也是账号永久删除唯一允许的向量清理协议实现。
    编排层不再有任何「缺少本方法就退回旧协议」的兼容分支：
    不实现本方法的清理器一律 fail closed。
    """

    async def delete_vectors_for_user(
        self, document_ids: list[int], *, user_id: int
    ) -> dict:
        """逐篇删除并复核残留。返回 {"cleaned": [...], "residual": int}。

        🔴 幂等：集合不存在 / 该文档已无向量时删除返回 0、残留为 0，
           重复执行不会造成额外数据损失。
        """
        cleaned: list[int] = []
        residual = 0
        for document_id in document_ids:
            doc_id = int(document_id)
            await run_in_threadpool(
                delete_document_vectors, doc_id, user_id=int(user_id)
            )
            left = await run_in_threadpool(
                count_document_vectors, doc_id, user_id=int(user_id)
            )
            residual += int(left)
            cleaned.append(doc_id)
        return {"cleaned": cleaned, "residual": residual}


# 严格协议的方法名（唯一允许的向量清理入口）。
_STRICT_VECTOR_METHOD = "delete_vectors_for_user"

# 对外文案：不含类名 / 路径 / 连接串，避免泄露内部实现细节。
_CLEANER_REJECTED_MESSAGE = (
    "账号永久删除不可用：注入的清理器不满足严格向量清理协议，已拒绝执行"
    "（未删除任何向量、未删除任何数据）；请联系管理员检查服务装配"
)


def assert_strict_vector_cleaner(cleaner: object) -> None:
    """强制校验清理器满足严格向量清理协议；不合规立即 fail closed。

    🔴 校验必须在**任何状态变更与外部副作用之前**完成：
      - `start()` 入口：任务未创建、用户未停用、fence 未注册；
      - `run_purge()` 入口：防御 cleaner 在 start 之后被替换。

    校验内容（缺一不可）：
      1. 存在可调用的 `delete_vectors_for_user`；
      2. 该方法接受可按关键字传入的 `user_id` 参数 ——
         不允许「缺少 owner 参数时自动省略 owner 限定」。

    🔴 不存在任何 `TEST_MODE` / 环境变量开关可以在生产中绕过本校验。
    """
    method = getattr(cleaner, _STRICT_VECTOR_METHOD, None)
    reason: str | None = None
    if method is None:
        reason = "缺少严格向量清理方法"
    elif not callable(method):
        reason = "严格向量清理方法不可调用"
    else:
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            reason = "严格向量清理方法签名无法解析"
        else:
            parameter = signature.parameters.get("user_id")
            if parameter is None:
                reason = "严格向量清理方法缺少 user_id 参数"
            elif parameter.kind not in (
                inspect.Parameter.KEYWORD_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ):
                reason = "严格向量清理方法的 user_id 不可按关键字传入"

    if reason is None:
        return

    # 只记录清理器类型名与原因，不记录实例内容 / 路径 / 连接串。
    logger.error(
        "账号永久删除已拒绝：清理器不满足严格向量清理协议 | cleaner_type=%s reason=%s",
        type(cleaner).__name__, reason,
    )
    raise CleanerProtocolError(_CLEANER_REJECTED_MESSAGE)


class AccountDeletionService:
    """永久删除的编排服务。所有业务校验沿用 AdminService 的锁协议。"""

    def __init__(
        self,
        user_repo: UserRepository,
        deletion_repo: UserDeletionRepository,
        data_repo: AccountDataRepository,
        cleaner: ExternalCleaner | None = None,
    ) -> None:
        self.user_repo = user_repo
        self.deletion_repo = deletion_repo
        self.data_repo = data_repo
        # 🔴 账号删除一致性：生产默认使用严格清理器（逐篇 + owner 限定 + 残留复核）。
        self.cleaner: ExternalCleaner = cleaner or StrictExternalCleaner()

    # ---------- 内部工具 ----------
    @staticmethod
    def _snapshot_payload(task: UserDeletion) -> dict:
        payload = task.payload or {}
        return {
            "document_ids": list(payload.get("document_ids", [])),
            "thread_ids": list(payload.get("thread_ids", [])),
            "storage_paths": list(payload.get("storage_paths", [])),
            # 🔴 逐篇向量清理进度：重试时不得丢失已完成的部分。
            "vector_progress": dict(payload.get("vector_progress") or {}),
        }

    @staticmethod
    def _merge_payload(base: dict, extra: dict) -> dict:
        """原快照 ∪ 重新采集的快照（HIGH-3：隔离间隙新数据兜底）。"""
        return {
            "document_ids": sorted({int(x) for x in base.get("document_ids", [])}
                                   | {int(x) for x in extra.get("document_ids", [])}),
            "thread_ids": sorted({str(x) for x in base.get("thread_ids", [])}
                                 | {str(x) for x in extra.get("thread_ids", [])}),
            "storage_paths": sorted({str(x) for x in base.get("storage_paths", [])}
                                    | {str(x) for x in extra.get("storage_paths", [])}),
            "vector_progress": dict(base.get("vector_progress") or {}),
        }

    @staticmethod
    def _admins_after_delete(admins_now: int, target: User) -> int:
        """删除 target 后的有效管理员数量（CRITICAL-1 的精确判断）。

        只有 target 本身是“有效管理员”（is_admin 且 is_active）时，
        物理删除它才会减少有效管理员数；已停用的管理员本来就不计入
        有效管理员，删除它不改变数量 —— 不允许用错误的 `<= 1` 误拒绝。
        """
        if target.is_admin and target.is_active:
            return admins_now - 1
        return admins_now

    async def _validate_and_lock(self, target_id: int) -> User:
        """锁内校验；返回目标用户。"""
        await self.user_repo.lock_all_users()
        target = await self.user_repo.get_for_update(target_id)
        if target is None:
            from app.services.admin_service import AdminOperationError

            raise AdminOperationError(404, "用户不存在")
        return target

    async def _revalidate_actor(self, actor: User | None) -> User:
        """缺口一：统一行锁内重新读取执行者并复核管理员身份。

        🔴 不能只依赖 require_admin 在请求开始时取得的 ORM 对象 ——
        管理员权限可能在认证后被并发撤销。必须在与 set_admin/delete_user
        相同的 lock_all_users() 锁序下，用当前读重新确认：
          - 行仍存在；- is_active；- is_admin。
        任一项不满足 → 403，且发生在创建任务 / 外部清理之前。
        """
        from app.services.admin_service import AdminOperationError

        if actor is None:
            raise AdminOperationError(403, "操作者账号不存在或已失效")
        fresh = await self.user_repo.get_for_update(actor.id)
        if fresh is None:
            raise AdminOperationError(403, "操作者账号不存在或已失效")
        if not fresh.is_active:
            raise AdminOperationError(403, "操作者账号已停用，无法执行永久删除")
        if not fresh.is_admin:
            raise AdminOperationError(403, "操作者已不具有管理员权限，无法执行永久删除")
        return fresh

    async def _ensure_admins_after_delete(self, target: User) -> None:
        """锁内管理员安全检查：删除后必须仍至少存在一个有效管理员。"""
        from app.services.admin_service import AdminOperationError

        admins_now = await self.user_repo.count_active_admins()
        if self._admins_after_delete(admins_now, target) < 1:
            raise AdminOperationError(409, "系统必须至少保留一个有效管理员")

    async def _ensure_schema_ready(self) -> None:
        """缺口八 / HIGH-2：确认 user_deletions 表存在（迁移已应用）。

        真实库 ai_project 尚未执行 f3c8a91d6e24 时，缺表会让删除请求命中
        未捕获的 ProgrammingError → 500。这里在业务操作前做一次轻量只读
        探测，缺表 / 连接不可用统一转成 503 维护错误，不暴露 SQL / 路径 /
        连接信息；其他 DB 异常原样抛出，不伪装成迁移问题。

        🔴 单元测试的 FakeUserRepo 没有 db 属性：跳过探测（Fake 不连真实库）。
        """
        from app.services.admin_service import AdminOperationError
        from app.services.deletion_schema import DeletionSchemaNotReady, ensure_schema_ready

        try:
            await ensure_schema_ready(getattr(self.user_repo, "db", None))
        except DeletionSchemaNotReady as exc:
            raise AdminOperationError(503, str(exc)) from exc

    # ---------- 公开流程 ----------
    async def start(self, actor: User, target_id: int) -> tuple[User, UserDeletion, str]:
        """① 事务内：锁、actor 复核、管理员检查、建/复用任务、停用用户、commit、
        注册 fence 并关闭写入许可。

        管理员检查先于任务创建与外部清理 —— 外部资源不可能在检查被拒时
        已经开始清理（CRITICAL-1）。

        缺口一：actor 在同一行锁窗口内重新读取复核（不信任请求开始时的 ORM 对象）。
        缺口三：生成 owner_token 并写入任务，贯穿 start → quiesce → purge → finalize。
        缺口四：多 Worker fail closed；提交后关闭该用户写入许可。
        """
        from app.services.admin_service import AdminOperationError

        # 🔴 严格协议强制校验：必须在**任何**状态变更之前完成。
        #    不合规时任务不创建、用户不停用、fence 不注册、写入许可不关闭、
        #    外部资源一个都不碰。禁止任何形式的自动降级。
        assert_strict_vector_cleaner(self.cleaner)

        # 缺口四：单 Worker 守卫必须在任何状态变更前执行。
        await ensure_deletion_allowed()

        owner_token = uuid.uuid4().hex
        try:
            # 缺口八：迁移未就绪（如真实库缺 user_deletions 表）时返回清晰的 503，
            # 而不是让未捕获的 SQLAlchemy 错误冒泡成通用 500 或泄露内部信息。
            await self._ensure_schema_ready()

            target = await self._validate_and_lock(target_id)
            # 🔴 缺口一：锁内重新读取 actor 并复核 is_active / is_admin。
            fresh_actor = await self._revalidate_actor(actor)
            if target.id == fresh_actor.id:
                raise AdminOperationError(400, "不能删除自己")
            # 🔴 管理员安全检查必须在创建删除任务、停用用户之前完成，
            #    且与用户状态变更同事务同锁窗口。
            await self._ensure_admins_after_delete(target)

            task = await self.deletion_repo.get_active(target_id)
            if task is not None:
                # 重试路径：复用已采集的快照，不重新采集（资源可能已部分清理）。
                # 缺口三：重置为本次 owner_token（旧执行者令牌随之失效）。
                await self.deletion_repo.reset_owner(task, owner_token)
                payload = self._snapshot_payload(task)
            else:
                payload = await self.data_repo.collect_ownership(target_id)
                task = await self.deletion_repo.create_task(
                    user_id=target_id,
                    username=target.username,
                    payload=payload,
                    owner_token=owner_token,
                )
            # 提交后 return 的 task.owner_token 可能因异步上下文过期而触发 IO；
            # 这里先用局部变量固定 id/token（见 permanent_delete）。
            # 永久删除期间即时停用：旧 JWT 立即失效，新请求在
            # get_current_user（每次查库）被 401 拒绝。
            if target.is_active:
                await self.user_repo.update(target, is_active=False)
            await self.user_repo.commit()
        except IntegrityError as exc:
            # active_lock 生成列唯一约束（MEDIUM-5）：绕过 Service 直写表时
            # 试图为同一用户创建第二个未完成任务 → 数据库层兜底。
            await self.user_repo.rollback()
            raise AdminOperationError(409, "该用户已存在未完成的删除任务") from exc
        except Exception:
            await self.user_repo.rollback()
            raise

        # 提交成功后才注册 fence / 关闭写入许可：此后在途请求在下一个写入节点被中止。
        # 🔴 缺口三补充：重试路径必须 takeover —— start() 已在全表行锁内
        #    reset_owner 为新令牌，若 fence 仍挂旧令牌，旧执行者退出时
        #    unregister 会错误解除新执行者的隔离。
        deletion_fence.register(target_id, owner_token, takeover=True)
        write_gate.close(target_id)
        return target, task, owner_token

    async def quiesce(self, task: UserDeletion, owner_token: str | None = None) -> None:
        """② 等待该用户的在途业务写入全部安全退出，确认不再有活跃写入者。

        两条权威证据都必须满足（第四阶段缺口二/四）：
          1. write_gate：已关闭新许可，且已发放的许可全部 drain 退出（进程内、单 Worker）；
          2. MySQL agent_requests 三态分类：
             - executing（processing 且租约未过期）→ 心跳仍在续期，确实在跑 → 等待；
             - unknown（processing 但租约已过期）→ 心跳停止，运行状态未知 →
               🔴 fail closed，绝不当作"不在途"继续清理。

        超时 / 未知：任务标 failed（阶段 collect），抛 ExternalCleanupError ——
        明确失败、用户保持停用、可安全重试，绝不带着活跃写入者进入外部清理。
        """
        deadline = asyncio.get_running_loop().time() + _QUIESCE_TIMEOUT_SECONDS
        while True:
            # 证据 1：进程内写入许可必须已排空（单 Worker 边界）。
            write_gate.close(task.user_id)
            drained = await write_gate.drain(
                task.user_id, _QUIESCE_TIMEOUT_SECONDS, _QUIESCE_POLL_SECONDS
            )

            # 证据 2：DB 三态分类。
            if hasattr(self.data_repo, "classify_inflight_requests"):
                states = await self.data_repo.classify_inflight_requests(task.user_id)
                executing = states["executing"]
                unknown = states["unknown"]
            else:
                # 兼容旧 FakeDataRepo：只暴露 count_inflight_requests。
                executing = await self.data_repo.count_inflight_requests(task.user_id)
                unknown = 0

            if drained and executing == 0 and unknown == 0:
                return

            if unknown > 0:
                # 租约过期但状态未知 → fail closed，不清理。
                await self.deletion_repo.mark_failed_by_id(
                    int(task.id), STAGE_COLLECT, "LeaseExpiredUnknown", owner_token
                )
                await self.user_repo.commit()
                logger.warning(
                    "永久删除发现租约过期但状态未知的在途请求，已安全中止 | user_id=%s unknown=%s",
                    task.user_id, unknown,
                )
                raise ExternalCleanupError(
                    "该用户存在运行状态未知的在途任务，永久删除已安全中止；请稍后重试"
                )

            if asyncio.get_running_loop().time() >= deadline or not drained:
                await self.deletion_repo.mark_failed_by_id(
                    int(task.id), STAGE_COLLECT, "InflightBusyError", owner_token
                )
                await self.user_repo.commit()
                logger.warning(
                    "永久删除在途写入等待超时 | user_id=%s executing=%s drained=%s",
                    task.user_id, executing, drained,
                )
                raise ExternalCleanupError(
                    "该用户仍有在途请求未退出，永久删除已安全中止；请稍后重试"
                )
            await asyncio.sleep(_QUIESCE_POLL_SECONDS)

    async def run_purge(self, task: UserDeletion, owner_token: str | None = None) -> None:
        """③ 删除流程：准备与隔离（提交）→ 外部清理（逐段提交）→ 最终删除（提交）。

        🔴 账号删除一致性（本次修复的核心）
        ---------------------------------------
        修复前：Milvus 删除与 MySQL 删行在**同一个事务窗口**内执行，
        只在最后 commit 一次。一旦最终提交失败（或进程在两步之间退出），
        整个窗口回滚 —— 用户行与文档行恢复，但向量已经被删除且**无法回滚**，
        出现「数据库显示正常、向量已丢失」且无法恢复的状态。

        修复后拆成三段，**每段各自提交**：
          A. 准备 + 文档批量隔离（提交）—— 此后才允许任何外部副作用；
          B. 外部清理（每阶段 / 每篇文档提交进度，失败可从断点继续）；
          C. 最终删除（提交）—— 只在全部外部资源确认清理完成后执行。

        所有权（缺口三）：owner_token 贯穿 claim → 每个破坏性操作前复查 →
        finalize 前复查；失去所有权立即停止（抛 _LostOwnership）。
        """
        from app.services.admin_service import AdminOperationError

        # 🔴 严格协议强制校验（A 段隔离提交之前）：防御 cleaner 在 start 之后
        #    被替换成不合规实现。不合规时不得标记文档、不得删除任何向量、
        #    不得进入 C 段物理删除。
        assert_strict_vector_cleaner(self.cleaner)

        # 兼容直接调用（如旧测试）：未传 token 时从任务读取当前令牌。
        if owner_token is None:
            owner_token = getattr(task, "owner_token", None)
        # 回滚会使 task ORM 对象过期（异步上下文里再访问会触发同步 IO
        # 抛 MissingGreenlet），失败留痕需要的字段必须在此之前取出。
        task_id = int(task.id)
        user_id = int(task.user_id)
        phase = STAGE_ISOLATE
        try:
            merged = await self._prepare_and_isolate(
                task, task_id, user_id, owner_token
            )
            await self._run_external_stages(
                task, task_id, user_id, owner_token, merged
            )
            phase = STAGE_MYSQL
            await self._finalize(task, task_id, user_id, owner_token)
        except _LostOwnership:
            # 所有权已被新执行者接管：不写 failed、不覆盖状态、不回滚他人工作。
            await self.user_repo.rollback()
            logger.warning("永久删除执行者失去所有权，已停止清理 | task_id=%s", task_id)
            raise AdminOperationError(
                409, "该删除任务已由其他执行者接管，本次操作已停止"
            )
        except _StageFailure as failure:
            await self.user_repo.rollback()
            await self._record_failure(task_id, failure.stage, failure.cause, owner_token)
            logger.error(
                "永久删除外部清理失败 | user_id=%s stage=%s type=%s",
                user_id, failure.stage, type(failure.cause).__name__,
            )
            if isinstance(failure.cause, EvidenceAttributionUnknown):
                raise ExternalCleanupError(
                    "存在无法确认归属的历史证据快照，永久删除已安全中止；"
                    "请先处理 UNKNOWN 记录后重试"
                ) from failure.cause
            raise ExternalCleanupError(
                f"外部资源清理未完成（阶段：{failure.stage}）；"
                "已记录失败状态，可重试"
            ) from failure.cause
        except AdminOperationError:
            await self.user_repo.rollback()
            raise
        except CleanerProtocolError:
            # 🔴 配置错误：不是「清理失败」，不得伪装成可重试的外部清理失败。
            #    回滚当前阶段 + 留痕后原样抛出，由路由层转成 503。
            await self.user_repo.rollback()
            await self._record_failure(
                task_id, phase, CleanerProtocolError("strict protocol"), owner_token
            )
            raise
        except asyncio.CancelledError:
            # 🔴 DEL-03：取消必须留痕，且**不得被吞掉**。
            #    修复前这里只捕获 Exception，CancelledError（BaseException）会
            #    直接穿过：任务停在 in_progress、owner_token 残留、无 last_error，
            #    而外部清理可能已经发生 —— 数据库没有任何可靠的失败记录。
            #
            #    留痕用 shield + 有界等待：外层任务已被取消，直接 await 会被
            #    立即再次取消；shield 让留痕协程独立完成，timeout 保证不无限等待。
            await self._rollback_and_record_cancelled(
                task_id, phase, user_id, owner_token
            )
            raise
        except Exception as exc:
            # 🔴 非外部阶段失败也必须留痕，不能让任务停在 in_progress。
            await self.user_repo.rollback()
            await self._record_failure(task_id, phase, exc, owner_token)
            logger.error(
                "永久删除失败 | user_id=%s stage=%s type=%s",
                user_id, phase, type(exc).__name__,
            )
            raise ExternalCleanupError(
                f"删除执行失败（阶段：{phase}）；已记录失败状态，可重试"
            ) from exc

    # ------------------------------------------------------------------
    # 阶段 A：准备 + 文档隔离（必须先提交，之后才允许外部副作用）
    # ------------------------------------------------------------------

    async def _prepare_and_isolate(
        self,
        task: UserDeletion,
        task_id: int,
        user_id: int,
        owner_token: str | None,
    ) -> dict:
        from app.services.admin_service import AdminOperationError

        # 🔴 DEL-06 × DEL：start() 通过后，本实例可能已经丢失 MySQL 单实例锁。
        #    A 段会批量把文档标记为 deleting，属于不可随意重复的状态变更，
        #    所以必须在任何状态变更之前重新确认领导权。
        await _ensure_instance_leader(STAGE_ISOLATE)

        await self.user_repo.lock_all_users()
        target = await self.user_repo.get_for_update(user_id)

        # ---- CAS 抢占任务（MEDIUM-5 / 缺口三：owner_token 校验）----
        if owner_token is None:
            raise AdminOperationError(409, "该删除任务无有效执行者令牌")
        claimed = await self.deletion_repo.claim_task(task_id, owner_token)
        if not claimed:
            raise AdminOperationError(
                409, "该删除任务已由其他操作处理、已完成或令牌已失效"
            )

        # ---- 防御性管理员复查（锁内，正常路径必然通过）----
        if target is not None:
            await self._ensure_admins_after_delete(target)

        # ---- 最终快照：原快照 ∪ 重新采集（缺口五：仅在写入许可排空后）----
        recollected = await self.data_repo.collect_ownership(user_id)
        merged = self._merge_payload(self._snapshot_payload(task), recollected)

        owned_prefix = f"u{user_id}:"
        # 🔴 DEL-05：扫描失败**不等于**「没有 checkpoint」。
        #    修复前 `list_thread_ids_by_prefix` 吞掉所有异常返回 []，
        #    扫描失败会被当成「已全部清理」，账号删除任务被标记为 completed，
        #    真实状态丢失。这里改用带状态的扫描结果，无法确认时 fail closed：
        #    不标记 checkpoint 阶段完成、不进入 C 段物理删除、保留全部恢复依据。
        scan = await checkpoint_db.scan_thread_ids_by_prefix(owned_prefix)
        merged["checkpoint_scan"] = {
            "status": "ok" if scan.ok else "unknown",
            "error_type": scan.error_type,
            "count": len(scan.threads),
        }
        if not scan.ok:
            task.payload = dict(merged)
            raise _CheckpointScanFailed(scan.error_type)
        merged["thread_ids"] = sorted(set(merged["thread_ids"]) | set(scan.threads))
        merged["checkpoint_cleanup"] = "autocommit_non_transactional"
        merged["checkpoint_attribution"] = {
            "policy": "exact_thread_ids_and_uid_prefix",
            "prefix": owned_prefix,
            "unattributed": "unknown_left_untouched",
        }

        # ---- 🔴 文档批量标记 deleting（CAS）----
        isolated = await self._isolate_documents(user_id)
        merged["isolated_document_ids"] = sorted(
            set(merged["document_ids"]) | set(isolated)
        )
        task.payload = dict(merged)  # 整体重赋值，确保 JSON 变更被追踪

        if _STAGE_INDEX[STAGE_ISOLATE] > _STAGE_INDEX.get(task.stage, 0):
            await self.deletion_repo.mark_stage(task, STAGE_ISOLATE)

        try:
            await self.user_repo.commit()
        except Exception:
            await self.user_repo.rollback()
            # 🔴 提交结果不确定：重新读取持久化状态，把已标记的文档立即隔离。
            #    绝不允许「数据库已标记 deleting 但内存隔离没跟上」。
            await self._resync_visibility(user_id)
            raise

        # 提交成功之后才更新内存隔离注册表。
        for document_id in merged["isolated_document_ids"]:
            deletion_visibility.block(int(document_id))
        return merged

    async def _isolate_documents(self, user_id: int) -> list[int]:
        """把该用户全部文档标记为 deleting；测试替身没有真实文档行时返回空。"""
        marker = getattr(self.data_repo, "mark_documents_deleting", None)
        if marker is None:
            return []
        return [int(x) for x in await marker(user_id)]

    async def _document_state(self, document_id: int, user_id: int) -> bool:
        """复核文档是否仍处于 deleting。

        返回 True = 可以继续清理向量；False = 行已不存在（幂等跳过）。
        状态异常（既不是 deleting 也不是不存在）抛 _UnexpectedDocumentState。
        """
        probe = getattr(self.data_repo, "get_document_status", None)
        if probe is None:
            return True  # 测试替身：没有真实文档行可复核
        status = await probe(int(document_id), int(user_id))
        if status is None:
            return False
        if status != STATUS_DELETING:
            raise _UnexpectedDocumentState(int(document_id), str(status))
        return True

    async def _resync_visibility(self, user_id: int) -> None:
        lister = getattr(self.data_repo, "list_deleting_document_ids", None)
        if lister is None:
            return
        try:
            for document_id in await lister(user_id):
                deletion_visibility.block(int(document_id))
        except Exception:  # noqa: BLE001 - 重同步失败只记日志，绝不伪装成功
            logger.error("账号删除隔离重同步失败 | user_id=%s", user_id)

    # ------------------------------------------------------------------
    # 阶段 B：外部清理（逐阶段提交进度）
    # ------------------------------------------------------------------

    async def _run_external_stages(
        self,
        task: UserDeletion,
        task_id: int,
        user_id: int,
        owner_token: str | None,
        merged: dict,
    ) -> None:
        for stage in _EXTERNAL_STAGES:
            if _STAGE_INDEX[stage] <= _STAGE_INDEX.get(task.stage, 0):
                continue  # 已完成，幂等跳过
            # 🔴 DEL-06：外部清理不可回滚；失去单实例锁的实例不得继续破坏性执行。
            await _ensure_instance_leader(stage)
            # 🔴 缺口三：每个外部阶段前复查所有权，失效立即停止。
            if not await self.deletion_repo.has_owner(task_id, owner_token):
                raise _LostOwnership()
            try:
                if stage == STAGE_EVIDENCE:
                    evidence_result = await self.cleaner.delete_evidence_snapshots(
                        user_id
                    )
                    merged["evidence_cleanup"] = evidence_result
                    task.payload = dict(merged)
                    if evidence_result.get("unknown") or evidence_result.get("corrupt"):
                        # 无法归属的历史行保留且阻断：绝不谎称清理完成。
                        logger.warning(
                            "证据快照存在无法归属记录，永久删除中止 | user_id=%s "
                            "unknown=%s corrupt=%s removed=%s",
                            user_id, evidence_result.get("unknown"),
                            evidence_result.get("corrupt"),
                            evidence_result.get("removed"),
                        )
                        raise EvidenceAttributionUnknown(evidence_result)
                elif stage == STAGE_MILVUS:
                    await self._clean_vectors(
                        task, task_id, user_id, owner_token, merged
                    )
                elif stage == STAGE_FILES:
                    await self.cleaner.delete_files(
                        user_id, merged["storage_paths"]
                    )
                elif stage == STAGE_REDIS:
                    result = await self.cleaner.delete_redis_keys(user_id)
                    if result == REDIS_SKIPPED_UNKNOWN:
                        # MEDIUM-6：无法确认即留痕 UNKNOWN，不声称清理完成。
                        merged["redis_cleanup"] = REDIS_SKIPPED_UNKNOWN
                        task.payload = dict(merged)
                elif stage == STAGE_CHECKPOINT:
                    await self.cleaner.delete_checkpoints(merged["thread_ids"])
                await self.deletion_repo.mark_stage(task, stage)
                # 🔴 进度持久化：失败后可以从断点继续，不必重做已完成阶段。
                await self.user_repo.commit()
            except _LostOwnership:
                raise
            except CleanerProtocolError:
                # 配置错误不是阶段失败：不得被包装成「可重试的清理失败」。
                raise
            except Exception as stage_exc:
                raise _StageFailure(stage, stage_exc) from stage_exc

    async def _clean_vectors(
        self,
        task: UserDeletion,
        task_id: int,
        user_id: int,
        owner_token: str | None,
        merged: dict,
    ) -> None:
        """逐篇清理向量：所有权复核 → 文档状态复核 → 删除 → 残留复核 → 进度提交。

        🔴 任何一篇残留非零都视为「清理未完成」：
          - 不得进入最终物理删除；
          - 文档行与用户行必须保留作为恢复依据；
          - 账号绝不能恢复活跃。
        """
        document_ids = [int(x) for x in merged.get("document_ids", [])]
        # 🔴 强制严格协议：不合规一律 fail closed，**绝不**退回
        #    `delete_vectors(document_ids)`（无 owner 限定、无残留复核）。
        assert_strict_vector_cleaner(self.cleaner)
        strict = getattr(self.cleaner, _STRICT_VECTOR_METHOD)

        progress = dict(merged.get("vector_progress") or {})
        for document_id in document_ids:
            key = str(document_id)
            if progress.get(key) == "cleaned":
                continue
            if not await self.deletion_repo.has_owner(task_id, owner_token):
                raise _LostOwnership()
            if not await self._document_state(document_id, user_id):
                # 行已被并发流程删除：对方已确认向量清理，幂等跳过。
                progress[key] = "cleaned"
                merged["vector_progress"] = dict(progress)
                task.payload = dict(merged)
                await self.user_repo.commit()
                continue

            result = await strict([document_id], user_id=user_id)
            # 🔴 残留数量未知时不得继续进入最终物理删除。
            if not isinstance(result, dict):
                raise _VectorResidualUnknown(document_id, "返回值不是映射")
            raw_residual = result.get("residual", None)
            if isinstance(raw_residual, bool) or not isinstance(raw_residual, int):
                raise _VectorResidualUnknown(document_id, "残留数量缺失或类型非法")
            if raw_residual != 0:
                raise _VectorResidual(document_id, raw_residual)

            progress[key] = "cleaned"
            merged["vector_progress"] = dict(progress)
            task.payload = dict(merged)
            # 🔴 逐篇进度持久化：某一篇失败时，已完成的进度不丢。
            await self.user_repo.commit()

    # ------------------------------------------------------------------
    # 阶段 C：最终删除（只在全部外部资源确认清理完成后执行）
    # ------------------------------------------------------------------

    async def _finalize(
        self,
        task: UserDeletion,
        task_id: int,
        user_id: int,
        owner_token: str | None,
    ) -> None:
        # 🔴 DEL-06：C 段是物理删除，一旦执行不可回滚。
        #    本实例若已失去单实例命名锁，必须立即停下并留痕，由重新持锁的管理员重试。
        await _ensure_instance_leader(STAGE_MYSQL)

        await self.user_repo.lock_all_users()
        target = await self.user_repo.get_for_update(user_id)

        # ---- finalize 前最终复查（缺口三：旧执行者绝不覆盖新执行者）----
        if not await self.deletion_repo.has_owner(task_id, owner_token):
            raise _LostOwnership()

        # ---- 防御性管理员复查 ----
        if target is not None:
            await self._ensure_admins_after_delete(target)

        # ---- MySQL 业务行 + 用户行（按 user_id 精确，天然覆盖新行）----
        if target is not None:
            await self.data_repo.delete_owned_rows(user_id)

        await self.deletion_repo.mark_completed(task)
        try:
            await self.user_repo.commit()
        except Exception:
            await self.user_repo.rollback()
            # 🔴 提交结果不确定：重新读取持久化状态，用户行已消失即视为完成。
            getter = getattr(self.user_repo, "get", None)
            if getter is not None and await getter(user_id) is None:
                return
            raise

    async def _rollback_and_record_cancelled(
        self,
        task_id: int,
        stage: str,
        user_id: int,
        owner_token: str | None,
        timeout: float = 5.0,
    ) -> None:
        """取消安全地回滚 + 写失败留痕，然后由调用方重新抛出取消。

        🔴 为什么用 shield：
           外层任务已被取消，任何直接 await 都会在下一个 await 点再次被取消，
           留痕协程永远跑不完 —— 结果就是「外部清理已发生但数据库没有任何
           失败记录」。shield 让留痕协程独立完成。

        🔴 为什么必须有 timeout：
           不能用无限等待掩盖取消问题。数据库不可用时最多等 `timeout` 秒，
           之后放弃留痕并记 ERROR 日志（fail closed：任务仍是 in_progress，
           owner_token 仍在，管理员重试时 start() 会 reset_owner 接管）。
        """
        async def _work() -> None:
            try:
                await self.user_repo.rollback()
            except Exception:  # noqa: BLE001 - 回滚失败不覆盖取消语义
                logger.error("取消路径回滚失败 | task_id=%s", task_id)
            await self._record_failure(
                task_id, stage, _CancelledMarker(), owner_token
            )

        task = asyncio.ensure_future(_work())
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logger.error(
                "取消留痕未在 %ss 边界内完成 | task_id=%s user_id=%s",
                timeout, task_id, user_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "取消留痕失败 | task_id=%s type=%s", task_id, type(exc).__name__
            )

    async def _record_failure(
        self, task_id: int, stage: str, exc: BaseException, owner_token: str | None = None
    ) -> None:
        """窗口回滚后，用独立事务写失败留痕；只写阶段 + 错误类型（脱敏）。

        回滚会使 ORM 对象过期，必须走 Core UPDATE（mark_failed_by_id），
        不能访问 task 的任何属性。缺口三：带 owner_token 做 CAS，令牌失效则不写。
        """
        try:
            ok = await self.deletion_repo.mark_failed_by_id(
                task_id, stage, type(exc).__name__, owner_token
            )
            await self.user_repo.commit()
            if not ok:
                logger.warning("失败留痕未生效（所有权已失效）| task_id=%s", task_id)
        except Exception:
            await self.user_repo.rollback()
            logger.error("永久删除失败留痕写入失败 | task_id=%s", task_id)

    async def permanent_delete(self, actor: User, target_id: int) -> UserDeletion:
        """完整流程：start → quiesce → purge（fence + write_gate 全程覆盖）。

        🔴 DEL-03：只有任务真正进入**安全终态（completed）**才解除 fence
        并开放 write_gate。修复前 finally 无条件开放 gate ——
        失败 / 取消 / 状态未知时 gate 被提前打开，删除中的账号又能写业务数据。
        """
        _, task, owner_token = await self.start(actor, target_id)
        completed = False
        try:
            await self.quiesce(task, owner_token)
            await self.run_purge(task, owner_token)
            completed = True
        finally:
            if not completed:
                # 🔴 fail closed：任务未完成（失败 / 取消 / 状态未知）。
                #    保留 fence 与关闭的 write_gate；账号本身已 is_active=False，
                #    管理员重试时 start() 会 register(takeover=True) 接管。
                #    🔴 绝不能在这里 return —— finally 里 return 会吞掉异常。
                logger.warning(
                    "账号删除未完成，保持 fence 与写入许可关闭 | user_id=%s",
                    target_id,
                )
            else:
                # 缺口三：unregister 必须校验 owner_token，旧执行者不能解除新执行者的 fence。
                removed = deletion_fence.unregister(target_id, owner_token)
                # 缺口四：只有**确实解除了自己的 fence** 才开放写入许可。
                # 🔴 若令牌已失效（新执行者接管），gate 必须保持关闭 ——
                #    否则旧执行者会把新执行者正在使用的写入许可重新打开。
                if removed:
                    write_gate.open(target_id)
                else:
                    logger.info(
                        "fence 未由本执行者解除（令牌已失效），保持写入许可关闭 | user_id=%s",
                        target_id,
                    )
        return task

    async def preview(self, target_id: int) -> dict:
        """删除影响预览（只读）。外部计数失败时标记 None（未知）。"""
        from app.services.admin_service import AdminOperationError

        # HIGH-2：预览同样依赖 user_deletions（has_pending_task），
        # 缺表必须 503，不能 500。
        await self._ensure_schema_ready()
        target = await self.user_repo.get(target_id)
        if target is None:
            raise AdminOperationError(404, "用户不存在")
        counts = await self.data_repo.count_preview(target_id)
        payload = await self.data_repo.collect_ownership(target_id)
        # Checkpoint 表由第三方 saver 管理，可能尚未初始化；统计失败标未知，不伪造 0。
        try:
            counts["checkpoints"] = await checkpoint_db.count_checkpoints_by_threads(
                payload["thread_ids"]
            )
        except Exception:
            counts["checkpoints"] = None
        counts["vectors"] = await self.cleaner.count_vectors(payload["document_ids"])
        counts["files"] = await self.cleaner.count_files(target_id)
        counts["redis_keys"] = await self.cleaner.count_redis_keys(target_id)
        return {
            "user_id": target.id,
            "username": target.username,
            "is_active": target.is_active,
            "is_admin": target.is_admin,
            "counts": counts,
            "has_pending_task": await self.deletion_repo.has_active(target_id),
        }


class _CancelledMarker(Exception):
    """DEL-03：取消留痕用的合成异常（只用于取类型名，不携带任何敏感信息）。"""


class LeaderLockLost(RuntimeError):
    """DEL-06：本实例已失去 MySQL 单实例命名锁。

    🔴 失去领导权不等于"清理失败"：任务停在当前阶段，fence / write_gate 保持关闭，
       管理员在重新持锁后可以从失败阶段重试。错误类型会脱敏落库（LeaderLockLost）。
    """


async def _ensure_instance_leader(stage: str) -> None:
    """每个破坏性删除阶段前的领导权复查（DEL-06 × DEL 联动）。

    - A 段隔离、B 段每类外部清理、C 段物理删除前都调用；
    - 未初始化（单测 / 嵌入式调用）时 `is_instance_leader()` 返回 True，不引入 DB 依赖；
    - 失去锁 → 包装成 `_StageFailure`，走统一的"回滚 + 留痕 + 可重试"路径，
      而不是伪装成清理成功或以 200 结束。
    """
    from app.services import instance_guard

    if not await instance_guard.is_instance_leader():
        raise _StageFailure(stage, LeaderLockLost())


class _CheckpointScanFailed(RuntimeError):
    """DEL-05：checkpoint 前缀扫描无法确认结果。

    🔴 未知不等于空：不得把 checkpoint 阶段标记为 completed，
       不得进入 C 段物理删除，必须保留用户行 / 文档 deleting 状态 / 恢复依据。
    """

    def __init__(self, error_type: str) -> None:
        super().__init__(f"checkpoint 扫描失败：{error_type}")
        self.error_type = error_type


class _StageFailure(Exception):
    """窗口内某个外部阶段失败的内部包装（携带阶段名）。"""

    def __init__(self, stage: str, cause: BaseException) -> None:
        super().__init__(stage)
        self.stage = stage
        self.cause = cause
class _LostOwnership(Exception):
    """缺口三：执行中途 owner_token 失效（新执行者已接管），立即停止清理。"""


class _VectorResidual(RuntimeError):
    """账号删除一致性：某篇文档删除后向量残留非零。

    🔴 残留非零 = 清理未完成：不得进入最终物理删除，
       文档行与用户行必须保留作为恢复依据，账号绝不能恢复活跃。
    """

    def __init__(self, document_id: int, residual: int) -> None:
        super().__init__(
            f"document {document_id} 仍有 {residual} 条向量未清理"
        )
        self.document_id = document_id
        self.residual = residual


class _UnexpectedDocumentState(RuntimeError):
    """账号删除一致性：清理向量前复核发现文档既不是 deleting 也不存在。

    🔴 状态异常时必须停止，不得继续任何破坏性操作。
    """

    def __init__(self, document_id: int, status: str) -> None:
        super().__init__(
            f"document {document_id} 状态异常：{status}"
        )
        self.document_id = document_id
        self.status = status


class _VectorResidualUnknown(RuntimeError):
    """严格协议返回的残留数量缺失或类型非法。

    🔴 残留数量未知 = 清理结果无法确认：不得继续进入最终物理删除。
    """

    def __init__(self, document_id: int, reason: str) -> None:
        super().__init__(
            f"document {document_id} 残留数量未知：{reason}"
        )
        self.document_id = document_id
        self.reason = reason


# ----------------------------------------------------------------------
# 恢复发现（只读）
# ----------------------------------------------------------------------

async def discover_pending_account_deletions(limit: int = 200) -> list[dict]:
    """只读发现未完成的账号删除任务。

    🔴 恢复必须由管理员显式触发（重新调用永久删除接口），启动期**绝不**
       自动删除任何用户数据。本函数只做发现与留痕，供运维排查。

    user_deletions 不设外键指向 users：用户行被物理删除后任务记录仍然存在，
    因此它始终是账号删除的唯一持久化恢复依据。
    """
    from sqlalchemy import select

    from app.db.session import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(
                UserDeletion.id,
                UserDeletion.user_id,
                UserDeletion.username,
                UserDeletion.status,
                UserDeletion.stage,
                UserDeletion.attempts,
            )
            .where(UserDeletion.status.in_(ACTIVE_LOCK_STATUSES))
            .order_by(UserDeletion.id.asc())
            .limit(limit)
        )).all()
    return [
        {
            "task_id": int(row[0]),
            "user_id": int(row[1]),
            "username": row[2],
            "status": row[3],
            "stage": row[4],
            "attempts": int(row[5]),
        }
        for row in rows
    ]
