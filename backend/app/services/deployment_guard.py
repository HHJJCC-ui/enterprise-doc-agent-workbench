"""永久删除的单 Worker 部署守卫（第四阶段：多 Worker fail closed）。

第三轮审计指出 deletion_fence / write_gate 都是进程内注册表，
多 Worker / 多实例部署下另一个进程无法感知，写入隔离失效。

本模块在运行期检测"当前进程是否为受支持的多 Worker 配置"：
  - 通过 `WEB_CONCURRENCY` / `UVICORN_WORKERS` 环境变量，以及
    `sys.argv` 中的 `--workers N` 检测；
  - 一旦检测到多 Worker，**永久删除接口直接 fail closed（503）**，
    绝不在不安全的前提下执行删除；
  - 检测不到仍视为单 Worker（与当前 Dockerfile/compose 的实际配置一致）。

注意：这是"最小必要的 fail closed"，不是跨进程分布式锁。
默认部署是单 Worker（Dockerfile CMD 无 --workers、compose 单副本）；
本守卫保证：当运维改成多 Worker 时，删除功能自动停用而非静默不安全运行。
"""
from __future__ import annotations

import os
import sys

from app.services.admin_service import AdminOperationError

_WORKER_ENV_VARS = ("WEB_CONCURRENCY", "UVICORN_WORKERS")
# 任何“明确不安全”的配置都返回 2，触发 503；不使用异常，保持纯函数可测。
_UNSAFE_WORKERS = 2


def _parse_positive_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _argv_worker_values() -> list[int | None]:
    """解析命令行中的所有 --workers 值；出现但无法解析时返回 None 项。"""
    values: list[int | None] = []
    argv = list(sys.argv)
    for i, token in enumerate(argv):
        if token == "--workers" and i + 1 < len(argv):
            values.append(_parse_positive_int(argv[i + 1]))
        elif token.startswith("--workers="):
            values.append(_parse_positive_int(token.split("=", 1)[1]))
    return values


def detected_worker_count() -> int:
    """返回检测到的最大 Worker 数；无法确定时返回 1（单 Worker 默认）。

    🔴 第五阶段 MEDIUM-2：
      - 环境变量与命令行**同时**解析，取最大值，绝不允许较小的环境变量
        掩盖 `--workers 4`；
      - 任一来源显式设置但无法解析（如 "abc" / 0）→ fail closed（返回 2）；
      - 多个来源矛盾时以最大值为准（更保守）。
    """
    counts: list[int] = []
    for name in _WORKER_ENV_VARS:
        raw = os.getenv(name)
        if raw is None or not str(raw).strip():
            continue
        n = _parse_positive_int(raw)
        if n is None:
            return _UNSAFE_WORKERS
        counts.append(n)
    for n in _argv_worker_values():
        if n is None:
            return _UNSAFE_WORKERS
        counts.append(n)
    return max(counts) if counts else 1


def ensure_single_worker() -> None:
    """永久删除前置守卫：多 Worker 配置下 fail closed（503）。"""
    n = detected_worker_count()
    if n > 1:
        raise AdminOperationError(
            503,
            "永久删除要求单 Worker 部署，检测到多 Worker 配置，已安全停用该功能",
        )


async def ensure_deletion_allowed() -> None:
    """永久删除的统一部署守卫：单 Worker + 单实例命名锁。

    🔴 第五阶段 MEDIUM-1：仅靠 Worker 参数检测不到“多个容器各跑一个 Worker”。
       MySQL 命名锁提供真实的跨进程单实例保护；未持锁实例一律 503。
    """
    from app.services import instance_guard

    ensure_single_worker()
    if not await instance_guard.is_instance_leader():
        raise AdminOperationError(
            503,
            "永久删除要求单实例部署，当前实例未持有单实例锁，已安全停用该功能",
        )
