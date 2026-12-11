"""EvidenceGate Shadow Mode 专项测试（P0-01 第二阶段）。

只验证「观察/记录」：
    - 不改变 answer/sources/ToolMessage/路由；
    - 不增加 LLM/检索/Reranker 调用；
    - Shadow/Gate/日志异常不影响主业务；
    - 日志不含文档全文/原问题/原始 user_id。
"""
import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import evidence_shadow as agent_shadow
from app.rag.retrieval_status import REFUSE_TEXT
from app.agent import graph as G
from app.agent import nodes as N
from app.agent import tools as T
from app.core.rerank import RerankError
from app.rag import evidence_shadow as rag_shadow
from app.rag.retrieval_status import RetrievalError, RetrievalStatus
from app.schemas.rag import SearchRequest
from app.services import rag_service as rag_mod


@pytest.fixture(autouse=True)
def _attach_caplog_to_shadow(caplog):
    """Shadow logger 现在 propagate=False；把 caplog handler 直接挂到它上面。"""
    if caplog.handler not in rag_shadow.logger.handlers:
        rag_shadow.logger.addHandler(caplog.handler)
    yield
    if caplog.handler in rag_shadow.logger.handlers:
        rag_shadow.logger.removeHandler(caplog.handler)


def _doc(text: str = "SECRET_DOC_TEXT", score: float = 0.9) -> Document:
    return Document(
        page_content=text,
        metadata={
            "filename": "rag.md", "page": -1, "h1": "切块",
            "h2": "", "h3": "", "rerank_score": score,
        },
    )


class _SyncFakeLLM:
    def __init__(self, answer: str = "固定答案"):
        self.answer = answer
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        msg = AIMessage(content=self.answer)
        msg.response_metadata = {"model_name": "fake"}
        return msg


class _AsyncFakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0
        self.bound: list[bool] = []
        self._next_bound = False

    def bind_tools(self, tools):
        self._next_bound = True
        return self

    async def ainvoke(self, messages):
        self.calls += 1
        self.bound.append(self._next_bound)
        self._next_bound = False
        return self.replies.pop(0)


def _shadow_logs(caplog) -> list[dict]:
    out = []
    for record in caplog.records:
        if record.name != "evidence_gate.shadow":
            continue
        try:
            out.append(json.loads(record.message))
        except (TypeError, ValueError):
            continue
    return out


def _rag_env(monkeypatch, caplog, *, docs=None, error=None):
    calls = {"retrieve": 0}

    def fake_retrieve(*args, **kwargs):
        calls["retrieve"] += 1
        if error is not None:
            raise error
        return (list(docs or []), [])

    monkeypatch.setattr(rag_mod, "_retrieve", fake_retrieve)
    fake = _SyncFakeLLM()
    monkeypatch.setattr(rag_mod, "get_llm", lambda: fake)
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    return fake, calls


def _answer(question: str = "q"):
    return rag_mod.RagService().answer(
        SearchRequest(question=question, k=3), user_id=987654
    )


# ==================== RAG Shadow ====================

def test_rag_success_shadow_does_not_change_business(monkeypatch, caplog):
    fake, calls = _rag_env(monkeypatch, caplog, docs=[_doc()])
    res = _answer("SECRET_QUERY")

    assert fake.calls == 1
    assert calls["retrieve"] == 1
    assert res.answer == "固定答案"
    assert [s.filename for s in res.sources] == ["rag.md"]

    logs = _shadow_logs(caplog)
    assert len(logs) == 1
    log = logs[0]
    assert log["path"] == "rag"
    assert log["retrieval_status"] == "success"
    assert log["sufficiency"] == "insufficient"
    assert log["action"] == "refuse"
    assert log["reason"] == "no_content_level_judgment"
    assert log["evidence_count"] == 1
    assert log["gate_version"] == "v1"
    assert log["mode"] == "shadow"
    assert "SECRET_DOC_TEXT" not in caplog.text
    assert "SECRET_QUERY" not in caplog.text
    assert "987654" not in json.dumps(log, ensure_ascii=False)


