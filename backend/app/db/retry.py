"""数据库启动阶段的有限重试（仅 startup 使用）。

设计边界：
    - 只包装"启动时建立连接/建池/建表"这类幂等探测；
    - 不参与请求期事务，不改变业务 SQL 的失败语义；
    - 次数上限 + 递增间隔 + 总等待时间上限三重约束，绝不无限重试；
    - CancelledError 直接透传，避免应用关闭时被重试卡住；
    - 日志只输出异常类型与消息，不输出任何配置值（密码/Key 不在本模块出现）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def retry_db_startup(
    operation: Callable[[], Awaitable[T]],
    *,
    component: str,
    attempts: int,
    initial_delay: float,
    max_delay: float,
    total_timeout: float,
    logger: logging.Logger,
) -> T:
    """执行一个异步启动操作，失败时按指数退避重试。

    返回 operation 的结果；全部失败时抛 RuntimeError（保留原始异常为 __cause__）。
    """
    if attempts < 1:
        raise ValueError("attempts 必须 >= 1")

    deadline = time.monotonic() + total_timeout
    started = time.monotonic()

    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elapsed = time.monotonic() - started
            remaining = deadline - time.monotonic()
            reason = f"{type(exc).__name__}: {exc}"

            if attempt >= attempts or remaining <= 0:
                logger.error(
                    "%s 启动连接失败：%d/%d 次，用时 %.2fs，原因：%s",
                    component, attempt, attempts, elapsed, reason,
                )
                raise RuntimeError(
                    f"{component} 启动连接失败（{attempt}/{attempts} 次，"
                    f"用时 {elapsed:.2f}s）：{reason}"
                ) from exc

            delay = min(initial_delay * (2 ** (attempt - 1)), max_delay, remaining)
            logger.warning(
                "%s 启动连接失败：%d/%d 次，%s；%.2fs 后重试",
                component, attempt, attempts, reason, delay,
            )
            await asyncio.sleep(delay)

    # for 循环必然 return 或 raise；保留兜底防止未来改动引入静默 None。
    raise RuntimeError(f"{component} 启动连接未完成")
