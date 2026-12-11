"""第五阶段 MEDIUM-1/2：Worker 检测取最大值、冲突 fail closed、单实例锁。"""
from __future__ import annotations

import asyncio
import sys

import pytest

from app.services import deployment_guard
from app.services.admin_service import AdminOperationError


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in deployment_guard._WORKER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    yield


def test_default_single_worker():
    assert deployment_guard.detected_worker_count() == 1


def test_env_values(monkeypatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    assert deployment_guard.detected_worker_count() == 1
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert deployment_guard.detected_worker_count() == 4


def test_argv_values(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "1"])
    assert deployment_guard.detected_worker_count() == 1
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "4"])
    assert deployment_guard.detected_worker_count() == 4
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers=4"])
    assert deployment_guard.detected_worker_count() == 4


def test_env_one_does_not_mask_argv_four(monkeypatch):
    """MEDIUM-2 的核心回归：较小环境变量不得掩盖更大的命令行参数。"""
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "4"])
    assert deployment_guard.detected_worker_count() == 4
    with pytest.raises(AdminOperationError) as exc:
        deployment_guard.ensure_single_worker()
    assert exc.value.status_code == 503


def test_invalid_values_fail_closed(monkeypatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "abc")
    assert deployment_guard.detected_worker_count() > 1
    monkeypatch.delenv("WEB_CONCURRENCY")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "abc"])
    assert deployment_guard.detected_worker_count() > 1


def test_conflicting_sources_take_max(monkeypatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    monkeypatch.setenv("UVICORN_WORKERS", "3")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "5"])
    assert deployment_guard.detected_worker_count() == 5


def test_deletion_allowed_requires_instance_leader(monkeypatch):
    async def scenario():
        async def leader_true():
            return True

        async def leader_false():
            return False

        monkeypatch.setattr(
            "app.services.instance_guard.is_instance_leader", leader_true
        )
        await deployment_guard.ensure_deletion_allowed()  # 不抛

        monkeypatch.setattr(
            "app.services.instance_guard.is_instance_leader", leader_false
        )
        with pytest.raises(AdminOperationError) as exc:
            await deployment_guard.ensure_deletion_allowed()
        assert exc.value.status_code == 503

    asyncio.run(scenario())


def test_require_instance_lock_refuses_startup(monkeypatch):
    from app.services import instance_guard

    async def scenario():
        async def acquire_false():
            return False

        monkeypatch.setattr(instance_guard, "acquire_instance_lock", acquire_false)
        with pytest.raises(RuntimeError):
            await instance_guard.require_instance_lock()

    asyncio.run(scenario())


def test_non_leader_instance_rejects_writes_but_allows_reads(monkeypatch):
    """多实例 fail closed：非 leader 的写请求 503，GET 不受影响。"""
    import httpx
    from app.main import app
    from app.services import instance_guard

    async def scenario():
        async def leader_false():
            return False

        monkeypatch.setattr(instance_guard, "is_instance_leader", leader_false)
        monkeypatch.setattr(instance_guard, "_initialized", True)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            write = await client.post(
                "/api/v1/auth/login", json={"username": "u", "password": "p"}
            )
            assert write.status_code == 503
            read = await client.get("/health/live")
            assert read.status_code != 503

    asyncio.run(scenario())
