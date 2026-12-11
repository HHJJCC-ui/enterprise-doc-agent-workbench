"""agent 只读工具的单元测试（Task 16）。

不依赖 Milvus / MySQL / LLM：
    _retrieve 用 monkeypatch 替换（通过 tools.rs 访问）
    _fetch_document 用 monkeypatch 替换（挡住数据库）

核心断言是「工具 schema 里没有 user_id」—— 这是权限设计的第一道证据。
异步用 asyncio.run（pytest-asyncio 未安装，不新增依赖）。
"""
import asyncio
import json

import pytest
from langchain_core.documents import Document

from app.agent import tools as T


def _run(coro):
    """跑一个协程。不引入 pytest-asyncio，保持依赖最小。"""
    return asyncio.run(coro)


def _doc(text: str = "块大小 500，块重叠 150。", **meta) -> Document:
    base = {"filename": "rag.md", "page": -1, "h1": "切块", "h2": "", "h3": ""}
    base.update(meta)
    return Document(page_content=text, metadata=base)


# ==================== A. 工厂与 Schema ====================

def test_build_returns_two_tools() -> None:
    tools = T.build_readonly_tools(user_id=52)
    assert len(tools) == 2


def test_tool_names_and_order() -> None:
    assert [t.name for t in T.build_readonly_tools(user_id=52)] == [
        "search_documents", "get_document",
    ]


def test_search_args_are_query_and_k() -> None:
    tool = T.build_readonly_tools(user_id=52)[0]
    assert set(tool.args) == {"query", "k"}


def test_get_args_is_document_id() -> None:
    tool = T.build_readonly_tools(user_id=52)[1]
    assert set(tool.args) == {"document_id"}


def test_no_user_id_in_any_schema() -> None:
    for tool in T.build_readonly_tools(user_id=52):
        assert "user_id" not in tool.args
        assert "user_id" not in tool.args_schema.model_json_schema()["properties"]


def test_signature_matches_schema() -> None:
    """签名与 args_schema 必须逐字一致 —— 不一致时装饰期不报错、调用期 TypeError。"""
    import inspect

    tools = T.build_readonly_tools(user_id=52)
    for tool in tools:
        fn = tool.coroutine if hasattr(tool, "coroutine") else None
        if fn is None:
            continue
        params = {p for p in inspect.signature(fn).parameters if p != "self"}
        assert params == set(tool.args), f"{tool.name} 签名 {params} != schema {set(tool.args)}"


@pytest.mark.parametrize("bad", [0, -1, True, False, "52", None, 1.5])
def test_invalid_user_id_rejected(bad) -> None:
    with pytest.raises(ValueError, match="user_id"):
        T.build_readonly_tools(user_id=bad)


# ==================== B. 权限注入 ====================

@pytest.fixture
def captured(monkeypatch):
    """替换 _retrieve，记录它收到的参数。"""
    box: dict = {}

    def fake(question, k, *, user_id, use_rewrite=False):
        box.update(question=question, k=k, user_id=user_id, use_rewrite=use_rewrite)
        return [_doc()], []

    monkeypatch.setattr(T.rs, "_retrieve", fake)
    return box


def test_tool_uses_captured_user_id(captured) -> None:
    tool = T.build_readonly_tools(user_id=52)[0]
    _run(tool.ainvoke({"query": "块大小", "k": 3}))
    assert captured["user_id"] == 52
    assert captured["question"] == "块大小"
    assert captured["k"] == 3
    assert captured["use_rewrite"] is False


def test_two_users_get_isolated_tools(captured) -> None:
    """不同用户构建的工具，各自只用自己捕获的 user_id。"""
    a = T.build_readonly_tools(user_id=52)[0]
    b = T.build_readonly_tools(user_id=77)[0]
    _run(a.ainvoke({"query": "q"}))
    assert captured["user_id"] == 52
    _run(b.ainvoke({"query": "q"}))
    assert captured["user_id"] == 77


def test_model_cannot_override_user_id(captured) -> None:
    """模型多传 user_id 也无效：schema 里没这个字段，值会被忽略。"""
    tool = T.build_readonly_tools(user_id=52)[0]
    _run(tool.ainvoke({"query": "q", "user_id": 1}))
    assert captured["user_id"] == 52


# ==================== C. search_documents ====================

def test_search_returns_results(captured) -> None:
    body = json.loads(_run(T._search_documents_impl(52, "块大小", 3)))
    assert body["ok"] is True
    assert body["count"] == 1
    assert body["results"][0]["filename"] == "rag.md"


def test_search_empty_returns_count_zero(monkeypatch) -> None:
    monkeypatch.setattr(
        T.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([], []),
    )
    body = json.loads(_run(T._search_documents_impl(52, "不存在的东西", 3)))
    assert body["ok"] is True
    assert body["count"] == 0
    assert body["results"] == []
    assert body["note"]


def test_search_rejects_blank_query(captured) -> None:
    body = json.loads(_run(T._search_documents_impl(52, "   ", 3)))
    assert body["ok"] is False
    assert captured == {}                     # 没有触达检索


def test_search_rejects_overlong_query(captured) -> None:
    body = json.loads(_run(T._search_documents_impl(52, "字" * (T.MAX_QUERY_CHARS + 1), 3)))
    assert body["ok"] is False
    assert captured == {}


