"""确认接口（POST /chat/confirm）与 SSE 暂停载荷的单元测试。

这里用假 svc / 假图验证**路由逻辑**（状态判断、错误码、事件内容）；
真实 MySQL + 真实 checkpointer 的链路见 tests/integration/。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.agent.pending import pending_public_payload, read_pending_confirmation
from app.api.routes import stream as S
from app.schemas.stream import ConfirmRequest
from app.services.idempotency_service import ClaimResult, ClaimStatus


# --------------------------------------------------------------------------
# 1) 暂停载荷：只转发**已脱敏**的参数预览，绝不转发原始参数
# --------------------------------------------------------------------------

def test_pending_payload_hides_raw_arguments():
    """checkpoint 里即使带了**原始** arguments，也绝不能被转发出去。

    🔴 MCP-02：`pending_public_payload` 只读 `arguments_preview`（由
       `redact_tool_arguments` 产出），**不读** `arguments`。所以这里放一个
       "万一有"的原始字段，验证它不会被带出去。
    """
    pending = {
        "kind": "mcp_tool_confirmation",
        "request_id": "req-1",
        "server": "fs",
        "tool": "read_file",
        "qualified_name": "fs::read_file",
        "arguments_hash": "abc123",
        "reason": "需要用户确认",
        # 真实载荷里不会有参数原文，这里放一个"万一有"的字段验证不会被带出去
        "arguments": {"path": "/etc/passwd", "token": "ghp_SECRET"},
    }
    payload = pending_public_payload(
        pending, thread_id="u7:t1", request_id="req-1", expires_at="2026-12-08T00:00:00")

    assert payload["tool_name"] == "fs::read_file"
    assert payload["confirmation_required"] is True
    assert payload["arguments_hash"] == "abc123"
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "ghp_SECRET" not in dumped
    assert "/etc/passwd" not in dumped
    # 没有 arguments_preview 时给出空对象，而不是把原始 arguments 转发出去
    assert payload["arguments"] == {}


def test_pending_payload_forwards_redacted_preview():
    """有 `arguments_preview` 时才转发，且敏感值必须已被脱敏。"""
    pending = {
        "kind": "mcp_tool_confirmation",
        "request_id": "req-1",
        "server": "fs",
        "tool": "read_file",
        "qualified_name": "fs::read_file",
        "arguments_hash": "abc123",
        "reason": "需要用户确认",
        "arguments_preview": {
            "path": "/etc/hosts",
            "token": "***（已脱敏，长度 10）",
        },
    }
    payload = pending_public_payload(
        pending, thread_id="u7:t1", request_id="req-1", expires_at="2026-12-08T00:00:00")

    assert payload["arguments"]["path"] == "/etc/hosts"
    assert payload["arguments"]["token"].startswith("***（已脱敏")
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "ghp_SECRET" not in dumped


def test_pending_payload_ignores_non_dict_preview():
    """`arguments_preview` 不是对象时给空对象，不透传任意结构。"""
    for bad in ("x", 1, ["a"], None, True):
        payload = pending_public_payload(
            {"kind": "mcp_tool_confirmation", "arguments_hash": "h",
             "arguments_preview": bad},
            thread_id="u7:t1", request_id="req-1", expires_at="2026-12-08T00:00:00")
        assert payload["arguments"] == {}, bad


# --------------------------------------------------------------------------
# 2) 从 checkpoint 读挂起信息
# --------------------------------------------------------------------------

def _build_pausing_graph(pause: bool):
    async def node(state):
        if pause:
            value = interrupt({
                "kind": "mcp_tool_confirmation",
                "request_id": "req-1",
                "qualified_name": "fs::read_file",
                "arguments_hash": "h1",
            })
            return {"result": f"resumed={value}"}
        return {"result": "normal"}

    graph = StateGraph(dict)
    graph.add_node("n", node)
    graph.add_edge(START, "n")
    graph.add_edge("n", END)
    return graph.compile(checkpointer=MemorySaver())


def test_read_pending_returns_payload_when_paused():
    async def scenario():
        app = _build_pausing_graph(pause=True)
        cfg = {"configurable": {"thread_id": "t-read"}}
        await app.ainvoke({}, cfg)
        return await read_pending_confirmation(app, "t-read")

    payload = asyncio.run(scenario())
    assert payload is not None
    assert payload["qualified_name"] == "fs::read_file"


def test_read_pending_returns_none_when_finished():
    async def scenario():
        app = _build_pausing_graph(pause=False)
        cfg = {"configurable": {"thread_id": "t-none"}}
        await app.ainvoke({}, cfg)
        return await read_pending_confirmation(app, "t-none")

    assert asyncio.run(scenario()) is None


def test_read_pending_ignores_other_interrupt_kinds():
    """不是工具确认的中断不能被当成确认请求。"""
    async def node(state):
        return {"result": str(interrupt({"kind": "something_else"}))}

    graph = StateGraph(dict)
    graph.add_node("n", node)
    graph.add_edge(START, "n")
    graph.add_edge("n", END)
    app = graph.compile(checkpointer=MemorySaver())

    async def scenario():
        cfg = {"configurable": {"thread_id": "t-other"}}
        await app.ainvoke({}, cfg)
        return await read_pending_confirmation(app, "t-other")

    assert asyncio.run(scenario()) is None


# --------------------------------------------------------------------------
# 3) 确认路由
# --------------------------------------------------------------------------

class _FakeSvc:
    def __init__(self, *, resume=None, cancel_ok=True):
        self._resume = resume
        self._cancel_ok = cancel_ok
        self.calls: list[tuple] = []
        self.completed: list[dict] = []
        self.cancelled: list[dict] = []

    async def claim_resume(self, *, user_id, request_id, thread_id):
        self.calls.append(("claim_resume", user_id, request_id, thread_id))
        return self._resume

    async def cancel_pending(self, *, user_id, request_id, thread_id, reason=""):
        self.calls.append(("cancel_pending", user_id, request_id, thread_id))
        return self._cancel_ok

    async def complete(self, **kwargs):
        self.completed.append(kwargs)
        return True

    async def cancel_after_resume(self, **kwargs):
        self.cancelled.append(kwargs)
        return True

    async def fail(self, **kwargs):
        return True

    async def mark_recovery_required(self, **kwargs):
        return True


class _FakeGraph:
    def __init__(self, answer="确认后的答案"):
        self._answer = answer

    async def astream(self, graph_input, config, stream_mode="updates"):
        yield {"agent": {"messages": [AIMessage(content=self._answer)]}}


class _FakeCtx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


class _FakeTool:
    """带 metadata 的假 MCP 工具（`_current_definition_fingerprint` 只读 metadata）。"""

    def __init__(self, qualified_name, fingerprint):
        self.metadata = {
            "qualified_name": qualified_name,
            "definition_fingerprint": fingerprint,
        }


@pytest.fixture()
def wired(monkeypatch):
    """把路由依赖的外部件换成假件，只测路由逻辑。

    🔴 MCP-03：`pending` 必须带 `definition_fingerprint`，`prepare_turn` 必须返回
       带匹配指纹的工具 —— 否则批准路径会被指纹校验 409 拦下。
    """
    fingerprint = "a" * 32
    state = {"pending": {"kind": "mcp_tool_confirmation",
                         "qualified_name": "fs::read_file",
                         "arguments_hash": "h1",
                         "definition_fingerprint": fingerprint},
             "fingerprint": fingerprint,
             "tools": [_FakeTool("fs::read_file", fingerprint)]}

    async def fake_prepare(skill_name=None, request_id=None, *, user_id=None):
        return "", state["tools"]

    async def fake_read(graph, thread_id):
        return state["pending"]

    def fake_build(user_id, checkpointer=None, extra_tools=()):
        return _FakeGraph()

    monkeypatch.setattr(S, "prepare_turn", fake_prepare)
    monkeypatch.setattr(S, "read_pending_confirmation", fake_read)
    monkeypatch.setattr(S, "build_react_graph", fake_build)
    monkeypatch.setattr(S, "_checkpointer_ctx", lambda: _FakeCtx())
    return state


class _User:
    def __init__(self, uid=7):
        self.id = uid


async def _frames(response) -> list[tuple[str, dict]]:
    """把 StreamingResponse 拆成 (event, data) 列表。"""
    out: list[tuple[str, dict]] = []
    async for chunk in response.body_iterator:
        text = chunk if isinstance(chunk, str) else chunk.decode("utf-8")
        for block in text.split("\n\n"):
            if not block.strip():
                continue
            event = ""
            data = ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
            out.append((event, json.loads(data) if data else {}))
    return out


def test_reject_resumes_graph_to_close_pending_call(wired):
    """拒绝也要 resume 一次（resume=False）。

    🔴 这不是多此一举：暂停时 checkpoint 里已经有一条 AIMessage(tool_calls=...)，
       不恢复就会留下"有 tool_call、没有 ToolMessage"的非法历史，
       下一轮把历史发给模型直接 400（浏览器 E2E 实测出来的）。
       resume=False 让工具返回"被拒绝"，工具本身不执行。
    """
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.CLAIMED, record_id=1,
                                      owner_id="o2", version=3))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=False)

    resp = asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    frames = asyncio.run(_frames(resp))

    assert ("claim_resume", 7, "req-1", "u7:t1") in svc.calls
    assert svc.completed == []                 # 拒绝不是 completed
    assert svc.cancelled and svc.cancelled[0]["answer"]   # 但正文要存下来
    assert frames[-1][0] == "done"


def test_reject_without_pending_only_cancels_state(wired):
    """找不到挂起任务（例如已超时被清理）：只清理状态，没有图可恢复。"""
    wired["pending"] = None
    svc = _FakeSvc()
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=False)

    resp = asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    frames = asyncio.run(_frames(resp))

    assert svc.calls == [("cancel_pending", 7, "req-1", "u7:t1")]
    assert frames[0][1]["status"] == "cancelled"
    assert svc.cancelled == []


def test_reject_returns_409_when_nothing_to_cancel(wired):
    wired["pending"] = None
    svc = _FakeSvc(cancel_ok=False)
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=False)
    with pytest.raises(Exception) as excinfo:
        asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    assert "409" in str(excinfo.value) or "已失效" in str(excinfo.value)


def test_approve_resumes_and_completes(wired):
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.CLAIMED, record_id=1,
                                      owner_id="o2", version=3))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=True,
                             arguments_hash="h1")

    resp = asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    frames = asyncio.run(_frames(resp))

    assert ("claim_resume", 7, "req-1", "u7:t1") in svc.calls
    assert [f[0] for f in frames] == ["stage", "answer", "done"]
    assert frames[1][1]["answer"] == "确认后的答案"
    # 结算用的是 claim_resume 返回的 owner/version（新执行者）
    assert svc.completed[0]["owner_id"] == "o2"
    assert svc.completed[0]["version"] == 3


def test_approve_returns_409_when_no_pending_interrupt(wired):
    wired["pending"] = None
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=True)

    with pytest.raises(Exception) as excinfo:
        asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    assert "找不到等待确认" in str(excinfo.value)
    assert svc.calls == []              # 验证失败时**不动状态**


def test_approve_rejects_argument_hash_mismatch(wired):
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=True,
                             arguments_hash="tampered")

    with pytest.raises(Exception) as excinfo:
        asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    assert "参数与本次确认不一致" in str(excinfo.value)
    assert svc.calls == []


def test_approve_returns_409_when_already_processed(wired):
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.THREAD_BUSY, detail="已被处理"))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=True)

    with pytest.raises(Exception) as excinfo:
        asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    assert "已被处理" in str(excinfo.value)


def test_approve_replays_when_already_completed(wired):
    svc = _FakeSvc(resume=ClaimResult(
        ClaimStatus.COMPLETED, record_id=1,
        replay={"answer": "之前的结果", "sources": [], "model": "m"}))
    payload = ConfirmRequest(thread_id="u7:t1", request_id="req-1", approved=True)

    resp = asyncio.run(S.chat_confirm(payload, _User(7), svc=svc))
    frames = asyncio.run(_frames(resp))

    assert frames[0][0] == "answer"
    assert frames[0][1]["answer"] == "之前的结果"
    assert svc.completed == []          # 不会重复执行


def test_confirm_uses_authenticated_user_not_payload(wired):
    """payload 里没有 user_id 字段，路由只能用认证上下文 —— 结构上就伪造不了。"""
    svc = _FakeSvc(resume=ClaimResult(ClaimStatus.CLAIMED, record_id=1, owner_id="o", version=1))
    payload = ConfirmRequest(thread_id="u99:t1", request_id="req-1", approved=True)
    assert "user_id" not in ConfirmRequest.model_fields
    asyncio.run(S.chat_confirm(payload, _User(99), svc=svc))
    assert svc.calls[0][1] == 99