def test_rag_no_docs_shadow_and_llm_still_called(monkeypatch, caplog):
    """🔴 RAG-02 改写：no_docs 时**不再调用 LLM**，确定性拒答。

    修复前这条用例断言 `fake.calls == 1` 且 `res.answer == "固定答案"` ——
    即「检索没有结果，但仍然调用 LLM 生成答案」，正是 RAG-02 的漏洞。
    Shadow 观测行为保持不变（仍然记录 refuse），只是不再放行生成。
    """
    fake, _ = _rag_env(monkeypatch, caplog, docs=[])
    res = _answer()

    assert fake.calls == 0, "无有效证据时最终答案生成 LLM 调用次数必须为 0"
    assert res.answer == REFUSE_TEXT
    assert res.sources == []
    log = _shadow_logs(caplog)[0]
    assert log["retrieval_status"] == "no_docs"
    assert log["sufficiency"] == "insufficient"
    assert log["action"] == "refuse"
    assert log["reason"] == "no_docs"


def test_rag_shadow_refuse_does_not_stop_llm(monkeypatch, caplog):
    fake, _ = _rag_env(monkeypatch, caplog, docs=[_doc()])
    _answer()
    assert _shadow_logs(caplog)[0]["action"] == "refuse"
    assert fake.calls == 1  # 关键：Shadow 说 refuse，LLM 仍被调用


def test_rag_shadow_error_keeps_original_error_behavior(monkeypatch, caplog):
    fake, _ = _rag_env(monkeypatch, caplog, error=RerankError("secret 10.0.0.5"))

    with pytest.raises(RetrievalError) as exc_info:
        _answer()

    assert exc_info.value.code == "rerank_unavailable"
    assert fake.calls == 0
    log = _shadow_logs(caplog)[0]
    assert log["retrieval_status"] == "error"
    assert log["sufficiency"] == "error"
    assert log["action"] == "error"
    assert log["reason"] == "retrieval_error"
    assert "10.0.0.5" not in caplog.text


def test_rag_gate_exception_does_not_break_business(monkeypatch, caplog):
    fake, _ = _rag_env(monkeypatch, caplog, docs=[_doc()])

    def boom(*args, **kwargs):
        raise RuntimeError("gate boom")

    monkeypatch.setattr(rag_shadow.EVIDENCE_GATE, "evaluate", boom)
    res = _answer()

    assert res.answer == "固定答案"
    assert fake.calls == 1
    log = _shadow_logs(caplog)[0]
    assert log["reason"] == "shadow_exception"
    assert log["sufficiency"] == "error"
    assert "gate boom" not in caplog.text


def test_rag_log_failure_does_not_break_business(monkeypatch, caplog):
    fake, _ = _rag_env(monkeypatch, caplog, docs=[_doc()])

    def boom(*args, **kwargs):
        raise RuntimeError("log sink down")

    monkeypatch.setattr(rag_shadow.logger, "info", boom)
    res = _answer()

    assert res.answer == "固定答案"
    assert fake.calls == 1


def test_rag_shadow_disabled_keeps_behavior_and_no_log(monkeypatch, caplog):
    fake, _ = _rag_env(monkeypatch, caplog, docs=[_doc()])
    monkeypatch.setattr(rag_shadow, "SHADOW_ENABLED", False)
    res = _answer()

    assert res.answer == "固定答案"
    assert fake.calls == 1
    assert _shadow_logs(caplog) == []


# ==================== Agent Shadow ====================

def _tool_call(name: str = "search_documents", args: dict | None = None):
    return AIMessage(
        content="",
        tool_calls=[{
            "name": name,
            "args": args or {"query": "q", "k": 2},
            "id": "call_1",
        }],
    )


def _invoke_agent(monkeypatch, caplog, replies, retrieve):
    fake = _AsyncFakeLLM(replies)
    monkeypatch.setattr(N, "get_llm", lambda: fake)
    monkeypatch.setattr(T.rs, "_retrieve", retrieve)
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    graph = G.build_react_graph(52)
    out = asyncio.run(graph.ainvoke({
        "messages": [HumanMessage(content="SECRET_AGENT_QUERY", id="req-agent")],
        "tool_rounds": 0,
        "service_error": False,
    }))
    return fake, out