def test_search_clamps_k_for_direct_call(captured) -> None:
    # 走工具时 args_schema 会先拦；直接调 impl 时靠这里兜底
    _run(T._search_documents_impl(52, "q", 999))
    assert captured["k"] == T.MAX_K
    _run(T._search_documents_impl(52, "q", 0))
    assert captured["k"] == 1


def test_search_preview_is_truncated(monkeypatch) -> None:
    long_text = "甲" * (T.PREVIEW_CHARS + 500)
    monkeypatch.setattr(
        T.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([_doc(text=long_text)], []),
    )
    item = json.loads(_run(T._search_documents_impl(52, "q", 1)))["results"][0]
    assert len(item["preview"]) == T.PREVIEW_CHARS


def test_search_page_normalized(monkeypatch) -> None:
    monkeypatch.setattr(
        T.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: ([_doc(page=-1), _doc(page=2)], []),
    )
    results = json.loads(_run(T._search_documents_impl(52, "q", 2)))["results"]
    assert results[0]["page"] is None
    assert results[1]["page"] == 2


def test_search_score_rounded(monkeypatch) -> None:
    monkeypatch.setattr(
        T.rs, "_retrieve",
        lambda q, k, *, user_id, use_rewrite=False: (
            [_doc(vector_score=0.912345678, rerank_score=None)], []
        ),
    )
    item = json.loads(_run(T._search_documents_impl(52, "q", 1)))["results"][0]
    assert item["vector_score"] == 0.9123
    assert item["rerank_score"] is None


def test_search_error_does_not_leak(monkeypatch) -> None:
    def boom(q, k, *, user_id, use_rewrite=False):
        raise RuntimeError("milvus down at 10.0.0.5 password=secret")

    monkeypatch.setattr(T.rs, "_retrieve", boom)
    body = json.loads(_run(T._search_documents_impl(52, "q", 3)))
    assert body["ok"] is False
    assert "暂时不可用" in body["error"]
    assert "10.0.0.5" not in body["error"]
    assert "secret" not in body["error"]


# ==================== D. get_document ====================

class _FakeDoc:
    id = 7
    title = "rag.md"
    status = "ready"
    status_detail = None
    created_at = None

    def __init__(self, content: str) -> None:
        self.content = content


def _patch_fetch(monkeypatch, result):
    box: dict = {}

    async def fake(user_id, document_id):
        box.update(user_id=user_id, document_id=document_id)
        return result

    monkeypatch.setattr(T, "_fetch_document", fake)
    return box


def test_get_uses_authenticated_user(monkeypatch) -> None:
    box = _patch_fetch(monkeypatch, _FakeDoc("正文"))
    body = json.loads(_run(T._get_document_impl(52, 7)))
    assert body["ok"] is True
    assert box == {"user_id": 52, "document_id": 7}


def test_get_not_found(monkeypatch) -> None:
    _patch_fetch(monkeypatch, None)
    body = json.loads(_run(T._get_document_impl(52, 999)))
    assert body["ok"] is False
    assert "999" in body["error"]


def test_get_forbidden_same_as_not_found(monkeypatch) -> None:
    """越权与不存在必须完全一致 —— 否则工具会变成 id 探测器。"""
    _patch_fetch(monkeypatch, None)
    as_owner = _run(T._get_document_impl(52, 999))
    as_stranger = _run(T._get_document_impl(53, 999))
    assert as_owner == as_stranger
    assert "权限" not in as_owner
    assert "forbidden" not in as_owner.lower()


def test_get_truncates_content(monkeypatch) -> None:
    long_content = "乙" * (T.MAX_CONTENT_CHARS + 800)
    _patch_fetch(monkeypatch, _FakeDoc(long_content))
    doc = json.loads(_run(T._get_document_impl(52, 7)))["document"]
    assert len(doc["content"]) == T.MAX_CONTENT_CHARS
    assert doc["truncated"] is True
    assert doc["content_length"] == len(long_content)


def test_get_short_content_not_truncated(monkeypatch) -> None:
    _patch_fetch(monkeypatch, _FakeDoc("短正文"))
    doc = json.loads(_run(T._get_document_impl(52, 7)))["document"]
    assert doc["truncated"] is False
    assert doc["content"] == "短正文"


def test_get_does_not_return_storage_path(monkeypatch) -> None:
    _patch_fetch(monkeypatch, _FakeDoc("正文"))
    doc = json.loads(_run(T._get_document_impl(52, 7)))["document"]
    assert "storage_path" not in doc


def test_get_rejects_non_positive_id(monkeypatch) -> None:
    box = _patch_fetch(monkeypatch, _FakeDoc("x"))
    body = json.loads(_run(T._get_document_impl(52, 0)))
    assert body["ok"] is False
    assert box == {}                          # 没查库


def test_get_error_does_not_leak(monkeypatch) -> None:
    async def boom(user_id, document_id):
        raise RuntimeError("db down password=secret")

    monkeypatch.setattr(T, "_fetch_document", boom)
    body = json.loads(_run(T._get_document_impl(52, 7)))
    assert body["ok"] is False
    assert "secret" not in body["error"]


# ==================== E. ToolNode 装配 ====================

def test_tool_node_builds() -> None:
    node = T.build_tool_node(52)
    assert node is not None


def test_tool_node_rejects_bad_user_id() -> None:
    with pytest.raises(ValueError, match="user_id"):
        T.build_tool_node(0)
