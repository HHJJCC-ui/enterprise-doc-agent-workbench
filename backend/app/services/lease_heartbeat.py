"""执行租约心跳（第四阶段 / 缺口二）：由实际执行中的任务持续续租。

为什么需要
---------------------------------------
    idempotency_service 的 LEASE_SECONDS=120 原先只在 claim 时设置一次，
    没有续期；超过 120 秒的长 Agent 任务会让租约过期，quiesce 误判为
    "不在途"而继续清理，导致 Checkpointer 在删除后被写入。

    本模块提供 lease_heartbeat 上下文管理器：
      - 进入时启动后台协程，每隔 LEASE_SECONDS/3 用**独立 session** 续租；
      - 退出时取消协程（任务正常结束 / 取消 / 异常都覆盖）；
      - 心跳失败（执行资格已失效）时记录日志，交由 quiesce 的三态分类判定，
        本模块不吞异常、不伪装成功。

    与 write_gate 的关系：write_gate 负责"有在途写入者"的进程内证据；
    心跳负责"租约不过期 = 执行者确实活着"的 DB 证据。二者共同让 quiesce
    能区分"正在执行 / 已退出 / 租约过期未知"。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import AsyncIterator
from contextlib import asynccontextmanager

from app.db.session import AsyncSessionLocal
from app.repositories.agent_request_repository import AgentRequestRepository
from app.services.idempotency_service import LEASE_SECONDS, IdempotencyService

logger = logging.getLogger(__name__)

# 心跳间隔：租约期的 1/3，保证即使一次心跳失败仍有余量。
_HEARTBEAT_INTERVAL = max(1.0, LEASE_SECONDS / 3.0)


async def _renew_once(record_id: int, owner_id: str, version: int) -> bool:
    """用独立 session 执行一次续租；返回是否仍持有执行资格。"""
    async with AsyncSessionLocal() as session:
        svc = IdempotencyService(session)
        return await svc.renew_lease(
            record_id=record_id, owner_id=owner_id, version=version
        )


@asynccontextmanager
async def lease_heartbeat(
    *, record_id: int | None, owner_id: str | None, version: int | None,
    enabled: bool = True,
) -> AsyncIterator[None]:
    """在长任务执行期间持续续租。参数不全或 enabled=False 时为 no-op。

    🔴 必须由实际执行中的任务持有（进入/退出覆盖真实执行周期），
       这样"心跳在"与"任务在跑"严格对应。
    """
    if not enabled or not (record_id and owner_id and version):
        yield
        return

    stop = asyncio.Event()

    async def _loop() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=_HEARTBEAT_INTERVAL)
                return
            except asyncio.TimeoutError:
                pass
            try:
                ok = await _renew_once(record_id, owner_id, version)
                if not ok:
                    logger.warning(
                        "租约心跳检测到执行资格失效，停止续租 | record_id=%s", record_id
                    )
                    return
            except Exception as exc:  # noqa: BLE001 - 心跳失败不打断业务，quiesce 兜底
                logger.warning(
                    "租约心跳失败 | record_id=%s type=%s", record_id, type(exc).__name__
                )

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
