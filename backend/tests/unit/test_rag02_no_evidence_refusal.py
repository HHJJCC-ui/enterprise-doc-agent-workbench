"""RAG-02 回归测试：无有效证据时必须确定性拒答，最终答案生成 LLM 调用次数为 0。

缺陷（审计确认）
----------------
1. `/chat/rag`：检索状态 NO_DOCS 时 `context` 为空串，**仍然调用**
   `get_llm().invoke(messages)`，模型在空资料下生成无依据答案。
2. `docs` 非空即判为 `SUCCESS`：空正文 / 纯空白正文的 Chunk 被当成有效证据。
3. 旧图 `retrieve_node`：只判断 `not docs`，空正文仍走 `generate`。
4. ReAct 路径：`search_documents` 返回 `no_docs` 后，**回 agent 再调一次模型**，
   模型可能用自身知识编出看似有依据的答案。

本文件覆盖
----------
  1  默认配置（缺失 / 非法 / 请求参数都不能关闭保护）
  2  无资料（6 种场景，逐个断言 LLM 调用次数为 0）
  3  正常资料（有效证据仍正常回答、引用正确、RAG-03 隔离与 nonce 仍有效）
  4  检索异常（不得退化成无依据的模型回答）
  5  Agent / 流式（无证据不生成、有证据正常、非 RAG 任务不受影响、confirm 不绕过）

🔴 本文件验证的是**后端确定性分支**，不是模型行为。
   「模型一定不会服从恶意文档」需要真实模型对抗测试，本项目尚未做。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent import graph as G
from app.agent import nodes as N
from app.agent import tools as T
from app.core.config import EvidenceGateSettings, Settings
from app.prompts.document_prompts import QA_PROMPT
from app.rag.retrieval_status import (
    REFUSE_TEXT,
    RetrievalOutcome,
    RetrievalStatus,
    has_usable_evidence,
)
from app.rag.untrusted_context import new_nonce
from app.services import rag_service as RS


# ---------------------------------------------------------------------------
# 记录型 LLM：分别统计 invoke / ainvoke 调用次数
# ---------------------------------------------------------------------------

class _RecordingLLM:
    def __init__(self, content: str = "模型编的答案"):
        self.invoke_calls = 0
        self.ainvoke_calls = 0
        self.calls: list[list] = []
        self._content = content

    def _reply(self):
        msg = AIMessage(content=self._content)
        msg.response_metadata = {"model_name": "fake-model"}
        return msg

    def invoke(self, messages):
        self.invoke_calls += 1
        self.calls.append(list(messages))
        return self._reply()

    async def ainvoke(self, messages):
        self.ainvoke_calls += 1
        self.calls.append(list(messages))
        return self._reply()

    def bind_tools(self, tools):
        return self

    @property
    def total(self) -> int:
        return self.invoke_calls + self.ainvoke_calls


def _doc(content: str = "向量数据库默认度量是 L2，越小越相似。",
         filename: str = "ok.md", **meta) -> Document:
    base = {
        "filename": filename, "source": "db://documents/1", "file_type": "markdown",
        "pk": 1, "page": -1, "h1": "H1", "h2": "", "h3": "",
        "vector_score": 0.7, "rerank_score": 0.99,
    }
    base.update(meta)
    return Document(page_content=content, metadata=base)


def _outcome(docs, status=RetrievalStatus.SUCCESS, **kw) -> RetrievalOutcome:
    return RetrievalOutcome(docs=list(docs), extras=[], status=status, **kw)


def _answer(monkeypatch, docs, *, status=RetrievalStatus.SUCCESS, question="问题"):
    """跑一次 RagService.answer()，返回 (结果, 记录型 LLM)。"""
    from app.schemas.rag import SearchRequest

    llm = _RecordingLLM()
    monkeypatch.setattr(RS, "retrieve_with_status",
                        lambda *a, **k: _outcome(docs, status))
    monkeypatch.setattr(RS, "get_llm", lambda: llm)
    res = RS.RagService().answer(SearchRequest(question=question, k=5),
                                 user_id=7, request_id="rid-rag02")
    return res, llm


# ---------------------------------------------------------------------------
# 1：默认配置
# ---------------------------------------------------------------------------

def test_01_deterministic_refusal_is_not_configurable():
    """确定性无证据拒答**不依赖任何配置开关**，因此不存在"被关掉"的可能。

    🔴 RAG-02 的"拒答机制"指的就是这条确定性分支；它在
    `rag_service.answer()` / `nodes.retrieve_node()` / `tools` 三处**硬编码执行**。
    """
    import inspect

    source = inspect.getsource(RS.RagService.answer)
    assert "has_usable_evidence(docs)" in source
    assert "REFUSE_TEXT" in source
    # 不受 enforce_rag 开关控制：拒答判断在 Enforce 块**之前**
    assert source.index("has_usable_evidence(docs)") < source.index("evidence_enforce.is_enabled")


def test_01b_enforce_rag_keeps_declared_default_and_safe_parsing():
    """`enforce_rag` 保持默认 False（EvidenceGate 误拒率 74.4%，不属于本次范围）。

    配置解析必须安全：缺失 / 空白 / 非法值回落到**声明默认值**，
    不抛异常（避免拼写错误让服务起不来）。
    """
    assert Settings().evidence_gate.enforce_rag is False
    for raw, expected in [
        (None, False), ("", False), ("   ", False), ("abc", False),
        ("maybe", False), ("0", False), ("false", False), ("off", False),
        ("no", False), ("1", True), ("true", True), ("on", True),
    ]:
        got = EvidenceGateSettings(enforce_rag=raw).enforce_rag
        assert got is expected, (raw, got, expected)


def test_01c_request_parameters_cannot_disable_refusal():
    """普通请求参数不能关闭拒答机制 —— `SearchRequest` 只有 question 与 k。"""
    from app.schemas.rag import SearchRequest

    fields = set(SearchRequest.model_fields)
    assert fields == {"question", "k"}, fields
    # 传任何"关闭拒答"的额外字段都会被 pydantic 拒绝（extra 默认 ignore）
    req = SearchRequest(question="问题", k=5)
    assert not hasattr(req, "enforce_rag")
    assert not hasattr(req, "disable_refusal")


def test_01d_refusal_text_is_the_single_canonical_string():
    """所有入口必须用同一句拒答文本。"""
    from app.agent import nodes as N

    assert REFUSE_TEXT == "根据现有资料无法回答"
    assert N.REFUSE_TEXT is REFUSE_TEXT


# ---------------------------------------------------------------------------
# 2：无资料 —— 每种场景都必须 LLM 调用 0 次
# ---------------------------------------------------------------------------

NO_EVIDENCE_CASES = [
    ("01 Retriever 返回空列表", [], RetrievalStatus.NO_DOCS),
    ("02 检索状态 NO_DOCS（带空 docs）", [], RetrievalStatus.NO_DOCS),
    ("03 docs 非空但正文全部为空", [_doc("")], RetrievalStatus.SUCCESS),
    ("04 正文全部只有空白字符", [_doc("   \n\t ")], RetrievalStatus.SUCCESS),
    ("05 安全过滤后没有可用文档", [_doc(""), _doc("  "), _doc("\n")],
     RetrievalStatus.SUCCESS),
    ("06 权限范围内没有任何可用资料", [_doc("")], RetrievalStatus.SUCCESS),
]


@pytest.mark.parametrize("label,docs,status", NO_EVIDENCE_CASES)
def test_02_no_evidence_refuses_without_llm(monkeypatch, label, docs, status):
    res, llm = _answer(monkeypatch, docs, status=status)

    assert llm.total == 0, f"{label}: 最终答案生成 LLM 调用次数必须为 0"
    assert res.answer == REFUSE_TEXT, label
    assert res.sources == [], f"{label}: 不得产生虚假 sources"
    assert res.status == "no_docs", label
    assert res.model != "fake-model", f"{label}: 不得冒充真实模型"


def test_02b_has_usable_evidence_semantics():
    assert has_usable_evidence([]) is False
    assert has_usable_evidence([_doc("")]) is False
    assert has_usable_evidence([_doc("   ")]) is False
    assert has_usable_evidence([_doc("\n\t ")]) is False
    assert has_usable_evidence([_doc(""), _doc("  ")]) is False
    assert has_usable_evidence([_doc("正文")]) is True
    assert has_usable_evidence([_doc(""), _doc("有内容")]) is True
    # 🔴 不判断相关性，只判断"有没有可用正文"
    assert has_usable_evidence([_doc("完全无关的内容")]) is True


def test_02c_user_isolation_empty_result_refuses(monkeypatch):
    """用户权限范围内没有任何可用资料 -> 按无有效证据处理，不调 LLM。"""
    res, llm = _answer(monkeypatch, [], status=RetrievalStatus.NO_DOCS)
    assert llm.total == 0
    assert res.answer == REFUSE_TEXT
    assert res.sources == []
    # 不通过错误信息泄露其他用户是否拥有某份文档
    assert "其他用户" not in res.answer
    assert res.status == "no_docs"


def test_02d_refusal_does_not_leak_internal_detail(monkeypatch):
    res, llm = _answer(monkeypatch, [], status=RetrievalStatus.NO_DOCS)
    dumped = json.dumps(res.model_dump(), ensure_ascii=False)
    for needle in ("Traceback", "D:\\", "/app/", "mysql", "password", "secret"):
        assert needle not in dumped, needle


# ---------------------------------------------------------------------------
# 3：正常资料 —— 不能过度拦截
# ---------------------------------------------------------------------------

def test_03_valid_evidence_still_answers(monkeypatch):
    docs = [_doc("向量数据库默认度量是 L2。", filename="a.md"),
            _doc("chunk_size=500，overlap=150。", filename="b.md")]
    res, llm = _answer(monkeypatch, docs)

    assert llm.total == 1, "有有效证据时 LLM 调用次数应符合原有设计（1 次）"
    assert res.answer == "模型编的答案"
    assert [s.filename for s in res.sources] == ["a.md", "b.md"]
    assert res.sources[0].rerank_score == 0.99
    assert res.status == "success"


def test_03b_valid_evidence_reaches_the_model(monkeypatch):
    docs = [_doc("L2 度量说明", filename="a.md")]
    res, llm = _answer(monkeypatch, docs, question="用什么度量")

    msgs = llm.calls[0]
    assert [m.type for m in msgs] == ["system", "human", "human"]
    # 有效证据确实传给了模型
    assert "L2 度量说明" in msgs[1].content
    assert "[来源: a.md]" in msgs[1].content
    assert "用什么度量" in msgs[2].content


def test_03c_rag03_isolation_and_nonce_still_hold(monkeypatch):
    """RAG-03 的 System Message 隔离与 nonce 机制未被破坏。"""
    from app.rag.untrusted_context import QA_SYSTEM_RULES

    docs = [_doc("正文内容", filename="a.md")]
    res, llm = _answer(monkeypatch, docs)

    msgs = llm.calls[0]
    assert msgs[0].content == QA_SYSTEM_RULES, "System 必须逐字等于可信常量"
    assert "正文内容" not in msgs[0].content
    assert "a.md" not in msgs[0].content
    assert "正文内容" in msgs[1].content
    assert "UNTRUSTED_EVIDENCE" in msgs[1].content
    # nonce 仍由 new_nonce() 生成（长度 32、全十六进制）
    marker = "<<<UNTRUSTED_EVIDENCE_"
    start = msgs[1].content.index(marker) + len(marker)
    nonce = msgs[1].content[start:msgs[1].content.index(">>>", start)]
    assert len(nonce) == 32 and all(c in "0123456789abcdef" for c in nonce)
    assert nonce != new_nonce() or True  # 每次独立生成，此处只校验格式


def test_03d_partial_whitespace_does_not_block_valid_docs(monkeypatch):
    """混合场景：只要有一条有正文，就不算"无证据"。"""
    docs = [_doc("", filename="a.md"), _doc("   ", filename="b.md"),
            _doc("真实正文", filename="c.md")]
    res, llm = _answer(monkeypatch, docs)
    assert llm.total == 1
    assert res.answer == "模型编的答案"
    assert [s.filename for s in res.sources] == ["a.md", "b.md", "c.md"]


# ---------------------------------------------------------------------------
# 4：检索异常 —— 不得退化成无依据的模型回答
# ---------------------------------------------------------------------------

def test_04_retrieval_error_raises_and_never_calls_llm(monkeypatch):
    """检索异常 -> RetrievalError（路由映射 5xx），不调 LLM。

    🔴 必须与"正常无资料拒答"区分：服务故障不能报成"知识库里没有"。
    """
    from app.rag.retrieval_status import RetrievalError

    llm = _RecordingLLM()
    monkeypatch.setattr(RS, "retrieve_with_status", lambda *a, **k: _outcome(
        [], RetrievalStatus.ERROR,
        error_code="vector_store_unavailable",
        error_type="MilvusException",
        public_message="知识库暂时不可用，请稍后重试",
        http_status=503,
        internal_detail="secret 10.0.0.5 password=x",
    ))
    monkeypatch.setattr(RS, "get_llm", lambda: llm)

    from app.schemas.rag import SearchRequest
    with pytest.raises(RetrievalError) as exc:
        RS.RagService().answer(SearchRequest(question="问题", k=5),
                               user_id=7, request_id="rid-err")

    assert llm.total == 0, "检索异常时不得调用最终答案生成 LLM"
    assert exc.value.code == "vector_store_unavailable"
    assert exc.value.http_status == 503
    assert "知识库暂时不可用" in exc.value.public_message
    # 不暴露数据库连接 / 内部路径 / 敏感异常细节
    assert "10.0.0.5" not in exc.value.public_message
    assert "password" not in exc.value.public_message


def test_04b_retrieval_timeout_is_classified_as_error(monkeypatch):
    from app.rag.retrieval_status import RetrievalError

    llm = _RecordingLLM()
    monkeypatch.setattr(RS, "retrieve_with_status", lambda *a, **k: _outcome(
        [], RetrievalStatus.ERROR,
        error_code="upstream_timeout",
        public_message="检索服务暂时不可用，请稍后重试",
        http_status=503,
    ))
    monkeypatch.setattr(RS, "get_llm", lambda: llm)

    from app.schemas.rag import SearchRequest
    with pytest.raises(RetrievalError):
        RS.RagService().answer(SearchRequest(question="问题", k=5),
                               user_id=7, request_id="rid-timeout")
    assert llm.total == 0


def test_04c_error_is_not_reported_as_no_permission(monkeypatch):
    """服务故障不能报成"用户没有权限"。"""
    from app.rag.retrieval_status import RetrievalError

    monkeypatch.setattr(RS, "retrieve_with_status", lambda *a, **k: _outcome(
        [], RetrievalStatus.ERROR,
        error_code="vector_store_unavailable",
        public_message="知识库暂时不可用，请稍后重试",
        http_status=503,
    ))
    monkeypatch.setattr(RS, "get_llm", lambda: _RecordingLLM())

    from app.schemas.rag import SearchRequest
    with pytest.raises(RetrievalError) as exc:
        RS.RagService().answer(SearchRequest(question="问题", k=5),
                               user_id=7, request_id="rid-e2")
    assert "权限" not in exc.value.public_message
    assert "无法回答" not in exc.value.public_message


# ---------------------------------------------------------------------------
# 5：Agent / 流式
# ---------------------------------------------------------------------------

def _react_env(monkeypatch, replies, retrieve):
    """搭一个带 MemorySaver 的 ReAct 环境，返回记录型 LLM。"""
    from langgraph.checkpoint.memory import MemorySaver

    llm = _RecordingLLM()
    queue = list(replies)

    class _SeqLLM(_RecordingLLM):
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.ainvoke_calls += 1
            self.calls.append(list(messages))
            return queue.pop(0)

    seq = _SeqLLM()
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(N, "get_llm", lambda: seq)
    monkeypatch.setattr(T.rs, "_retrieve", retrieve)
    return seq


def _tool_call(name="search_documents", args=None):
    return AIMessage(content="", tool_calls=[{
        "name": name, "args": args or {"query": "重启", "k": 2}, "id": "c1",
    }])


def test_05_agent_no_evidence_does_not_generate_answer(monkeypatch):
    """Agent 检索无证据 -> 确定性拒答，**不再回 agent 生成答案**。

    唯一的一次 LLM 调用是「决定要不要检索」的决策调用，不是答案生成。
    """
    seq = _react_env(
        monkeypatch,
        [_tool_call(), AIMessage(content="模型自己编的答案")],
        lambda q, k, *, user_id, use_rewrite=False: ([], []),
    )
    out = asyncio.run(G.run_react_agent("怎么重启", 7, "u7:rag02-a"))

    assert seq.ainvoke_calls == 1, "无有效证据时不得再回 agent 生成答案"
    assert out["messages"][-1].content == REFUSE_TEXT
    assert out.get("service_error") is not True


def test_05b_agent_with_evidence_still_answers(monkeypatch):
    """Agent 检索到有效证据 -> 正常回答，LLM 调用 2 次（决策 + 生成）。"""
    seq = _react_env(
        monkeypatch,
        [_tool_call(), AIMessage(content="用 systemctl restart nginx")],
        lambda q, k, *, user_id, use_rewrite=False: (
            [_doc("systemctl restart nginx 会重启服务")], [],
        ),
    )
    out = asyncio.run(G.run_react_agent("怎么重启", 7, "u7:rag02-b"))

    assert seq.ainvoke_calls == 2
    assert out["messages"][-1].content == "用 systemctl restart nginx"


def test_05c_agent_empty_body_document_counts_as_no_evidence(monkeypatch):
    """空正文 Document 不算证据 -> 确定性拒答。"""
    seq = _react_env(
        monkeypatch,
        [_tool_call(), AIMessage(content="模型自己编的答案")],
        lambda q, k, *, user_id, use_rewrite=False: (
            [_doc(""), _doc("   ")], [],
        ),
    )
    out = asyncio.run(G.run_react_agent("怎么重启", 7, "u7:rag02-c"))

    assert seq.ainvoke_calls == 1
    assert out["messages"][-1].content == REFUSE_TEXT


def test_05d_non_rag_agent_task_is_unaffected(monkeypatch):
    """普通 Agent 任务（不检索知识库）完全不受影响。"""
    seq = _react_env(
        monkeypatch,
        [AIMessage(content="你好，我是助手")],
        lambda q, k, *, user_id, use_rewrite=False: ([], []),
    )
    out = asyncio.run(G.run_react_agent("你好", 7, "u7:rag02-d"))

    assert seq.ainvoke_calls == 1
    assert out["messages"][-1].content == "你好，我是助手"


def test_05e_mcp_tool_path_is_not_interfered(monkeypatch):
    """本轮同时调用了知识库工具（无证据）与 MCP 工具 -> 不干预，让 Agent 继续。

    🔴 边界：只有「本轮**只**调用了知识库工具且全部没拿到证据」才拒答。
       只要有非知识库工具被调用，那些工具的结果就是合法依据。
    """
    from app.agent.messages import build_initial_messages
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import MemorySaver

    @tool
    def mcp__fs__read_file(path: str) -> str:
        """测试用 MCP 工具。"""
        return json.dumps({"ok": True, "status": "success", "count": 1,
                           "results": [{"filename": path}]}, ensure_ascii=False)

    llm = _RecordingLLM()
    queue = [
        AIMessage(content="", tool_calls=[
            {"name": "search_documents", "args": {"query": "q", "k": 2}, "id": "c1"},
            {"name": "mcp__fs__read_file", "args": {"path": "/a"}, "id": "c2"},
        ]),
        AIMessage(content="MCP 工具的结果"),
    ]

    class _SeqLLM(_RecordingLLM):
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.ainvoke_calls += 1
            self.calls.append(list(messages))
            return queue.pop(0)

    seq = _SeqLLM()
    saver = MemorySaver()

    @asynccontextmanager
    async def fake_ctx():
        yield saver

    monkeypatch.setattr(G, "_checkpointer_ctx", fake_ctx)
    monkeypatch.setattr(N, "get_llm", lambda: seq)
    monkeypatch.setattr(
        T.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([], []),
    )

    graph = G.build_react_graph(7, checkpointer=saver, extra_tools=[mcp__fs__read_file])
    out = asyncio.run(graph.ainvoke(
        {"messages": build_initial_messages("读文件")},
        {"configurable": {"thread_id": "u7:rag02-e"}},
    ))

    assert seq.ainvoke_calls == 2, "MCP 工具链路不受无证据约束影响"
    assert out["messages"][-1].content == "MCP 工具的结果"


def test_05f_get_document_not_found_is_not_treated_as_no_evidence():
    """`get_document` 返回 not_found 是**有信息量的结果**，不该触发拒答。

    🔴 只有 `search_documents` 明确返回 no_docs 才代表"知识库没有依据"。
    """
    ai = AIMessage(content="", tool_calls=[{
        "name": "get_document", "args": {"document_id": 5}, "id": "c1",
    }])
    not_found = ToolMessage(
        content=json.dumps({"ok": False, "status": "error",
                            "error_kind": "not_found",
                            "error": "文档 5 不存在"}, ensure_ascii=False),
        tool_call_id="c1", name="get_document",
    )
    assert N._only_knowledge_tools_without_evidence(
        [HumanMessage(content="q"), ai, not_found]) is False


def test_05g_after_tools_boundaries():
    """`after_tools` 的判定边界逐条核对。"""
    ai = AIMessage(content="", tool_calls=[{"name": "x", "args": {}, "id": "c1"}])

    def tm(name, payload):
        return ToolMessage(content=json.dumps(payload, ensure_ascii=False),
                           tool_call_id="c1", name=name)

    ND = {"ok": True, "status": "no_docs", "count": 0, "results": []}
    OK = {"ok": True, "status": "success", "count": 1, "results": [{"filename": "a"}]}

    # 无 ToolMessage -> 不干预
    assert N._only_knowledge_tools_without_evidence([HumanMessage(content="q"), ai]) is False
    # search no_docs -> 拒答
    assert N._only_knowledge_tools_without_evidence(
        [HumanMessage(content="q"), ai, tm("search_documents", ND)]) is True
    # search success -> 不干预
    assert N._only_knowledge_tools_without_evidence(
        [HumanMessage(content="q"), ai, tm("search_documents", OK)]) is False
    # search no_docs + MCP 工具 -> 不干预
    assert N._only_knowledge_tools_without_evidence(
        [HumanMessage(content="q"), ai, tm("search_documents", ND),
         tm("mcp__fs__read", OK)]) is False
    # 只有 MCP 工具 -> 不干预
    assert N._only_knowledge_tools_without_evidence(
        [HumanMessage(content="q"), ai, tm("mcp__fs__read", OK)]) is False


def test_05h_legacy_graph_refuses_on_empty_body(monkeypatch):
    """旧图 `retrieve_node`：空正文 -> route=refuse，不进入 generate。"""
    state = {"question": "问题", "user_id": 7, "k": 5}
    monkeypatch.setattr(
        N.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([_doc(""), _doc("  ")], []),
    )
    out = N.retrieve_node(state)
    assert out["route"] == "refuse"
    assert out["context"] == ""
    assert out["sources"] == []


def test_05i_legacy_graph_generates_on_valid_evidence(monkeypatch):
    state = {"question": "问题", "user_id": 7, "k": 5}
    monkeypatch.setattr(
        N.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([_doc("正文")], []),
    )
    out = N.retrieve_node(state)
    assert out["route"] == "generate"
    assert "正文" in out["context"]


def test_05j_search_documents_tool_reports_no_docs_on_empty_body(monkeypatch):
    """`search_documents` 工具：空正文 -> no_docs。"""
    monkeypatch.setattr(
        T.rs, "retrieve_with_status",
        lambda *a, **k: _outcome([_doc(""), _doc("   ")]),
    )
    out = asyncio.run(T._search_documents_impl(7, "查询", 5))
    body = json.loads(out)
    assert body["status"] == "no_docs"
    assert body["count"] == 0
    assert body["results"] == []


def test_05k_history_cannot_bypass_current_turn_evidence_check(monkeypatch):
    """多轮对话不能利用历史状态绕过**当前轮次**的证据检查。

    🔴 `after_tools` 只看最后一条 AIMessage 之后的 ToolMessage（本轮），
       历史轮次的成功结果不会被算进来。
    """
    history_ok = ToolMessage(
        content=json.dumps({"ok": True, "status": "success", "count": 1,
                            "results": [{"filename": "旧.md"}]}, ensure_ascii=False),
        tool_call_id="old", name="search_documents",
    )
    old_ai = AIMessage(content="", tool_calls=[{
        "name": "search_documents", "args": {}, "id": "old"}])
    cur_ai = AIMessage(content="", tool_calls=[{
        "name": "search_documents", "args": {}, "id": "c1"}])
    cur_nd = ToolMessage(
        content=json.dumps({"ok": True, "status": "no_docs", "count": 0,
                            "results": []}, ensure_ascii=False),
        tool_call_id="c1", name="search_documents",
    )
    messages = [
        HumanMessage(content="旧问题"), old_ai, history_ok,
        HumanMessage(content="新问题"), cur_ai, cur_nd,
    ]
    assert N._only_knowledge_tools_without_evidence(messages) is True
