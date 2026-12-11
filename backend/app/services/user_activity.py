"""用户有效性校验（AGT-04）。

为什么需要
---------------------------------------
    停用用户（非永久删除）只修改数据库 `users.is_active`。
    `get_current_user` 每次请求都会查库，所以**新请求**立刻 401；
    但以下三类**已经在途**的路径不会重新查库：

      1. 已经构造好的 Agent 工具对象（`build_readonly_tools` / `_make_tool`
         的闭包捕获了 user_id）；
      2. 已经进入执行流程的图节点 / ToolNode；
      3. 挂起后通过 `/chat/confirm` 恢复的执行。

    它们只凭创建时捕获的 user_id 继续执行，停用后仍能读写该用户的数据、
    调用外部 MCP 工具。

本模块提供**执行边界**的统一校验：
    - 用户必须存在；
    - 用户必须处于 active 状态；
    - 用户不得处于永久删除隔离区（fence）。

🔴 权威依据是**持久化**的 `users.is_active`（每次执行都查库），
   fence / write_gate 只是进程内的加速与在途拦截，
   **不允许用进程级状态替代持久化用户状态作为唯一权限依据**。

🔴 拒绝必须发生在**调用外部工具之前**，不得先执行再检查。
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.models.user import User
from app.services import deletion_fence

logger = logging.getLogger(__name__)


class UserInactiveError(RuntimeError):
    """用户不存在 / 已停用 / 处于永久删除隔离区；工具执行必须拒绝。

    🔴 调用方必须把它翻译成明确的拒绝结果（工具返回 error / 路由 403），
       绝不能吞掉后继续执行。
    """

    def __init__(self, user_id: int, reason: str) -> None:
        super().__init__(f"用户 {user_id} 当前不可执行该操作（{reason}）")
        self.user_id = user_id
        self.reason = reason


async def ensure_user_active(user_id: int) -> None:
    """在**执行边界**重新确认用户当前有效状态。

    🔴 每次工具执行 / 每次恢复都必须调用，不能只相信创建时捕获的 user_id。

    校验顺序（任一不满足立即抛 `UserInactiveError`）：
      1. 进程内 fence（永久删除隔离区）—— 最快，拦截在途请求；
      2. 数据库 `users.is_active` —— **权威依据**，覆盖进程重启与
         「fence 未注册但用户已停用」的情况。

    🔴 不记录用户名 / 密码 / 令牌；只记 user_id 与原因。
    """
    uid = int(user_id)

    if deletion_fence.is_fenced(uid):
        logger.warning("工具执行被拒绝：用户处于永久删除隔离区 | user_id=%s", uid)
        raise UserInactiveError(uid, "账号正在被永久删除")

    # 权威依据：持久化状态。短会话，不跨工具调用持有连接。
    from app.db.session import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as session:
            is_active = (await session.execute(
                select(User.is_active).where(User.id == uid)
            )).scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001
        # 🔴 无法确认用户状态时必须 fail closed，绝不能放行。
        logger.error("工具执行被拒绝：无法确认用户状态 | user_id=%s type=%s",
                     uid, type(exc).__name__)
        raise UserInactiveError(uid, "无法确认账号状态") from exc

    if is_active is None:
        logger.warning("工具执行被拒绝：用户不存在 | user_id=%s", uid)
        raise UserInactiveError(uid, "账号不存在")
    if not is_active:
        logger.warning("工具执行被拒绝：用户已停用 | user_id=%s", uid)
        raise UserInactiveError(uid, "账号已停用")
