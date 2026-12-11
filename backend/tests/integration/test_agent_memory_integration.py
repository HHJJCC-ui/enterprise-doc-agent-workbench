"""真实 MySQL 持久化（默认跳过）。

证明「写入连接关闭后，另一个连接仍能读到」—— 等价于跨进程。

🔴 自足性：checkpoint 表由应用 lifespan 的 `setup_checkpoint_tables()` 创建；
   集成测试走 ASGI/直接调用不会触发 lifespan，所以在全新测试库上
   本测试必须自己建表（与生产行为一致），否则"表不存在"会掩盖真实结论。

🔴 事件循环：aiomysql 的连接绑定到创建它的那个 loop。
   `asyncio.run()` 每次调用都是新 loop，所以"建池"和"用池"必须放在
   **同一个** `asyncio.run()` 里，否则会拿到一个绑定在已关闭 loop 上的连接
   （表现为 `NoneType object has no attribute 'send'`）。
"""
import asyncio

import pytest
from langchain_core.messages import AIMessage

from app.agent import graph as G
from app.agent import nodes as N
from app.db.checkpointer import close_pool, init_pool, setup_checkpoint_tables


class _FakeLLM:
    async def ainvoke(self, messages):
        return AIMessage(content="集成测试答案")

    def bind_tools(self, tools):
        return self


@pytest.mark.integration
def test_persisted_across_connections(monkeypatch):
    monkeypatch.setattr(N, "get_llm", lambda: _FakeLLM())

    thread_id = "u52:integration"

    async def scenario():
        # 与生产 lifespan 相同的顺序：建池 → 建 checkpoint 表
        await init_pool()
        await setup_checkpoint_tables()
        try:
            await G.run_react_agent("集成测试问题", 52, thread_id)
            # run_react_agent 内部连接已归还池；这里再借一次读 —— 等价于跨进程
            async with G._checkpointer_ctx() as saver:
                graph = G.build_react_graph(52, checkpointer=saver)
                state = await graph.aget_state(
                    {"configurable": {"thread_id": thread_id}})
                return state.values.get("messages", [])
        finally:
            await close_pool()

    msgs = asyncio.run(scenario())
    assert any("集成测试问题" in m.content for m in msgs)
    assert any(m.content == "集成测试答案" for m in msgs)
