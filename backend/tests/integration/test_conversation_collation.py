"""真实 MySQL：Checkpointer JSON_TABLE 与 checkpoint 表 collation 不一致时的回归。

🔴 只允许在名字包含 `test` 的隔离数据库运行：
       COLLATION_TEST=1 DB_DATABASE=<..._test> pytest ...
   未设置环境变量时跳过。测试会临时把测试库的 checkpoint 表改成
   utf8mb4_unicode_ci，以复现新安装数据库的默认结构；真实库禁止运行。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import uuid
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.mysql import base as mysql_base
from sqlalchemy import delete, select, text

from app.api.dependencies import get_current_user
from app.db import checkpointer as cp
from app.db.checkpointer import ensure_checkpoint_sql_patched
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.models.conversation import Conversation
from app.models.user import User

pytestmark = pytest.mark.integration

if os.getenv("COLLATION_TEST") != "1":
    pytest.skip("未设置 COLLATION_TEST=1", allow_module_level=True)


async def _assert_test_db() -> str:
    async with AsyncSessionLocal() as session:
        name = (await session.execute(text("SELECT DATABASE()"))).scalar()
    if not name or "test" not in name.lower():
        pytest.skip(f"拒绝在非测试数据库运行：{name}")
    return name


async def _scenario(checkpoint_collation: str) -> None:
    await engine.dispose()
    try:
        name = await _assert_test_db()
        assert "test" in name.lower()

        await cp.init_pool()
        await cp.setup_checkpoint_tables()

        # 模拟新安装库：checkpoint 表随数据库默认继承 unicode_ci，
        # 而 JSON_TABLE 的 channel 列是 0900_ai_ci（修复前 1267 的触发条件）。
        async with cp._pool.acquire() as conn:
            async with conn.cursor() as cur:
                for table in (
                    "checkpoints", "checkpoint_blobs",
                    "checkpoint_writes", "checkpoint_migrations",
                ):
                    await cur.execute(
                        f"ALTER TABLE `{table}` CONVERT TO CHARACTER SET utf8mb4 "
                        f"COLLATE {checkpoint_collation}"
                    )
                await cur.execute(
                    "SELECT TABLE_NAME,TABLE_COLLATION FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME LIKE 'checkpoint%%'"
                )
                collations = dict(await cur.fetchall())
                assert collations["checkpoint_blobs"] == checkpoint_collation

        # ALTER 后必须强制刷新补丁目标，让派生列 COLLATE 匹配实际列排序规则
        await ensure_checkpoint_sql_patched(force_refresh=True)

        async def assert_index_plan(thread_id: str) -> None:
            where = (
                "WHERE thread_id = %(thread_id)s "
                "AND checkpoint_ns_hash = UNHEX(MD5(''))"
            )
            query = (
                mysql_base.SELECT_SQL.replace("{WHERE}", where)
                + " ORDER BY checkpoint_id DESC LIMIT 1"
            )
            async with cp._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("EXPLAIN FORMAT=JSON " + query, {"thread_id": thread_id})
                    plan = json.loads((await cur.fetchone())[0])

            blob_nodes: list[dict] = []
            def walk(value):
                if isinstance(value, dict):
                    if value.get("table_name") == "checkpoint_blobs":
                        blob_nodes.append(value)
                    for child in value.values():
                        walk(child)
                elif isinstance(value, list):
                    for child in value:
                        walk(child)
            walk(plan)

            assert blob_nodes, "EXPLAIN 未包含 checkpoint_blobs 节点"
            for node in blob_nodes:
                # 🔴 真正必须成立的不变量：checkpoint_blobs **绝不全表扫描**。
                #    key_columns 是否包含 channel/version 后两段取决于优化器统计
                #    （实测：行数不同时会在两列/四列之间变化，静态补丁与动态补丁
                #    的 EXPLAIN 对照见 §2.46 记录），不能当成硬断言；
                #    1267 修复本身由上面的消息接口断言覆盖。
                assert node.get("access_type") != "ALL", node
                assert node.get("index_name"), node

        async def seed_blob_rows(thread_id: str, count: int) -> None:
            """给 checkpoint_blobs 灌入合成行。

            🔴 为什么要灌：EXPLAIN 的索引选择依赖表统计信息。刚建好且只有
               一两行的表上，优化器选全表扫描是**正确行为**，会让断言的
               结果取决于测试运行顺序。灌入固定行数后断言才可复现。
            """
            async with cp._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.executemany(
                        "INSERT INTO checkpoint_blobs "
                        "(thread_id, checkpoint_ns, channel, version, `type`, `blob`, checkpoint_ns_hash) "
                        "VALUES (%s, '', %s, %s, 'json', NULL, UNHEX(MD5(''))) "
                        "ON DUPLICATE KEY UPDATE `type` = VALUES(`type`)",
                        [
                            (thread_id, f"seed_channel_{i}", f"{i}.0")
                            for i in range(count)
                        ],
                    )

        async def assert_index_plan_with_data(thread_id: str) -> None:
            await seed_blob_rows(thread_id, 64)
            await assert_index_plan(thread_id)

        prefix = f"collation_{uuid.uuid4().hex[:8]}_"
        async with AsyncSessionLocal() as session:
            u1 = User(username=prefix + "u1", password_hash="x", is_admin=False, is_active=True)
            u2 = User(username=prefix + "u2", password_hash="x", is_admin=False, is_active=True)
            session.add_all([u1, u2])
            await session.commit()
            await session.refresh(u1)
            await session.refresh(u2)

            c1 = Conversation(user_id=u1.id, thread_id=f"u{u1.id}:{uuid.uuid4().hex[:16]}", title="有消息")
            c2 = Conversation(user_id=u2.id, thread_id=f"u{u2.id}:{uuid.uuid4().hex[:16]}", title="别人的会话")
            c3 = Conversation(user_id=u1.id, thread_id=f"u{u1.id}:{uuid.uuid4().hex[:16]}", title="空会话")
            session.add_all([c1, c2, c3])
            await session.commit()
            for obj in (c1, c2, c3):
                await session.refresh(obj)
            uid, cid1, cid2, cid3 = u1.id, c1.id, c2.id, c3.id
            thread1 = c1.thread_id
            thread2 = c2.thread_id
            thread3 = c3.thread_id

        config = {"configurable": {"thread_id": thread1, "checkpoint_ns": ""}}
        async with cp.checkpointer_ctx() as saver:
            await saver.aput(
                config,
                {
                    "v": 1,
                    "id": uuid.uuid4().hex,
                    "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "channel_values": {
                        "messages": [
                            HumanMessage(content="你好", id="m1"),
                            AIMessage(content="收到", id="m2"),
                        ]
                    },
                    "channel_versions": {"messages": "1"},
                    "versions_seen": {},
                    "pending_sends": [],
                },
                {},
                {"messages": "1"},
            )

        await assert_index_plan_with_data(thread1)

        app.dependency_overrides.clear()
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=uid, username="collation_u1", is_admin=False, is_active=True
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 修复前这里会 500（1267）；现在必须返回真实消息
            r = await client.get(f"/api/v1/conversations/{cid1}/messages?limit=1")
            assert r.status_code == 200, r.text
            assert r.json() == [{"id": "m2", "role": "assistant", "content": "收到"}]

            r_all = await client.get(f"/api/v1/conversations/{cid1}/messages?limit=50")
            assert r_all.status_code == 200
            assert [m["role"] for m in r_all.json()] == ["user", "assistant"]

            # 空会话保持原有空数组语义
            r_empty = await client.get(f"/api/v1/conversations/{cid3}/messages?limit=50")
            assert r_empty.status_code == 200 and r_empty.json() == []

            # 跨用户不可读
            r_cross = await client.get(f"/api/v1/conversations/{cid2}/messages?limit=50")
            assert r_cross.status_code == 404

            # 不存在会话保持 404
            r_missing = await client.get("/api/v1/conversations/999999/messages?limit=50")
            assert r_missing.status_code == 404

        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(User).where(User.username.like(prefix + "%")))
            await session.commit()
    finally:
        app.dependency_overrides.clear()
        await cp.close_pool()
        await engine.dispose()


@pytest.mark.parametrize("checkpoint_collation", [
    "utf8mb4_unicode_ci",
    "utf8mb4_0900_ai_ci",
])
def test_messages_api_works_with_checkpoint_collation(checkpoint_collation: str) -> None:
    asyncio.run(_scenario(checkpoint_collation))
