import asyncio

import pytest

from app.db import checkpointer as C


def test_init_pool_is_idempotent(monkeypatch):
    created = []

    class FakePool:
        def close(self): pass
        async def wait_closed(self): pass

    async def fake_create_pool(**kwargs):
        created.append(kwargs)
        return FakePool()

    monkeypatch.setattr(C.aiomysql, "create_pool", fake_create_pool)
    monkeypatch.setattr(C, "_pool", None)

    async def scenario():
        p1 = await C.init_pool()
        p2 = await C.init_pool()
        assert p1 is p2
        return p1

    asyncio.run(scenario())
    assert len(created) == 1
    assert created[0]["autocommit"] is True
    assert created[0]["charset"] == "utf8mb4"
    asyncio.run(C.close_pool())


def test_close_pool_is_safe_when_unset(monkeypatch):
    monkeypatch.setattr(C, "_pool", None)
    asyncio.run(C.close_pool())          # 不抛异常即可
    asyncio.run(C.close_pool())


def test_fallback_when_no_lifespan(monkeypatch):
    """ASGITransport 不跑 lifespan，_pool 为 None 时必须能退回单连接。"""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_from_conn_string(url):
        assert url.startswith("mysql://")
        yield "SAVER"

    monkeypatch.setattr(C.AIOMySQLSaver, "from_conn_string", staticmethod(fake_from_conn_string))
    monkeypatch.setattr(C, "_pool", None)

    async def scenario():
        async with C.checkpointer_ctx() as saver:
            return saver

    assert asyncio.run(scenario()) == "SAVER"
