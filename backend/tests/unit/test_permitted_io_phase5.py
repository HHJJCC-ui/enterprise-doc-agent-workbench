"""第五阶段 MEDIUM-3：取消后线程池写入仍持许可，直到线程真正结束。"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from app.services import write_gate
from app.services.deletion_fence import DeletionFencedError
from app.services.permitted_io import run_in_thread_permitted


@pytest.fixture(autouse=True)
def _reset_gate():
    write_gate.reset_for_test()
    yield
    write_gate.reset_for_test()


def _run(coro):
    return asyncio.run(coro)


def test_cancel_keeps_permit_until_thread_finishes(tmp_path):
    async def scenario():
        target = tmp_path / "delayed.txt"
        started = threading.Event()

        def work():
            started.set()
            time.sleep(0.3)          # 模拟真实落盘 / 写向量
            target.write_text("written", encoding="utf-8")

        task = asyncio.create_task(run_in_thread_permitted(7, work))
        await asyncio.sleep(0.05)
        assert started.is_set()

        task.cancel()                 # 模拟请求任务被取消
        await asyncio.sleep(0.05)
        # 取消已经发生，但线程还在跑 → 许可必须仍被持有
        assert write_gate.active_count(7) == 1
        assert await write_gate.drain(7, 0.05) is False

        with pytest.raises(asyncio.CancelledError):
            await task

        # 线程结束后许可才释放，文件已经写完
        assert write_gate.active_count(7) == 0
        assert target.read_text(encoding="utf-8") == "written"

    _run(scenario())


def test_thread_exception_propagates_and_releases_permit():
    async def scenario():
        def boom():
            raise ValueError("thread failed")

        with pytest.raises(ValueError):
            await run_in_thread_permitted(8, boom)
        assert write_gate.active_count(8) == 0

    _run(scenario())


def test_closed_gate_rejects_before_thread_starts():
    async def scenario():
        called = []
        write_gate.close(9)
        with pytest.raises(DeletionFencedError):
            await run_in_thread_permitted(9, lambda: called.append(1))
        assert called == []

    _run(scenario())


def test_drain_succeeds_only_after_thread_exit(tmp_path):
    async def scenario():
        target = tmp_path / "x.txt"
        started = threading.Event()

        def work():
            started.set()
            time.sleep(0.2)
            target.write_text("x", encoding="utf-8")

        task = asyncio.create_task(run_in_thread_permitted(10, work))
        await asyncio.sleep(0.05)
        assert started.is_set()
        assert await write_gate.drain(10, 0.05) is False
        await task
        assert await write_gate.drain(10, 1.0) is True
        assert target.exists()

    _run(scenario())
