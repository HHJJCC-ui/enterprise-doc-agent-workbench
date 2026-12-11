"""进程内用户级写入许可（第四阶段：真正解决"检查后写入"竞争）。

为什么需要它
---------------------------------------
    第三轮审计指出：仅在写入节点调用 `deletion_fence.ensure_writable()`
    是一次性检查 —— 检查通过后到真正落盘 / 建行 / 写向量之间仍有窗口，
    长任务（SSE / Agent）更是可以在 fence 注册后继续写 Checkpointer。

    本模块提供**有状态的写入许可**：
      - 每个会产生用户数据的业务操作进入时 `acquire(user_id)` 取得许可，
        操作安全结束时释放；
      - 永久删除 `close(user_id)` 后**不再发放**新许可，并 `drain()` 等待
        已发放的许可全部退出；
      - drain 超时 → 永久删除失败，绝不进入最终快照 / 外部清理。

    与 `deletion_fence` 的关系：
      - fence 负责"即时拒绝"（新请求 get_current_user 401 + 写入节点抛错）；
      - write_gate 负责"等待在途安全退出"（粗粒度操作锁），
        二者互补，缺一不可。

边界（必须如实知晓）
---------------------------------------
    - 这是**进程内**注册表，只在单 Worker 部署下提供完整保证；
      多 Worker 由 `deployment_guard` fail closed，不假装安全。
    - 许可本身不参与 MySQL 事务，它是"没有在途写入者"的运行时证据，
      最终快照只在该证据成立后才采集。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator

from app.services.deletion_fence import DeletionFencedError

logger = logging.getLogger(__name__)


class _Gate:
    __slots__ = ("closed", "holders")

    def __init__(self) -> None:
        self.closed = False
        # permit_id -> 取得时间（单调时钟）；只关心集合与数量。
        self.holders: dict[str, float] = {}


_gates: dict[int, _Gate] = {}
_lock = threading.Lock()


def _gate_for(user_id: int) -> _Gate:
    with _lock:
        gate = _gates.get(int(user_id))
        if gate is None:
            gate = _Gate()
            _gates[int(user_id)] = gate
        return gate


def _enter(user_id: int) -> tuple[_Gate, str]:
    gate = _gate_for(user_id)
    permit = uuid.uuid4().hex
    with _lock:
        if gate.closed:
            raise DeletionFencedError(int(user_id))
        gate.holders[permit] = time.monotonic()
    return gate, permit


def _leave(gate: _Gate, permit: str) -> None:
    with _lock:
        gate.holders.pop(permit, None)


@contextmanager
def acquire(user_id: int) -> Iterator[str]:
    """取得写入许可，返回一个 permit_id；离开 with 块自动释放。

    🔴 门已关闭时抛 `DeletionFencedError`（路由层转 409），
       调用方绝不能吞掉它伪装成功。
    """
    gate, permit = _enter(user_id)
    try:
        yield permit
    finally:
        _leave(gate, permit)


@asynccontextmanager
async def acquire_async(user_id: int) -> AsyncIterator[str]:
    """异步版本：覆盖跨 await 的长任务（SSE / Agent / 上传 / 索引）。

    🔴 必须在**任何写入之前**取得许可，覆盖到写入安全结束；
       这样删除方 close() + drain() 才有意义 —— 许可在，说明还有写入者。
    """
    gate, permit = _enter(user_id)
    try:
        yield permit
    finally:
        _leave(gate, permit)


def close(user_id: int) -> None:
    """关闭新写入许可（永久删除 start 提交成功后调用）。幂等。"""
    gate = _gate_for(user_id)
    with _lock:
        gate.closed = True


def open(user_id: int) -> None:
    """重新开放写入许可（永久删除终态后调用）。

    用户行此时或已物理删除（新请求 401）、或保持停用待安全重试；
    开放只影响进程内注册表，不绕过 get_current_user 的 is_active 校验。
    """
    gate = _gate_for(user_id)
    with _lock:
        gate.closed = False


def is_closed(user_id: int) -> bool:
    gate = _gate_for(user_id)
    with _lock:
        return gate.closed


def active_count(user_id: int) -> int:
    gate = _gate_for(user_id)
    with _lock:
        return len(gate.holders)


def active_ids(user_id: int) -> set[str]:
    gate = _gate_for(user_id)
    with _lock:
        return set(gate.holders)


async def drain(user_id: int, timeout: float, poll: float = 0.05) -> bool:
    """等待该用户已发放的写入许可全部退出。

    返回 True 表示已排空（可以采集最终快照）；
    False 表示超时（永久删除必须 fail closed，不得清理）。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    inflated = False
    while True:
        n = active_count(user_id)
        if n == 0:
            if inflated:
                logger.info("写入许可已排空 | user_id=%s", user_id)
            return True
        if not inflated:
            logger.warning("永久删除等待写入许可退出 | user_id=%s holders=%d", user_id, n)
            inflated = True
        if loop.time() >= deadline:
            logger.warning("写入许可等待超时 | user_id=%s holders=%d", user_id, n)
            return False
        await asyncio.sleep(poll)


def reset_for_test(user_id: int | None = None) -> None:
    """仅供测试清理进程内状态。"""
    with _lock:
        if user_id is None:
            _gates.clear()
        else:
            _gates.pop(int(user_id), None)
