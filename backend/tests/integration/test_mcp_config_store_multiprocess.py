"""MCP ConfigStore 的真实多进程并发与进程崩溃锁释放测试。

🔴 这是真实 OS 进程测试；不是 asyncio task / mock。
    Windows 使用 msvcrt 文件锁，POSIX 使用 fcntl.flock。
    只允许在 pytest tmp_path 中写文件。
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import sys
import traceback
from pathlib import Path

import pytest

from app.mcp.config_store import (
    ConfigStoreError,
    McpConfigStore,
    _FileLock,
)

pytestmark = pytest.mark.integration


def _raw(name: str) -> dict:
    return {
        "name": name,
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
    }


def _add_worker(path: str, name: str, barrier, errors) -> None:
    try:
        barrier.wait(timeout=15)
        asyncio.run(McpConfigStore(path).add(_raw(name)))
        errors.put("")
    except BaseException as exc:
        errors.put(f"{name}: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")


def _remove_worker(path: str, name: str, barrier, errors) -> None:
    try:
        barrier.wait(timeout=15)
        asyncio.run(McpConfigStore(path).remove(name))
        errors.put("")
    except BaseException as exc:
        errors.put(f"remove {name}: {type(exc).__name__}: {exc}")


def _list_worker(path: str, barrier, errors) -> None:
    try:
        barrier.wait(timeout=15)
        McpConfigStore(path).load_raw_checked()
        errors.put("")
    except BaseException as exc:
        errors.put(f"list: {type(exc).__name__}: {exc}")


def _drain(queue) -> list[str]:
    messages = []
    while not queue.empty():
        message = queue.get(timeout=5)
        if message:
            messages.append(message)
    return messages


def _lock_holding_worker(path: str, ready, stop) -> None:
    with _FileLock(Path(path), timeout=5):
        ready.set()
        stop.wait(timeout=15)


def _start_processes(context, target, args_list):
    processes = [context.Process(target=target, args=args) for args in args_list]
    for process in processes:
        process.start()
    return processes


def _join(processes, timeout=30):
    for process in processes:
        process.join(timeout)
    return [process.exitcode for process in processes]


def test_multiple_processes_do_not_lose_concurrent_adds(tmp_path):
    path = tmp_path / "mcp_servers.json"
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    errors = context.Queue()
    names = ["server_a", "server_b", "server_c", "server_d"]
    processes = _start_processes(
        context, _add_worker, [(str(path), name, barrier, errors) for name in names]
    )

    exitcodes = _join(processes)
    worker_errors = _drain(errors)
    assert worker_errors == [], worker_errors
    assert all(code == 0 for code in exitcodes), exitcodes

    store = McpConfigStore(path)
    items, errors = store.load_raw()
    assert errors == []
    assert {item["name"] for item in items} == set(names)
    assert len(items) == 4
    assert len({item["name"] for item in items}) == 4
    # 原子写入成功后只允许留下稳定锁文件，不允许临时文件垃圾
    assert not list(path.parent.glob("mcp_servers.json.tmp.*"))


def test_multiple_processes_can_delete_different_servers(tmp_path):
    path = tmp_path / "mcp_servers.json"
    store = McpConfigStore(path)
    names = ["remove_a", "remove_b", "keep_c", "keep_d"]
    for name in names:
        asyncio.run(store.add(_raw(name)))

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    errors = context.Queue()
    processes = _start_processes(
        context, _remove_worker,
        [(str(path), name, barrier, errors) for name in ("remove_a", "remove_b", "remove_c", "remove_d")],
    )
    exitcodes = _join(processes)
    worker_errors = _drain(errors)
    assert worker_errors == [], worker_errors
    assert all(code == 0 for code in exitcodes), exitcodes

    items, errors = McpConfigStore(path).load_raw()
    assert errors == []
    assert {item["name"] for item in items} == {"keep_c", "keep_d"}


def test_mixed_add_remove_list_is_consistent(tmp_path):
    path = tmp_path / "mcp_servers.json"
    store = McpConfigStore(path)
    for name in ("keep_1", "keep_2", "remove_1", "remove_2"):
        asyncio.run(store.add(_raw(name)))

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(8)
    errors = context.Queue()
    args = [
        (str(path), "new_1", barrier, errors), (str(path), "new_2", barrier, errors),
        (str(path), "remove_1", barrier, errors), (str(path), "remove_2", barrier, errors),
        (str(path), barrier, errors), (str(path), barrier, errors),
        (str(path), barrier, errors), (str(path), barrier, errors),
    ]
    processes = []
    processes += _start_processes(context, _add_worker, args[:2])
    processes += _start_processes(context, _remove_worker, args[2:4])
    processes += _start_processes(context, _list_worker, args[4:])
    exitcodes = _join(processes)
    worker_errors = _drain(errors)
    assert worker_errors == [], worker_errors
    assert all(code == 0 for code in exitcodes), exitcodes

    items, file_errors = McpConfigStore(path).load_raw()
    assert file_errors == []
    assert {item["name"] for item in items} == {"keep_1", "keep_2", "new_1", "new_2"}


def test_process_exit_releases_os_file_lock(tmp_path):
    path = tmp_path / "mcp_servers.json"
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    stop = context.Event()
    holder = context.Process(
        target=_lock_holding_worker, args=(str(path), ready, stop)
    )
    holder.start()
    assert ready.wait(timeout=15), "持锁进程未就绪"

    # 持锁进程仍存活时，另一个进程必须在超时后收到明确错误，不得误判永久占用。
    store = McpConfigStore(path)
    with pytest.raises(ConfigStoreError) as exc:
        with _FileLock(path, timeout=0.1):
            pass
    assert "锁" in str(exc.value)

    stop.set()
    holder.terminate()
    holder.join(timeout=15)

    # OS 锁必须随进程退出释放；遗留 lock 文件不是永久锁。
    asyncio.run(store.add(_raw("after-crash")))
    items, errors = store.load_raw()
    assert errors == []
    assert [item["name"] for item in items] == ["after-crash"]
    assert not list(path.parent.glob("mcp_servers.json.tmp.*"))
