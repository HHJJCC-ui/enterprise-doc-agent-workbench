"""确认机制端到端集成测试（真实 MySQL + 真实 Checkpointer + 真实 MCP 子进程）。

为什么必须集成
--------------
    暂停依赖三样真东西同时成立：
        1. MySQL 幂等状态机（awaiting_confirmation 真的写进去了）
        2. LangGraph checkpointer（挂起任务真的存在 checkpoint 里）
        3. MCP 子进程（确认后真的执行了一次）
    任何一样用假的，都只能证明"我以为它会这样"。

🔴 所有数据库操作在同一个协程里（Windows + aiomysql 跨事件循环会炸）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import text

from app.agent import nodes as N
from app.agent.mcp_tools import hash_tool_arguments
from app.api.routes import stream as S
from app.db.session import AsyncSessionLocal, engine
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp import registry as registry_module
from app.mcp.registry import McpRegistry
from app.schemas.stream import ConfirmRequest
from app.services.idempotency_service import IdempotencyService

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


class _ToolCallingLLM:
    """第一次调用要求用 MCP 工具；拿到工具结果后给最终答案。

    🔴 用"消息里有没有 ToolMessage"判断，而不是计数器：
       `get_llm()` 每轮都会新建实例，计数器会归零 —— 那样每次都会再要一次工具，
       图会一直循环到 recursion limit，最后拿不到答案。
    """

    def bind_tools(self, tools):  # noqa: ARG002
        return self

    async def ainvoke(self, messages):
        from langchain_core.messages import ToolMessage

        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="已读取文件内容（确认后执行）。")
        return AIMessage(
            content="",
            tool_calls=[{
                "name": "mcp__fs__read_file",
                "args": {"path": "/tmp/e2e"},
                "id": "call-1",
            }],
        )


def _server_config() -> McpServerConfig:
    return McpServerConfig(
        name="fs",
        transport=McpTransportType.STDIO,
        command=sys.executable,
        args=(str(FAKE_SERVER), "--mode", "ok"),
    )


async def _frames(gen):
    """把 SSE 字符串流拆成 (event, data)。"""
    out = []
    async for chunk in gen:
        for block in chunk.split("\n\n"):
            if not block.strip():
                continue
            event, data = "", ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
            out.append((event, json.loads(data) if data else {}))
    return out


async def _db_status(session, request_id: str) -> str:
    return (
        await session.execute(
            text("SELECT status FROM agent_requests WHERE request_id = :r"),
            {"r": request_id},
        )
    ).scalar()


@pytest.mark.integration
def test_pause_then_confirm_end_to_end(monkeypatch) -> None:
    async def scenario():
        # 🔴 先清连接池：前面的测试可能在不同事件循环里建过池
        await engine.dispose(close=False)
        try:
            return await _run(monkeypatch)
        finally:
            await engine.dispose(close=False)

    result = asyncio.run(scenario())
    if result == "skip":
        pytest.skip("库里没有用户，无法验证端到端确认链路")

    paused, approved, rejected = result
    assert paused["confirm_event"] is True
    assert paused["has_answer_frame"] is True
    assert paused["status_after_pause"] == "awaiting_confirmation"
    assert approved["answer"]
    assert approved["status"] == "completed"
    assert rejected["status"] == "cancelled"
    assert rejected["has_answer_frame"] is True


async def _run(monkeypatch):
    async with AsyncSessionLocal() as session:
        # 🔴 AGT-04：工具执行边界会重新确认用户仍然有效，
        #    因此这里必须取一个**未停用**的用户，否则确认链路会被正确拒绝。
        user_id = (await session.execute(text(
            "SELECT id FROM users WHERE is_active = 1 LIMIT 1"
        ))).scalar()
        if user_id is None:
            return "skip"

        # 注册 fake MCP Server；默认策略（三张名单全空）→ 工具必须确认
        reg = McpRegistry()
        reg.register(_server_config(), McpTrustPolicy())
        monkeypatch.setattr(registry_module, "registry", reg)
        monkeypatch.setattr(N, "get_llm", lambda: _ToolCallingLLM())

        svc = IdempotencyService(session)
        thread_id = f"u{user_id}:e2e-{uuid4().hex[:8]}"
        request_id = str(uuid4())

        try:
            claim = await svc.claim(
                user_id=user_id, request_id=request_id,
                thread_id=thread_id, question_hash="h-e2e")
            assert claim.status.value == "claimed"

            # ---------- 1) 跑到暂停 ----------
            frames = await _frames(S._events(
                "读一下 /tmp/e2e", user_id, thread_id,
                request_id=request_id, svc=svc, claim=claim))
            names = [f[0] for f in frames]
            confirm_frames = [d for e, d in frames if e == "confirm"]

            paused = {
                "confirm_event": bool(confirm_frames),
                "has_answer_frame": any(e == "answer" for e in names),
                "status_after_pause": await _db_status(session, request_id),
            }
            assert "done" in names
            if confirm_frames:
                payload = confirm_frames[0]
                assert payload["tool_name"] == "fs::read_file"
                assert payload["confirmation_required"] is True
                assert payload["arguments_hash"]
                # 🔴 MCP-02：非敏感参数现在**必须**出现在事件里 ——
                #    用户要能看清自己批准的是什么。
                assert payload["arguments"]["path"] == "/tmp/e2e"
                # 展示的参数与摘要绑定的是同一份原始参数
                assert payload["arguments_hash"] == hash_tool_arguments({"path": "/tmp/e2e"})

            # ---------- 2) 批准 → 恢复执行 ----------
            monkeypatch.setattr(N, "get_llm", lambda: _ToolCallingLLM())
            resp = await S.chat_confirm(
                ConfirmRequest(thread_id=thread_id, request_id=request_id,
                               approved=True,
                               arguments_hash=confirm_frames[0]["arguments_hash"]),
                _User(user_id), svc=svc)
            out_frames = await _frames(resp.body_iterator)
            answers = [d for e, d in out_frames if e == "answer"]

            approved = {
                "answer": answers[0]["answer"] if answers else "",
                "status": await _db_status(session, request_id),
            }
        finally:
            await session.execute(
                text("DELETE FROM agent_requests WHERE user_id=:u AND thread_id=:t"),
                {"u": user_id, "t": thread_id})
            await session.execute(
                text("DELETE FROM thread_execution WHERE user_id=:u AND thread_id=:t"),
                {"u": user_id, "t": thread_id})
            await session.commit()

        # ---------- 3) 另起一轮：拒绝 ----------
        thread2 = f"u{user_id}:e2e-{uuid4().hex[:8]}"
        request2 = str(uuid4())
        monkeypatch.setattr(N, "get_llm", lambda: _ToolCallingLLM())
        claim2 = await svc.claim(user_id=user_id, request_id=request2,
                                 thread_id=thread2, question_hash="h-e2e2")
        await _frames(S._events("读一下 /tmp/e2e", user_id, thread2,
                                request_id=request2, svc=svc, claim=claim2))

        resp2 = await S.chat_confirm(
            ConfirmRequest(thread_id=thread2, request_id=request2, approved=False),
            _User(user_id), svc=svc)
        frames2 = await _frames(resp2.body_iterator)

        rejected = {
            "status": await _db_status(session, request2),
            "has_answer_frame": any(e == "answer" for e, _ in frames2),
        }
        await session.execute(
            text("DELETE FROM agent_requests WHERE user_id=:u AND thread_id=:t"),
            {"u": user_id, "t": thread2})
        await session.execute(
            text("DELETE FROM thread_execution WHERE user_id=:u AND thread_id=:t"),
            {"u": user_id, "t": thread2})
        await session.commit()

        await reg.close_all()
        return paused, approved, rejected


class _User:
    def __init__(self, uid: int):
        self.id = uid
