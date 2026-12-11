"""管理员中心业务逻辑：用户列表、授予/撤销管理员、逻辑删除用户、恢复账号。

并发边界
--------
    所有会减少有效管理员数量的操作（撤销 / 删除）与授予操作都先执行
    `SELECT id FROM users ORDER BY id FOR UPDATE`，在同一事务内串行化。
    两个管理员同时撤销对方时，后到的事务会等前一个提交，再看到最新计数，
    从而保证系统至少保留一个有效管理员。

    🔴 只锁目标行不够：双方锁的是不同行，无法互斥。

删除任务状态保护（CRITICAL-2）
--------
    restore_user / set_admin / delete_user（停用）在锁窗口内检查目标用户
    是否存在未完成删除任务（in_progress / failed）：
      - 有 → 一律 409，恢复会让“删除中”的账号重新可写，与后台清理冲突；
      - 权限变更会让删除流程的「删除后有效管理员数」判断失真；
      - 失败任务必须通过安全重试继续完成清理，不能通过恢复账号绕过。
    检查与删除任务的创建使用同一把 users 全表行锁，恢复与永久删除并发时
    必然串行化，不可能互相穿透。
"""

from __future__ import annotations

import logging

from app.models.user import User
from app.repositories.user_deletion_repository import UserDeletionRepository
from app.repositories.user_repository import UserRepository
from app.services import deletion_fence, write_gate
from app.services.deletion_schema import (
    DeletionSchemaNotReady,
    ensure_schema_ready,
    is_connection_unavailable,
    is_missing_table,
)

logger = logging.getLogger(__name__)

# 🔴 AGT-04：停用（非永久删除）注册的 fence 令牌。
#    与账号永久删除的 owner_token 区分开，恢复时只解除「自己注册的」那一个，
#    绝不误解除永久删除账号的保护。
DEACTIVATION_FENCE_TOKEN = "deactivated"