def test_agent_success_shadow_does_not_change_business(monkeypatch, caplog):
    fake, out = _invoke_agent(
        monkeypatch, caplog,
        [_tool_call(), AIMessage(content="答案")],
        lambda *a, **k: ([_doc()], []),
    )

    assert fake.calls == 2
    assert out["messages"][-1].content == "答案"
    log = _shadow_logs(caplog)[0]
    assert log["path"] == "agent"
    assert log["request_id"] == "req-agent"
    assert log["retrieval_status"] == "success"
    assert log["sufficiency"] == "insufficient"
    assert log["action"] == "refuse"
    assert log["reason"] == "no_content_level_judgment"
    assert log["evidence_count"] == 1
    assert "SECRET_DOC_TEXT" not in caplog.text
    assert "SECRET_AGENT_QUERY" not in caplog.text


def test_agent_no_docs_shadow_and_answer_unchanged(monkeypatch, caplog):
    """🔴 RAG-02 改写：Agent 检索无证据时**不再回 agent 生成答案**。

    修复前这条断言 `fake.calls == 2`（工具后还回 agent 再调一次模型，
    让模型用自身知识编一个看似有依据的答案），正是 RAG-02 的漏洞。
    现在 `after_tools` 判定「本轮只调用了知识库工具且全部没拿到证据」
    → 走 `knowledge_refuse` 节点，**不调 LLM**，直接返回固定拒答文本。

    第一次 LLM 调用是「决定要不要检索」的决策调用，不是答案生成。
    """
    fake, out = _invoke_agent(
        monkeypatch, caplog,
        [_tool_call(), AIMessage(content=N.REFUSE_TEXT)],
        lambda *a, **k: ([], []),
    )

    assert fake.calls == 1, "无有效证据时不得再回 agent 生成答案"
    assert out["messages"][-1].content == N.REFUSE_TEXT
    log = _shadow_logs(caplog)[0]
    assert log["retrieval_status"] == "no_docs"
    assert log["reason"] == "no_docs"
    assert log["action"] == "refuse"


def test_agent_system_error_shadow_does_not_change_route(monkeypatch, caplog):
    def boom(*a, **k):
        raise RerankError("secret 10.0.0.5")

    fake, out = _invoke_agent(monkeypatch, caplog, [_tool_call()], boom)

    assert fake.calls == 1
    assert out["service_error"] is True
    assert out["messages"][-1].content == N.SERVICE_ERROR_TEXT
    log = _shadow_logs(caplog)[0]
    assert log["path"] == "agent"
    assert log["retrieval_status"] == "error"
    assert log["sufficiency"] == "error"
    assert log["action"] == "error"
    assert log["reason"] == "tool_system_error"

    tool_messages = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert "system_error" in tool_messages[0].content
    assert "10.0.0.5" not in tool_messages[0].content


def test_agent_tool_message_is_not_modified(monkeypatch, caplog):
    msg = ToolMessage(
        content=json.dumps({
            "ok": True, "status": "success", "count": 1,
            "results": [{"filename": "rag.md", "page": None, "section": "切块",
                         "preview": "SECRET_DOC_TEXT", "rerank_score": 0.9}],
        }, ensure_ascii=False),
        tool_call_id="call_1",
        name="search_documents",
    )
    before = msg.content
    messages = [AIMessage(content="", tool_calls=[{"name": "search_documents", "args": {}, "id": "call_1"}]), msg]
    built = agent_shadow.build_agent_evidence(messages)

    assert msg.content == before
    assert built is not None
    assert built[0] is RetrievalStatus.SUCCESS
    assert len(built[1]) == 1


def test_agent_get_document_builds_evidence():
    msg = ToolMessage(
        content=json.dumps({
            "ok": True, "status": "success",
            "document": {"id": 7, "title": "rag.md", "content": "DOC_BODY"},
        }, ensure_ascii=False),
        tool_call_id="call_doc",
        name="get_document",
    )
    built = agent_shadow.build_agent_evidence([
        AIMessage(content="", tool_calls=[{"name": "get_document", "args": {}, "id": "call_doc"}]),
        msg,
    ])

    assert built is not None
    status, evidence, reason = built
    assert status is RetrievalStatus.SUCCESS
    assert reason == "no_content_level_judgment"
    assert len(evidence) == 1
    assert evidence[0].text == "DOC_BODY"
    assert evidence[0].doc_id == 7


