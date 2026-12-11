"""永久删除任务留痕仓库。

状态更新规则（MEDIUM-5）
---------------------------------------
    - create_task：受 user_deletions.active_lock 生成列唯一约束兜底，
      同一用户第二个未完成任务在 flush 时触发 IntegrityError；
    - claim_task：条件 UPDATE（CAS）抢占执行权，rowcount==1 才算成功，
      防止多个执行者同时处理同一任务；
    - mark_stage / mark_completed：只在“删除窗口”事务内调用
      （窗口已通过 claim 拿到独占执行权），只 flush 不 commit，
      窗口事务统一提交/回滚；
    - mark_failed：ORM 版用于 quiesce 路径（对象处于已提交事务、
      属性未过期）；mark_failed_by_id 是 Core UPDATE 版，用于
      删除窗口回滚之后 —— 回滚会使 ORM 对象过期，异步上下文里
      访问过期属性会触发同步 IO（MissingGreenlet），必须走 Core。
"""
from __future__ import annotations

from sqlalchemy import or_, select, update

from app.models.user_deletion import (
    ACTIVE_LOCK_STATUSES,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    STAGE_DONE,
    UserDeletion,
)
from app.repositories.base import BaseRepository


class UserDeletionRepository(BaseRepository[UserDeletion]):
    model = UserDeletion

    async def get_active(self, user_id: int) -> UserDeletion | None:
        """取该用户最近一条未完成（进行中或失败待重试）的任务。"""
        stmt = (
            select(UserDeletion)
            .where(
                UserDeletion.user_id == user_id,
                UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
            )
            .order_by(UserDeletion.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def has_active(self, user_id: int) -> bool:
        return await self.get_active(user_id) is not None

    async def has_active_for_update(self, user_id: int) -> bool:
        """锁内判定「是否存在未完成删除任务」—— **必须用锁定读**。

        🔴 DEL-04 修复：`has_active` 是普通 SELECT，在 REPEATABLE READ 下读的是
        **事务开始时**的一致性快照。`AdminService._ensure_schema_ready()` 会先执行
        一条普通 SELECT（`SELECT 1 FROM user_deletions LIMIT 1`），**它建立了读视图**；
        随后 `lock_all_users()` 等到并发的删除 `start()` 提交后，
        `has_active` 仍用那个旧快照 → 看不到刚创建的任务 →
        CRITICAL-2「删除中的账号不得被恢复 / 改权限」被绕过。

        锁定读（FOR UPDATE）绕过快照、读最新已提交数据，且调用方此时已持有
        `users` 全表行锁，与删除任务的创建天然串行化。
        """
        stmt = (
            select(UserDeletion.id)
            .where(
                UserDeletion.user_id == user_id,
                UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
            )
            .order_by(UserDeletion.id.desc())
            .limit(1)
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def create_task(
        self,
        *,
        user_id: int,
        username: str,
        payload: dict,
        owner_token: str | None = None,
    ) -> UserDeletion:
        task = UserDeletion(
            user_id=user_id,
            username=username,
            status=STATUS_IN_PROGRESS,
            payload=payload,
            owner_token=owner_token,
        )
        # 并发创建第二个未完成任务时，active_lock 唯一约束在此抛 IntegrityError
        # （由 AccountDeletionService.start 翻译成 409）。
        return await self.add(task)

    async def claim_task(self, task_id: int, owner_token: str) -> bool:
        """CAS 抢占执行权：只有未完成任务且令牌空闲/属于自己时可抢占。

        返回 True 表示抢占成功（本执行者获得独占处理权）；
        False 表示任务已完成或被其他执行者持有。
        """
        stmt = (
            update(UserDeletion)
            .where(
                UserDeletion.id == task_id,
                UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
                or_(
                    UserDeletion.owner_token.is_(None),
                    UserDeletion.owner_token == owner_token,
                ),
            )
            .values(owner_token=owner_token, status=STATUS_IN_PROGRESS)
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def release_owner(self, task_id: int, owner_token: str) -> bool:
        """缺口三：仅当 owner_token 仍属于当前执行者时释放令牌。

        返回是否真的释放。旧执行者令牌已被新执行者接管时返回 False，
        避免旧执行者清空新执行者的令牌。
        """
        stmt = (
            update(UserDeletion)
            .where(
                UserDeletion.id == task_id,
                UserDeletion.owner_token == owner_token,
                UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
            )
            .values(owner_token=None)
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def reset_owner(self, task: UserDeletion, owner_token: str | None = None) -> None:
        """释放或替换执行者令牌（重试路径复用任务时兜底清理崩溃执行者的残留）。

        在 start() 的全表行锁窗口内调用，天然串行化。传 owner_token 时直接
        写入新执行者令牌，避免"释放后被旧执行者重新抢占"的窗口。
        """
        stmt = (
            update(UserDeletion)
            .where(UserDeletion.id == task.id)
            .values(owner_token=owner_token)
            .execution_options(synchronize_session=False)
        )
        await self.db.execute(stmt)

    async def get_owner_token(self, task_id: int) -> str | None:
        """读取任务当前 owner_token（用于 start 后回传真实执行者令牌）。"""
        row = (await self.db.execute(
            select(UserDeletion.owner_token).where(UserDeletion.id == task_id)
        )).scalar_one_or_none()
        return row

    async def mark_stage(self, task: UserDeletion, stage: str) -> None:
        """记录“即将执行/刚完成”的阶段；与窗口事务的 commit 配合形成进度点。"""
        task.stage = stage
        await self.db.flush()

    async def mark_failed(self, task: UserDeletion, stage: str, error_type: str) -> None:
        """失败留痕（ORM 版，对象属性未过期时使用）。

        🔴 不修改 task.stage —— stage 表示“上一个成功阶段”，
        重试时从该阶段的下一阶段继续；若把 stage 改成失败阶段，
        重试会跳过它，导致清理永久缺口。
        成功抢占过执行权的失败路径同时释放 owner_token，允许任何执行者重试。
        """
        task.status = STATUS_FAILED
        task.last_error = f"{stage}:{error_type}"[:200]
        task.attempts += 1
        task.owner_token = None
        await self.db.flush()

    async def mark_failed_by_id(
        self, task_id: int, stage: str, error_type: str,
        owner_token: str | None = None,
    ) -> bool:
        """失败留痕（Core 版，删除窗口回滚后使用）。

        缺口三：CAS 校验 task_id + owner_token + 未完成状态，rowcount 判断所有权。
          - 传 owner_token 时：只有令牌仍属于本执行者才写入；被新执行者接管则
            返回 False，旧执行者不能覆盖新执行者状态。
          - 不传令牌时保持旧语义（quiesce 路径尚未 claim，无令牌）。
        """
        where = [
            UserDeletion.id == task_id,
            UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
        ]
        if owner_token is not None:
            where.append(UserDeletion.owner_token == owner_token)
        stmt = (
            update(UserDeletion)
            .where(*where)
            .values(
                status=STATUS_FAILED,
                # stage 不动：它表示“上一个成功阶段”（见 mark_failed 说明）。
                last_error=f"{stage}:{error_type}"[:200],
                attempts=UserDeletion.attempts + 1,
                owner_token=None,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self.db.execute(stmt)
        return bool(result.rowcount == 1)

    async def has_owner(self, task_id: int, owner_token: str) -> bool:
        """缺口三：执行中途复查所有权是否仍有效（finalize 前调用）。

        rowcount 语义：只有任务仍为未完成状态且令牌匹配才算仍持有执行权。
        """
        stmt = select(UserDeletion.id).where(
            UserDeletion.id == task_id,
            UserDeletion.owner_token == owner_token,
            UserDeletion.status.in_(ACTIVE_LOCK_STATUSES),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def mark_completed(self, task: UserDeletion) -> None:
        task.status = STATUS_COMPLETED
        task.stage = STAGE_DONE
        task.last_error = None
        task.owner_token = None
        await self.db.flush()
