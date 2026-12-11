"""文档删除编排（RAG-01）：数据库标记 → 检索隔离 → 幂等删向量 → 数据库最终清理。

修复前的真实顺序（漏洞）
---------------------------------------
    1. delete_by_document(document_id)   —— 先删 Milvus 向量
    2. repo.delete(doc) + repo.commit()  —— 后提交 MySQL 事务

    第 2 步失败（或进程在两步之间退出）时，数据库仍认为文档是 ready，
    但它的向量已经没了：文档显示正常却永远检索不到，而且**无法恢复**。

修复后的四阶段
---------------------------------------
    ① 标记：在一个数据库事务里校验归属 + CAS（version / status）
       把文档标记为 deleting 并 commit。
       🔴 这一步 commit 成功之前，绝不触碰 Milvus。
    ② 隔离：拿到删除所有权后立即 block(document_id)，
       Dense / Sparse / MMR / Agent 检索从此不再返回这篇文档。
    ③ 幂等删向量：按 document_id **且** user_id 限定范围删除，
       删除后复核残留条数，残留非 0 一律按「清理未完成」处理。
    ④ 最终清理：只有向量确认清理干净之后，才物理删除数据库行。

失败与恢复
---------------------------------------
    - 任何阶段失败都**不会**把文档恢复成可检索状态；
    - 失败留痕写在 documents.status_detail（只写「阶段:异常类型」，
      不写异常原文，避免泄露连接串 / 路径 / 密钥）；
    - 恢复依据就是 documents 行本身：只要 status 还是 deleting，
      `recover_pending_document_deletions()` 就能重新发现并继续；
    - 「提交结果不确定」一律重新读取持久化状态再决定，绝不凭异常推断成败。

并发
---------------------------------------
    - 文档级互斥锁（app/services/document_lock.py）串行化删除与重新索引；
    - delete_token fencing：并发请求 / 恢复流程 / 重试中只有一个执行者
      能继续删向量、删行、写留痕；失去所有权立即停止；
    - version CAS：最终删行前复核版本，版本不匹配不做任何破坏性操作。
"""
from __future__ import annotations

import logging
import uuid

from app.core.files import unlink_quiet
from app.core.storage import StoragePathResolver
from app.models.document import STATUS_DELETING
from app.rag import deletion_visibility
from app.rag.vectorstore import count_document_vectors, delete_document_vectors
from app.repositories.document_repository import DocumentRepository
from app.services import deletion_fence, document_lock, write_gate
from app.services.permitted_io import run_in_thread_permitted

logger = logging.getLogger(__name__)

# 阶段名（写进 status_detail 的前半段，便于定位；不含任何敏感信息）。
STAGE_MARK = "mark"
STAGE_VECTORS = "vectors"
STAGE_ROW = "row"

# 恢复流程单次扫描上限。超过上限的剩余任务在下一轮启动 / 下次调用继续。
_RECOVERY_LIMIT = 500


class DocumentDeletionError(RuntimeError):
    """删除未完成。

    🔴 抛出它意味着：文档**仍然处于不可检索状态**，恢复依据仍然保留，
       调用方必须转成 5xx（可重试），绝不能返回成功，也绝不能把文档恢复成 ready。
    """

    def __init__(self, stage: str, error_type: str) -> None:
        super().__init__(f"文档删除未完成（阶段：{stage}），已保留可恢复状态，可稍后重试")
        self.stage = stage
        self.error_type = error_type


