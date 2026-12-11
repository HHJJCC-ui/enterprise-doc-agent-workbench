"""用户确认的 interrupt / resume：真实图 + 真实 MCP 子进程。

为什么必须有这一层测试
----------------------
    `interrupt()` 只有在**带 checkpointer 的图里**才有意义。
    直接调工具（单测）走的是"只提示不暂停"的分支，证明不了暂停与恢复。

这里用 MemorySaver + 真实 fake MCP Server 子进程跑一遍：
    第一次 ainvoke → 暂停，拿到中断载荷；
    Command(resume=True) → 工具真的执行；
    Command(resume=False) → 不执行。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Annotated, TypedDict

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command

from app.agent.mcp_tools import build_mcp_tools, hash_tool_arguments
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.mcp.client import McpClient

FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


class _State(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    result: str


def _config(name: str = "fs") -> McpServerConfig:
    return McpServerConfig(
        name=name,
        transport=McpTransportType.STDIO,
        command=sys.executable,
        args=(str(FAKE_SERVER), "--mode", "ok"),
    )


async def _build_graph(client, tool_args: dict, request_id: str = "req-1"):
    """建一个只有一步的图：调用 MCP 工具。"""
    discovery = await client.list_tools()
    tools = build_mcp_tools(
        [(client, discovery)], confirm_request_id=request_id)
    tool = next(t for t in tools if t.name.endswith("read_file"))

    async def call_tool(state: _State) -> dict:
        return {"result": await tool.ainvoke(tool_args)}

    graph = StateGraph(_State)
    graph.add_node("call", call_tool)
    graph.add_edge(START, "call")
    graph.add_edge("call", END)
    return graph.compile(checkpointer=MemorySaver())


# --------------------------------------------------------------------------
# 参数摘要
# --------------------------------------------------------------------------

def test_arguments_hash_is_stable_and_order_independent():
    a = hash_tool_arguments({"path": "/a", "mode": "r"})
    b = hash_tool_arguments({"mode": "r", "path": "/a"})
    assert a == b
    assert len(a) == 16


def test_arguments_hash_changes_with_value():
    """改了参数就必须是不同的摘要 —— 这是"确认后不能偷换参数"的基础。"""
    assert hash_tool_arguments({"path": "/a"}) != hash_tool_arguments({"path": "/etc/passwd"})


# --------------------------------------------------------------------------
# 暂停
# --------------------------------------------------------------------------

def test_tool_pauses_and_exposes_confirmation_payload():
    async def scenario():
        client = McpClient(_config())      # 默认策略 -> CONFIRM
        await client.start()
        try:
            app = await _build_graph(client, {"path": "/tmp/a"})
            cfg = {"configurable": {"thread_id": "t-pause"}}
            await app.ainvoke({}, cfg)

            snapshot = app.get_state(cfg)
            assert snapshot.next                    # 图停在 call 节点
            payloads = [i.value for t in snapshot.tasks for i in t.interrupts]
            assert len(payloads) == 1
            payload = payloads[0]
            assert payload["kind"] == "mcp_tool_confirmation"
            assert payload["request_id"] == "req-1"
            assert payload["qualified_name"] == "fs::read_file"
            assert payload["arguments_hash"] == hash_tool_arguments({"path": "/tmp/a"})
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 恢复：批准
# --------------------------------------------------------------------------

def test_resume_approved_executes_once():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            app = await _build_graph(client, {"path": "/tmp/a"})
            cfg = {"configurable": {"thread_id": "t-approve"}}
            await app.ainvoke({}, cfg)
            assert app.get_state(cfg).next

            final = await app.ainvoke(Command(resume=True), cfg)
            payload = json.loads(final["result"])
            assert payload["ok"] is True
            assert payload["status"] == "success"
            assert "called read_file" in payload["content"]
            # 图已结束，不会再暂停
            assert app.get_state(cfg).next == ()
        finally:
            await client.close()

    asyncio.run(scenario())


def test_resume_approved_does_not_run_twice():
    """恢复完成后再 resume 一次：图已结束，不会重复执行工具。"""
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            app = await _build_graph(client, {"path": "/tmp/a"})
            cfg = {"configurable": {"thread_id": "t-twice"}}
            await app.ainvoke({}, cfg)
            await app.ainvoke(Command(resume=True), cfg)

            # 第二次 resume：没有挂起任务，LangGraph 直接返回当前状态
            again = await app.ainvoke(Command(resume=True), cfg)
            # 结果仍是第一次那条（没有被覆盖成第二条执行记录）
            assert "called read_file" in json.loads(again["result"])["content"]
            assert app.get_state(cfg).next == ()
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 恢复：拒绝
# --------------------------------------------------------------------------

def test_resume_rejected_does_not_execute():
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            app = await _build_graph(client, {"path": "/tmp/a"})
            cfg = {"configurable": {"thread_id": "t-reject"}}
            await app.ainvoke({}, cfg)

            final = await app.ainvoke(Command(resume=False), cfg)
            payload = json.loads(final["result"])
            assert payload["ok"] is False
            assert payload["error_kind"] == "confirmation_rejected"
            # 🔴 关键：拒绝时没有任何执行结果
            assert "content" not in payload
        finally:
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# 恢复时重新校验权限
# --------------------------------------------------------------------------

def test_resume_rechecks_policy_after_pause():
    """暂停期间策略变成 BLOCKED：恢复时必须拒绝，而不是照着旧结论执行。"""
    async def scenario():
        client = McpClient(_config())
        await client.start()
        try:
            app = await _build_graph(client, {"path": "/tmp/a"})
            cfg = {"configurable": {"thread_id": "t-recheck"}}
            await app.ainvoke({}, cfg)
            assert app.get_state(cfg).next

            # 模拟"暂停期间管理员把它拉黑了"
            from app.extensions.models import McpTrustPolicy
            client._policy = McpTrustPolicy(
                trusted=True,
                allowed_tools=("read_file",),
                locally_verified_readonly_tools=("read_file",),
                blocked_tools=("read_file",),
            )

            final = await app.ainvoke(Command(resume=True), cfg)
            payload = json.loads(final["result"])
            assert payload["ok"] is False
            assert payload["error_kind"] == "tool_denied"
            assert "content" not in payload
        finally:
            await client.close()

    asyncio.run(scenario())
