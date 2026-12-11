"""工具权限的真实数据库验证（需要 MySQL，默认跳过）。

单元测试只能证明「user_id 被传下去了」，
这里证明「Repository 真的按 user_id 过滤」。

🔴 所有数据库操作放在同一个协程里完成：
   同一个 AsyncEngine 跨多个 asyncio.run() 复用会报
   'NoneType' object has no attribute 'send'（Windows + aiomysql 特性）。
"""
import asyncio
import json

import pytest
from sqlalchemy import select

from app.agent import tools as T
from app.db.session import AsyncSessionLocal
from app.models.document import Document


@pytest.mark.integration
def test_real_db_ownership_isolation() -> None:
    async def scenario():
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Document.id, Document.user_id).limit(1)
            )
            row = result.first()

        if row is None:
            return None

        doc_id, owner = row
        # 两个调用都在这一个协程里，不跨 Event Loop
        mine = await T._get_document_impl(owner, doc_id)
        other = await T._get_document_impl(owner + 9999, doc_id)
        stranger_again = await T._get_document_impl(owner + 9999, doc_id)
        return mine, other, stranger_again

    result = asyncio.run(scenario())
    if result is None:
        pytest.skip("库里没有文档，无法验证越权隔离")

    mine, other, stranger_again = result
    assert json.loads(mine)["ok"] is True
    assert json.loads(other)["ok"] is False
    # 越权结果必须稳定且与「不存在」一致
    assert other == stranger_again
