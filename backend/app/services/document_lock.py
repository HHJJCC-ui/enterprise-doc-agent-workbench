"""进程内文档级互斥锁（RAG-01）。

为什么需要它
---------------------------------------
    删除与重新索引 / 更新针对同一篇文档时，即使数据库 CAS 能保证
    「状态不被互相覆盖」，也挡不住**外部副作用的交错**：

        重新索引：读文档 → 切块 → add_documents（写向量）
        删除：    标记 deleting → 删向量 → 删行

    如果两者交错，重新索引可能在「删除已经删完向量」之后把向量重新写回去，
    留下一批数据库里已经不存在的孤儿向量，而且它们仍然可被检索。

    文档级锁把「同一篇文档的索引写入」与「删除」串行化：
    删除要么等重新索引完整结束再开始，要么先完成、重新索引随后被状态检查拒绝。

边界（必须如实知晓）
---------------------------------------
    - 这是**进程内**锁。项目的单实例约束由
      `app/services/instance_guard.py` 在启动时 fail closed 保证；
    - 数据库 CAS（version / status / delete_token）是跨进程的第二道防线，
      锁失效时仍不会发生状态覆盖或跨用户误删；
    - 锁按 (事件循环, document_id) 建键，测试里每个用例独立事件循环互不干扰。
"""
from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator

_guard = threading.Lock()
_locks: dict[tuple[int, int], asyncio.Lock] = {}


def _lock_for(document_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = (id(loop), int(document_id))
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _locks[key] = lock
        return lock


@asynccontextmanager
async def acquire_async(document_id: int) -> AsyncIterator[None]:
    """取得某篇文档的互斥权；离开 with 块自动释放。"""
    if isinstance(document_id, bool) or not isinstance(document_id, int) or document_id <= 0:
        raise ValueError(f"document_id 必须是正整数，收到 {document_id!r}")
    lock = _lock_for(document_id)
    async with lock:
        yield


def reset_for_test() -> None:
    """仅供测试清理进程内状态。"""
    with _guard:
        _locks.clear()