def test_agent_history_ai_is_not_evidence(monkeypatch):
    old = AIMessage(content="OLD_SECRET_ANSWER")
    tool = ToolMessage(
        content=json.dumps({
            "ok": True, "status": "success", "count": 1,
            "results": [{"filename": "rag.md", "page": None, "section": "切块",
                         "preview": "CURRENT_EVIDENCE", "rerank_score": 0.9}],
        }, ensure_ascii=False),
        tool_call_id="call_1",
        name="search_documents",
    )
    built = agent_shadow.build_agent_evidence([
        old, HumanMessage(content="q", id="req"), tool,
    ])

    assert built is not None
    _, evidence, _ = built
    assert len(evidence) == 1
    assert all("OLD_SECRET_ANSWER" not in item.text for item in evidence)
    assert "CURRENT_EVIDENCE" in evidence[0].text


def test_agent_should_continue_and_after_tools_unchanged():
    assert N.should_continue({"messages": [AIMessage(content="x")]}) == N.END
    assert N.should_continue({"messages": [_tool_call()]}) == "tools"

    success = ToolMessage(
        content=json.dumps({"ok": True, "status": "success", "count": 1, "results": []}),
        tool_call_id="c1", name="search_documents",
    )
    assert N.after_tools({"messages": [_tool_call(), success]}) == "agent"

    error = ToolMessage(
        content=json.dumps({"ok": False, "status": "error", "error_kind": "system_error"}),
        tool_call_id="c1", name="search_documents",
    )
    assert N.after_tools({"messages": [_tool_call(), error]}) == "service_error"


def test_agent_max_tool_rounds_unchanged(monkeypatch, caplog):
    replies = [_tool_call() for _ in range(N.MAX_TOOL_ROUNDS)] + [AIMessage(content="最终答案")]
    fake, out = _invoke_agent(
        monkeypatch, caplog, replies,
        lambda *a, **k: ([_doc()], []),
    )

    assert fake.calls == N.MAX_TOOL_ROUNDS + 1
    assert fake.bound == [True] * N.MAX_TOOL_ROUNDS + [False]
    assert out["messages"][-1].content == "最终答案"


