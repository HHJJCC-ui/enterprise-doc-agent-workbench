"""受写入许可保护的线程池操作（第五阶段 / MEDIUM-3）。

为什么需要
---------------------------------------
    `asyncio.to_thread` / `run_in_threadpool` 的取消只会取消 **await**，
    底层线程无法被杀死，仍会继续写文件 / 写 Milvus。若外层任务被取消后
    立即退出 `write_gate` 上下文，许可会在写入真正完成前释放，删除方的
    `drain()` 会误判“在途操作已退出”，purge 可能在写入之后执行。

本模块的语义
---------------------------------------
    - 进入时取得用户写入许可（gate 关闭则直接拒绝）；
    - 线程未完成前，许可绝不释放；
    - 外层被取消时，等待线程真正结束（可承受重复取消），再重新抛出；
    - 线程永久阻塞 → 许可永久持有 → 删除 quiesce 超时 → fail closed。
      绝不在“线程状态未知”时继续 purge。

边界：许可仍是进程内机制，只在单实例部署下完整（见 deployment_guard）。
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool

from app.services import write_gate


async def run_in_thread_permitted(
    user_id: int,
    func: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """在线程池执行 func，全程持有该用户的写入许可。

    🔴 取消安全：外层任务收到 CancelledError 后，本函数会等待线程结束
       才释放许可，然后重新抛出取消；不会留下“许可已释放但线程还在写”
       的窗口。
    """
    # 使用同步许可上下文：进入/退出都不经过 await，取消不会打断释放逻辑。
    with write_gate.acquire(int(user_id)):
        future = asyncio.ensure_future(run_in_threadpool(func, *args, **kwargs))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # 线程仍在运行：等它真正结束再释放许可。
            # 允许重复取消（每次取消后继续等待），但绝不放宽许可。
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            # 线程的异常不应覆盖原始的取消语义。
            with contextlib.suppress(BaseException):
                future.exception()
            raise
