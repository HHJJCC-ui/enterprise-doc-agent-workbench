"""阶段五联动：DEL × AGT × DEL-06 领导权守卫。

本轮 DEL-06 的恢复语义必须与账号永久删除联动：
  · 实例失去 MySQL 单实例锁后，**已经开始的删除任务**也不能继续执行
    A 段隔离 / B 段外部清理 / C 段物理删除；
  · 失败必须走统一留痕路径（LeaderLockLost），任务保持可重试；
  · 未初始化（单测 / 嵌入式）时不引入数据库依赖，保持原有测试兼容。
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import instance_guard
from app.services import account_deletion_service as del_mod
from app.services.account_deletion_service import (
    LeaderLockLost,
    _StageFailure,
    _ensure_instance_leader,
)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_guard():
    instance_guard.reset_for_test()
    yield
    instance_guard.reset_for_test()


def test_leader_present_allows_destructive_stage(monkeypatch):
    async def _leader():
        return True

    monkeypatch.setattr(instance_guard, "is_instance_leader", _leader)
    _run(_ensure_instance_leader("milvus"))  # 不抛异常即通过


@pytest.mark.parametrize("stage", ["isolate", "evidence", "milvus", "files", "redis", "checkpoint", "mysql"])
def test_leader_lost_blocks_each_destructive_stage(monkeypatch, stage):
    async def _not_leader():
        return False

    monkeypatch.setattr(instance_guard, "is_instance_leader", _not_leader)
    with pytest.raises(_StageFailure) as info:
        _run(_ensure_instance_leader(stage))
    assert info.value.stage == stage
    assert isinstance(info.value.cause, LeaderLockLost)
    # 留痕写入的是脱敏类型名 → 管理员按类型即可判断"失去领导权"。
    assert type(info.value.cause).__name__ == "LeaderLockLost"


def test_uninitialized_guard_keeps_unit_test_compatibility():
    """未经过 lifespan 时不连数据库，也不阻断既有删除测试。"""
    assert instance_guard._initialized is False
    _run(_ensure_instance_leader("isolate"))  # 不应抛异常


def test_deployment_guard_refuses_deletion_without_leader(monkeypatch):
    """DEL×DEL-06：start() 前的统一守卫同样拒绝无领导权实例。"""
    from app.services import deployment_guard

    async def _not_leader():
        return False

    monkeypatch.setattr(instance_guard, "is_instance_leader", _not_leader)
    monkeypatch.setattr(deployment_guard, "detected_worker_count", lambda: 1)

    with pytest.raises(Exception) as info:
        _run(deployment_guard.ensure_deletion_allowed())
    assert getattr(info.value, "status_code", None) == 503


def test_stage_failure_carries_stage_for_retry_ledger():
    """错误类型可落库、阶段可定位，满足"从失败阶段重试"。"""
    failure = _StageFailure("checkpoint", LeaderLockLost())
    assert failure.stage == "checkpoint"
    assert "LeaderLockLost" in type(failure.cause).__name__
    assert del_mod._STAGE_INDEX["checkpoint"] > 0