def test_agent_gate_exception_does_not_break_business(monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("gate boom")

    monkeypatch.setattr(rag_shadow.EVIDENCE_GATE, "evaluate", boom)
    fake, out = _invoke_agent(
        monkeypatch, caplog,
        [_tool_call(), AIMessage(content="答案")],
        lambda *a, **k: ([_doc()], []),
    )

    assert fake.calls == 2
    assert out["messages"][-1].content == "答案"
    log = _shadow_logs(caplog)[0]
    assert log["reason"] == "shadow_exception"


def test_agent_log_failure_does_not_break_business(monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("log sink down")

    monkeypatch.setattr(rag_shadow.logger, "info", boom)
    fake, out = _invoke_agent(
        monkeypatch, caplog,
        [_tool_call(), AIMessage(content="答案")],
        lambda *a, **k: ([_doc()], []),
    )

    assert fake.calls == 2
    assert out["messages"][-1].content == "答案"


def test_agent_shadow_disabled_keeps_behavior_and_no_log(monkeypatch, caplog):
    monkeypatch.setattr(rag_shadow, "SHADOW_ENABLED", False)
    fake, out = _invoke_agent(
        monkeypatch, caplog,
        [_tool_call(), AIMessage(content="答案")],
        lambda *a, **k: ([_doc()], []),
    )

    assert fake.calls == 2
    assert out["messages"][-1].content == "答案"
    assert _shadow_logs(caplog) == []


# ==================== Logger 初始化 / 输出 ====================

def _shadow_handlers() -> list[logging.Handler]:
    return [
        h for h in rag_shadow.logger.handlers
        if getattr(h, "_evidence_gate_shadow_handler", False)
    ]


def test_shadow_logger_has_single_handler_and_no_propagation():
    handlers = _shadow_handlers()
    assert len(handlers) == 1
    assert handlers[0].level == logging.INFO
    assert rag_shadow.logger.level == logging.INFO
    assert rag_shadow.logger.propagate is False


def test_configure_shadow_logger_is_idempotent():
    before = len(_shadow_handlers())
    rag_shadow.configure_shadow_logger()
    rag_shadow.configure_shadow_logger()
    assert len(_shadow_handlers()) == before == 1


def test_configure_does_not_touch_root_logger():
    root = logging.getLogger()
    before_handlers = list(root.handlers)
    before_level = root.level

    rag_shadow.configure_shadow_logger()

    assert root.handlers == before_handlers
    assert root.level == before_level


def test_configure_does_not_touch_other_logger():
    other = logging.getLogger("app.agent.nodes")
    before_handlers = list(other.handlers)
    before_level = other.level
    before_propagate = other.propagate

    rag_shadow.configure_shadow_logger()

    assert other.handlers == before_handlers
    assert other.level == before_level
    assert other.propagate == before_propagate


def test_shadow_info_is_emitted(caplog):
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    rag_shadow.logger.info("SHADOW_INFO_TEST")
    assert any("SHADOW_INFO_TEST" in r.message for r in caplog.records)


def test_record_shadow_json_is_single_line_and_complete(caplog):
    caplog.set_level(logging.INFO, logger="evidence_gate.shadow")
    rag_shadow.record_shadow(
        path="rag",
        request_id="req-log",
        retrieval_status=RetrievalStatus.NO_DOCS,
        reason="no_docs",
    )
    logs = _shadow_logs(caplog)
    assert len(logs) == 1
    assert "\n" not in caplog.records[-1].message
    body = logs[0]
    assert body["event"] == "evidence_gate_shadow"
    assert body["path"] == "rag"
    assert body["mode"] == "shadow"
    assert body["gate_version"] == "v1"
    assert body["request_id"] == "req-log"


def test_reimport_does_not_duplicate_handler():
    backend = Path(__file__).resolve().parents[2]
    code = (
        "import importlib\n"
        "from app.rag import evidence_shadow\n"
        "importlib.reload(evidence_shadow)\n"
        "importlib.reload(evidence_shadow)\n"
        "print(sum(1 for h in evidence_shadow.logger.handlers "
        "if getattr(h, '_evidence_gate_shadow_handler', False)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=backend,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "1"


def test_uvicorn_default_config_still_outputs_shadow_info():
    """真实进程 + uvicorn 默认 logging 配置：Shadow INFO 必须输出到 stderr。"""
    backend = Path(__file__).resolve().parents[2]
    code = (
        "import logging.config\n"
        "from uvicorn.config import LOGGING_CONFIG\n"
        "logging.config.dictConfig(LOGGING_CONFIG)\n"
        "from app.rag import evidence_shadow\n"
        "evidence_shadow.logger.info('SHADOW_UVICORN_INFO')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=backend,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "SHADOW_UVICORN_INFO" in proc.stderr


def test_handler_exception_does_not_escape(caplog):
    class _BadHandler(logging.Handler):
        def emit(self, record):  # noqa: ANN001
            raise RuntimeError("handler boom")

    bad = _BadHandler()
    rag_shadow.logger.addHandler(bad)
    try:
        # 不应抛出；record_shadow 内部吞掉
        rag_shadow.record_shadow(
            path="rag",
            request_id="req-bad-handler",
            retrieval_status=RetrievalStatus.NO_DOCS,
            reason="no_docs",
        )
    finally:
        rag_shadow.logger.removeHandler(bad)


# ==================== 通用 ====================

def test_rag_and_agent_use_same_gate_instance():
    assert agent_shadow.rag_shadow.EVIDENCE_GATE is rag_shadow.EVIDENCE_GATE


def test_agent_does_not_call_extra_retrieval(monkeypatch, caplog):
    calls = {"n": 0}

    def retrieve(*a, **k):
        calls["n"] += 1
        return ([_doc()], [])

    _invoke_agent(monkeypatch, caplog, [_tool_call(), AIMessage(content="答案")], retrieve)
    assert calls["n"] == 1