class DocumentDeletionService:
    """文档删除状态机。依赖 Repository，不直接依赖 AsyncSession。"""

    def __init__(self, repo: DocumentRepository) -> None:
        self.repo = repo

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------

    async def delete(self, document_id: int, *, user_id: int) -> bool:
        """用户发起的删除。不属于该用户 / 不存在时返回 False（路由转 404）。

        🔴 归属判断与读取走同一条路径：不存在与不属于当前用户都返回 False，
           不允许通过错误差异探测别人的文档是否存在。
        """
        async with document_lock.acquire_async(document_id):
            # 删除会操作外部资源（Milvus / 磁盘），必须持有写入许可；
            # 账号永久删除期间拒绝，避免与 purge 并发操作外部资源。
            async with write_gate.acquire_async(user_id):
                deletion_fence.ensure_writable(user_id)
                return await self._claim_and_cleanup(document_id, user_id=user_id)

    async def resume(self, document_id: int, *, user_id: int) -> bool:
        """恢复 / 重试入口：继续一个未完成的删除。

        不取写入许可（启动期恢复没有在途业务请求），但仍然持有文档锁
        与 delete_token fencing —— 多个恢复执行者不会互相覆盖。
        """
        async with document_lock.acquire_async(document_id):
            return await self._claim_and_cleanup(document_id, user_id=user_id)

    # ------------------------------------------------------------------
    # 阶段一：标记删除中（数据库事务）
    # ------------------------------------------------------------------

    async def _commit(self) -> bool:
        """提交当前事务；失败时回滚并返回 False（提交结果视为不确定）。"""
        try:
            await self.repo.commit()
            return True
        except Exception as exc:  # noqa: BLE001 - 提交失败必须重新读取持久化状态
            logger.warning("文档删除事务提交异常 | type=%s", type(exc).__name__)
            try:
                await self.repo.rollback()
            except Exception:  # noqa: BLE001
                logger.error("文档删除事务回滚失败")
            return False

    async def _claim(self, document_id: int, user_id: int, token: str) -> dict | None:
        """取得删除所有权，返回标记后的持久化状态快照；行不存在返回 None。"""
        state = await self.repo.get_deletion_state(document_id, user_id)
        if state is None:
            return None

        if state["status"] != STATUS_DELETING:
            marked = await self.repo.cas_mark_deleting(
                document_id=document_id,
                user_id=user_id,
                expected_version=state["version"],
                token=token,
            )
            if not marked:
                # 状态被并发改变：必须重新读取持久化状态再决定，不能凭失败推断。
                state = await self.repo.get_deletion_state(document_id, user_id)
                if state is None:
                    return None
                if state["status"] != STATUS_DELETING:
                    raise DocumentDeletionError(STAGE_MARK, "MarkCasConflict")
            elif not await self._commit():
                # 提交结果不确定：重新读取持久化状态。
                state = await self.repo.get_deletion_state(document_id, user_id)
                if state is None:
                    return None
                if state["status"] != STATUS_DELETING:
                    # 标记确实没有生效 → 绝不能开始删向量。
                    raise DocumentDeletionError(STAGE_MARK, "MarkCommitUncertain")
                if state["delete_token"] != token:
                    raise DocumentDeletionError(STAGE_MARK, "OwnershipLost")
                return state
            else:
                state = await self.repo.get_deletion_state(document_id, user_id)
                if state is None:
                    return None
                if state["status"] != STATUS_DELETING or state["delete_token"] != token:
                    raise DocumentDeletionError(STAGE_MARK, "OwnershipLost")
                return state

        # 已经是 deleting：重复提交 / 恢复 / 重试 → 接管执行权（fencing）。
        took = await self.repo.cas_takeover_deleting(
            document_id=document_id,
            user_id=user_id,
            token=token,
        )
        if not took:
            fresh = await self.repo.get_deletion_state(document_id, user_id)
            if fresh is None:
                return None
            raise DocumentDeletionError(STAGE_MARK, "TakeoverConflict")

        if not await self._commit():
            fresh = await self.repo.get_deletion_state(document_id, user_id)
            if fresh is None:
                return None
            if fresh["status"] != STATUS_DELETING or fresh["delete_token"] != token:
                raise DocumentDeletionError(STAGE_MARK, "TakeoverCommitUncertain")
            return fresh

        fresh = await self.repo.get_deletion_state(document_id, user_id)
        if fresh is None:
            return None
        if fresh["status"] != STATUS_DELETING or fresh["delete_token"] != token:
            raise DocumentDeletionError(STAGE_MARK, "OwnershipLost")
        return fresh

    # ------------------------------------------------------------------
    # 阶段二 ~ 四
    # ------------------------------------------------------------------

    async def _claim_and_cleanup(self, document_id: int, *, user_id: int) -> bool:
        token = uuid.uuid4().hex
        state = await self._claim(document_id, user_id, token)
        if state is None:
            return False
        await self._cleanup(state)
        return True

    async def _still_owns(
        self, document_id: int, user_id: int, token: str, version: int
    ) -> bool:
        """复核执行权是否仍然有效（持久化状态为准，不看内存变量）。"""
        fresh = await self.repo.get_deletion_state(document_id, user_id)
        if fresh is None:
            return False
        return (
            fresh["status"] == STATUS_DELETING
            and fresh["delete_token"] == token
            and fresh["version"] == version
        )

    async def _cleanup(self, state: dict) -> None:
        document_id = state["id"]
        user_id = state["user_id"]
        token = state["delete_token"]
        version = state["version"]
        storage_path = state["storage_path"]

        # ---- 所有权复核（破坏性操作之前）----
        # 🔴 令牌 / 版本 / 状态任一不匹配，立即停止：不删向量、不删行、不写留痕。
        if not await self._still_owns(document_id, user_id, token, version):
            raise DocumentDeletionError(STAGE_MARK, "OwnershipLost")

        # ---- 阶段二：检索立即隔离 ----
        # 🔴 必须早于任何向量删除：数据库已经可靠记录 deleting，
        #    从这一刻起这篇文档不再作为正常证据进入任何检索结果。
        deletion_visibility.block(document_id)

        # ---- 阶段三：幂等删向量 + 复核实际影响范围 ----
        try:
            await run_in_thread_permitted(
                user_id,
                delete_document_vectors,
                document_id,
                user_id=user_id,
            )
            residual = await run_in_thread_permitted(
                user_id,
                count_document_vectors,
                document_id,
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - 失败必须留痕并保留恢复依据
            await self._record_error(document_id, user_id, token, STAGE_VECTORS, exc)
            raise DocumentDeletionError(STAGE_VECTORS, type(exc).__name__) from exc

        if residual:
            # 仍有残留 → 清理未完成，绝不能物理删除恢复依据。
            await self._record_error(
                document_id, user_id, token, STAGE_VECTORS, "ResidualVectors"
            )
            raise DocumentDeletionError(STAGE_VECTORS, "ResidualVectors")

        # ---- 磁盘文件：尽力而为，不阻断一致性 ----
        if storage_path:
            try:
                await run_in_thread_permitted(
                    user_id,
                    unlink_quiet,
                    StoragePathResolver.from_stored(storage_path),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "文档原文件清理失败（不影响一致性） | document_id=%s type=%s",
                    document_id, type(exc).__name__,
                )

        # ---- 阶段四：数据库最终清理 ----
        try:
            deleted = await self.repo.cas_final_delete(
                document_id=document_id,
                user_id=user_id,
                token=token,
                expected_version=version,
            )
        except Exception as exc:  # noqa: BLE001
            try:
                await self.repo.rollback()
            except Exception:  # noqa: BLE001
                logger.error("文档删除最终清理回滚失败")
            await self._record_error(document_id, user_id, token, STAGE_ROW, exc)
            raise DocumentDeletionError(STAGE_ROW, type(exc).__name__) from exc

        if not deleted:
            # 所有权 / 版本 / 状态任一不匹配 → 立即停止，不做任何破坏性操作。
            try:
                await self.repo.rollback()
            except Exception:  # noqa: BLE001
                logger.error("文档删除最终清理回滚失败")
            raise DocumentDeletionError(STAGE_ROW, "FinalDeleteCasFailed")

        if not await self._commit():
            # 提交结果不确定：重新读取持久化状态，不能简单认定成功或失败。
            fresh = await self.repo.get_deletion_state(document_id, user_id)
            if fresh is None:
                return  # 行确实已经消失 → 删除完成
            await self._record_error(
                document_id, user_id, token, STAGE_ROW, "FinalCommitUncertain"
            )
            raise DocumentDeletionError(STAGE_ROW, "FinalCommitUncertain")

    async def _record_error(
        self,
        document_id: int,
        user_id: int,
        token: str,
        stage: str,
        cause: BaseException | str,
    ) -> None:
        """失败留痕：只写「阶段:异常类型」，绝不写异常原文。

        🔴 绝不修改 status —— 删除中的文档永远不能回到可检索状态。
        """
        error_type = cause if isinstance(cause, str) else type(cause).__name__
        detail = f"{stage}:{error_type}"[:500]
        try:
            await self.repo.cas_record_delete_error(
                document_id=document_id,
                user_id=user_id,
                token=token,
                detail=detail,
            )
            await self.repo.commit()
        except Exception:  # noqa: BLE001
            try:
                await self.repo.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.error("文档删除失败留痕写入失败 | document_id=%s", document_id)


# ----------------------------------------------------------------------
# 恢复流程
# ----------------------------------------------------------------------

async def sync_visibility_from_db(limit: int = _RECOVERY_LIMIT) -> int:
    """把数据库里所有 deleting 文档同步进检索隔离注册表，返回同步条数。

    🔴 这是「数据库是唯一权威来源」的落地点：进程重启后隔离立即重建，
       不依赖任何内存变量保存恢复状态。
    """
    from app.db.session import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        states = await DocumentRepository(session).list_deleting_states(limit=limit)
    for state in states:
        deletion_visibility.block(state["id"])
    return len(states)


async def _users_with_active_account_deletion() -> set[int]:
    """查询存在未完成账号永久删除任务的用户 id（持久化依据，不依赖内存 fence）。"""
    from sqlalchemy import select

    from app.db.session import AsyncSessionLocal
    from app.models.user_deletion import ACTIVE_LOCK_STATUSES, UserDeletion

    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(UserDeletion.user_id).where(
                UserDeletion.status.in_(ACTIVE_LOCK_STATUSES)
            )
        )).scalars().all()
    return {int(x) for x in rows}