class AdminOperationError(Exception):
    """业务错误；由路由层翻译成 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class AdminService:
    def __init__(
        self,
        user_repo: UserRepository,
        deletion_service=None,
        deletion_repo: UserDeletionRepository | None = None,
    ) -> None:
        self.user_repo = user_repo
        # 永久删除编排服务；未在依赖里注入时，相关接口返回明确的 503 而不是崩溃。
        self.deletion_service = deletion_service
        # 删除任务留痕仓库（CRITICAL-2）：未显式注入时用同一个 Session 构造，
        # 保证所有调用方（含旧测试的 AdminService(user_repo) 写法）都具备
        # 删除任务状态保护，不存在被绕过的入口。
        self.deletion_repo = deletion_repo or UserDeletionRepository(user_repo.db)

    async def list_users(self, page: int, page_size: int) -> tuple[list[User], int, dict]:
        offset = (page - 1) * page_size
        users, total = await self.user_repo.list_page(offset, page_size)
        summary = await self.user_repo.admin_summary()
        return users, total, summary

    async def _ensure_schema_ready(self) -> None:
        """HIGH-2：依赖 user_deletions 的操作前统一探测迁移是否就绪。

        缺表 / 连接不可用 → 503；其他 DB 错误原样抛出（不伪装成迁移问题）。
        """
        try:
            await ensure_schema_ready(getattr(self.user_repo, "db", None))
        except DeletionSchemaNotReady as exc:
            await self.user_repo.rollback()
            raise AdminOperationError(503, str(exc)) from exc

    async def _reject_if_deletion_pending(self, target_id: int) -> None:
        """锁窗口内检查：目标存在未完成删除任务时拒绝当前操作。

        🔴 必须在 lock_all_users() 之后调用，才能与删除任务的创建/推进互斥。
        🔴 缺表不得当成“没有活动任务”：统一转 503，绝不继续执行。
        """
        try:
            # 🔴 DEL-04：必须用锁定读（FOR UPDATE）。普通 SELECT 在 REPEATABLE READ
            #    下读事务开始时的快照 —— `_ensure_schema_ready()` 的探测 SELECT 已经
            #    建立了读视图，并发的删除 start() 提交后这里仍看不到任务，
            #    CRITICAL-2「删除中的账号不得被恢复 / 改权限」会被绕过。
            has_active = await self.deletion_repo.has_active_for_update(target_id)
        except Exception as exc:  # noqa: BLE001 - 只对明确的缺表/连接问题做 503
            if is_missing_table(exc) or is_connection_unavailable(exc):
                await self.user_repo.rollback()
                raise AdminOperationError(
                    503, "账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员"
                ) from exc
            raise
        if has_active:
            raise AdminOperationError(
                409, "该账号存在未完成的永久删除任务，请先等待任务完成或失败后再操作"
            )

    async def set_admin(self, actor: User, target_id: int, is_admin: bool) -> User:
        await self._ensure_schema_ready()
        try:
            await self.user_repo.lock_all_users()
            target = await self.user_repo.get_for_update(target_id)
            if target is None:
                raise AdminOperationError(404, "用户不存在")
            if not target.is_active:
                raise AdminOperationError(409, "已停用用户不能修改管理员权限")
            await self._reject_if_deletion_pending(target_id)

            if target.is_admin == is_admin:
                await self.user_repo.commit()
                return target

            if is_admin:
                before_admin = target.is_admin
                await self.user_repo.update(target, is_admin=True)
                await self.user_repo.commit()
                self._audit(actor, target, "grant_admin", before_admin, target.is_admin)
                return target

            if target.id == actor.id:
                raise AdminOperationError(400, "不能撤销自己的管理员权限")

            if await self.user_repo.count_active_admins() <= 1:
                raise AdminOperationError(409, "系统必须至少保留一个有效管理员")

            before_admin = target.is_admin
            await self.user_repo.update(target, is_admin=False)
            await self.user_repo.commit()
            self._audit(actor, target, "revoke_admin", before_admin, target.is_admin)
            return target
        except AdminOperationError:
            await self.user_repo.rollback()
            raise
        except Exception:
            await self.user_repo.rollback()
            raise

    async def delete_user(self, actor: User, target_id: int) -> User:
        await self._ensure_schema_ready()
        try:
            await self.user_repo.lock_all_users()
            target = await self.user_repo.get_for_update(target_id)
            if target is None:
                raise AdminOperationError(404, "用户不存在")
            if not target.is_active:
                raise AdminOperationError(409, "用户已停用")
            if target.id == actor.id:
                raise AdminOperationError(400, "不能删除自己")
            await self._reject_if_deletion_pending(target_id)

            if target.is_admin and await self.user_repo.count_active_admins() <= 1:
                raise AdminOperationError(409, "系统必须至少保留一个有效管理员")

            before_active = target.is_active
            await self.user_repo.update(target, is_active=False)
            await self.user_repo.commit()

            # 🔴 AGT-04：停用必须与永久删除一样联动 fence + write_gate。
            #    只改库不够：已经构造好的 Agent 工具对象、在途图节点、
            #    挂起后通过 /chat/confirm 恢复的执行，都不会重新查 is_active。
            #    · fence：让在途请求在下一个写入节点立即中止；
            #    · write_gate：不再发放新许可，并让删除方能 drain 等待在途退出。
            #    🔴 register 不带 takeover：若已存在永久删除的 fence，绝不覆盖它
            #    （CRITICAL-2 已在锁内拒绝「有未完成删除任务」的停用）。
            deletion_fence.register(target_id, DEACTIVATION_FENCE_TOKEN)
            write_gate.close(target_id)

            self._audit(actor, target, "deactivate_user", before_active, target.is_active)
            return target
        except AdminOperationError:
            await self.user_repo.rollback()
            raise
        except Exception:
            await self.user_repo.rollback()
            raise

    async def restore_user(self, actor: User, target_id: int) -> User:
        """恢复停用账号：只把 is_active 置回 True。

        🔴 不修改 is_admin / password_hash / created_at / 任何业务数据。
        旧 JWT 在停用期间并未被撤销签名，只是 get_current_user 每次查库校验
        is_active；恢复后旧 JWT 会自动重新可用（见集成测试验证）。

        🔴 CRITICAL-2：存在未完成删除任务（in_progress / failed）时拒绝恢复
        （409）。删除过程中恢复账号会让后台清理与业务写入并发冲突；
        删除已完成时用户行已被物理删除，此处 get_for_update 返回 None → 404，
        天然满足“删除完成的账号仍返回 404”。
        """
        await self._ensure_schema_ready()
        try:
            await self.user_repo.lock_all_users()
            target = await self.user_repo.get_for_update(target_id)
            if target is None:
                raise AdminOperationError(404, "用户不存在")
            if target.is_active:
                raise AdminOperationError(409, "用户已处于正常状态，无需恢复")
            await self._reject_if_deletion_pending(target_id)

            before_active = target.is_active
            await self.user_repo.update(target, is_active=True)
            await self.user_repo.commit()

            # 🔴 AGT-04：恢复只解除「停用」自己注册的 fence，
            #    **绝不**误解除永久删除账号的保护。
            #    · 锁内 `_reject_if_deletion_pending` 已保证此刻没有未完成的删除任务；
            #    · 仍然核对当前 fence 令牌：若已被永久删除接管（令牌不同），不动它。
            if deletion_fence.owner_token_of(target_id) == DEACTIVATION_FENCE_TOKEN:
                deletion_fence.unregister(target_id, DEACTIVATION_FENCE_TOKEN)
                write_gate.open(target_id)

            self._audit(actor, target, "restore_user", before_active, target.is_active)
            return target
        except AdminOperationError:
            await self.user_repo.rollback()
            raise
        except Exception:
            await self.user_repo.rollback()
            raise

    def _require_deletion_service(self):
        if self.deletion_service is None:
            raise AdminOperationError(503, "账号永久删除服务暂不可用")
        return self.deletion_service

    async def permanent_delete_user(self, actor: User, target_id: int):
        """永久删除：委托编排服务完成跨存储清理。"""
        service = self._require_deletion_service()
        from app.services.account_deletion_service import (
            CleanerProtocolError,
            ExternalCleanupError,
        )

        try:
            task = await service.permanent_delete(actor, target_id)
        except CleanerProtocolError as exc:
            # 🔴 注入的清理器不满足严格向量清理协议：这是配置错误，
            #    必须 fail closed。503 表示服务当前不可用，响应体不含内部细节。
            logger.error(
                "账号永久删除已拒绝：清理器不满足严格向量清理协议 | target_id=%s",
                target_id,
            )
            raise AdminOperationError(503, str(exc)) from exc
        except ExternalCleanupError as exc:
            raise AdminOperationError(500, str(exc)) from exc
        self._audit(
            actor,
            type("Target", (), {"id": task.user_id})(),
            "permanent_delete_user", True, False,
        )
        return task

    async def deletion_preview(self, target_id: int) -> dict:
        """只读删除影响预览。"""
        service = self._require_deletion_service()
        return await service.preview(target_id)

    @staticmethod
    def _audit(actor: User, target: User, action: str, before: bool, after: bool) -> None:
        """审计日志：只记录 ID、动作与状态，不记录密码/Token。"""
        logger.info(
            "管理员操作 | actor_id=%s target_id=%s action=%s before=%s after=%s result=success",
            actor.id,
            target.id,
            action,
            before,
            after,
        )