async def recover_pending_document_deletions(limit: int = _RECOVERY_LIMIT) -> dict:
    """发现并继续所有未完成的文档删除。

    覆盖的失败场景：
      - 标记 deleting 成功后进程退出（向量还没删）；
      - 向量删除执行一部分后失败；
      - 向量全部删除成功但数据库最终事务失败；
      - Worker 执行期间进程退出。

    🔴 恢复只「继续删除」，绝不把文档恢复成 ready；
       单篇失败不影响其余任务，全部失败也只记录日志（文档保持不可检索）。
    """
    from app.db.session import AsyncSessionLocal

    summary = {"found": 0, "completed": 0, "failed": 0, "skipped": 0}

    # 先隔离，再清理：即使清理失败，文档也必须不可检索。
    try:
        async with AsyncSessionLocal() as session:
            states = await DocumentRepository(session).list_deleting_states(limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.error("文档删除恢复扫描失败 | type=%s", type(exc).__name__)
        return summary

    summary["found"] = len(states)
    for state in states:
        deletion_visibility.block(state["id"])

    # 🔴 账号永久删除未完成时，该用户的文档由账号删除流程统一拥有，
    #    文档级恢复不得抢执行权（进程重启后 fence 已丢失，必须查持久化任务表）。
    #    扫描失败时按「无账号删除任务」继续：两条流程都只做幂等删除，
    #    且都必须在确认向量清理完成后才删行，不会产生不一致。
    try:
        account_deleting_users = await _users_with_active_account_deletion()
    except Exception as exc:  # noqa: BLE001
        logger.error("账号删除任务扫描失败，继续文档级恢复 | type=%s", type(exc).__name__)
        account_deleting_users = set()

    for state in states:
        document_id = state["id"]
        user_id = state["user_id"]
        # 账号永久删除进行中：该用户的向量由账号删除流程统一清理，这里不抢。
        if deletion_fence.is_fenced(user_id) or int(user_id) in account_deleting_users:
            summary["skipped"] += 1
            continue
        try:
            async with AsyncSessionLocal() as session:
                service = DocumentDeletionService(DocumentRepository(session))
                await service.resume(document_id, user_id=user_id)
            summary["completed"] += 1
        except DocumentDeletionError as exc:
            summary["failed"] += 1
            logger.warning(
                "文档删除恢复未完成 | document_id=%s stage=%s type=%s",
                document_id, exc.stage, exc.error_type,
            )
        except Exception as exc:  # noqa: BLE001
            summary["failed"] += 1
            logger.error(
                "文档删除恢复异常 | document_id=%s type=%s",
                document_id, type(exc).__name__,
            )

    if summary["found"]:
        logger.info(
            "文档删除恢复完成 | found=%s completed=%s failed=%s skipped=%s",
            summary["found"], summary["completed"],
            summary["failed"], summary["skipped"],
        )
    return summary
