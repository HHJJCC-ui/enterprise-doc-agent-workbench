"""RAG-01：删除中文档的检索隔离。

🔴 全部断言都落在**最终返回结果**上（Dense / Sparse / MMR / Agent 工具的
   实际输出），不是只验证某个过滤函数。
   全部使用 Fake VectorStore，不连接真实 Milvus。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

from app.rag import deletion_visibility, vectorstore as vs
from app.services import rag_service as rs


def _chunk(document_id: int, user_id: int, pk: int, text: str = "内容") -> Document:
    return Document(
        page_content=text,
        metadata={
            "pk": pk,
            "document_id": document_id,
            "user_id": user_id,
            "source": f"db://documents/{document_id}",
            "filename": f"doc-{document_id}.md",
            "file_type": "text",
            "page": -1,
            "start_index": 0,
            "chunk_index": 0,
            "h1": "",
            "h2": "",
            "h3": "",
        },
    )


@pytest.fixture(autouse=True)
def _reset_visibility():
    deletion_visibility.reset_for_test()
    yield
    deletion_visibility.reset_for_test()


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 隔离表达式本身
# ---------------------------------------------------------------------------

def test_exclusion_clause_is_none_without_blocked_documents():
    assert deletion_visibility.milvus_exclusion_clause() is None


def test_exclusion_clause_lists_blocked_ids():
    deletion_visibility.block(31)
    deletion_visibility.block(7)
    assert deletion_visibility.milvus_exclusion_clause() == "document_id not in [7,31]"


def test_visibility_filter_keeps_user_scope():
    deletion_visibility.block(31)
    expr = vs._with_visibility_filter("user_id == 7")
    assert expr == "user_id == 7 and document_id not in [31]"
    # 没有隔离对象时零行为变化
    deletion_visibility.reset_for_test()
    assert vs._with_visibility_filter("user_id == 7") == "user_id == 7"


# ---------------------------------------------------------------------------
# Dense / Sparse / fetch_vectors 最终结果
# ---------------------------------------------------------------------------

class _FakeMilvusClient:
    def __init__(self, *, hits=None, rows=None):
        self._hits = hits or []
        self._rows = rows or []
        self.search_filters: list[str] = []
        self.query_filters: list[str] = []

    def has_collection(self, name):
        return True

    def load_collection(self, name):
        return None

    def search(self, *, collection_name, data, anns_field, search_params, limit, filter, output_fields):
        self.search_filters.append(filter)
        return [self._hits]

    def query(self, *, collection_name, filter, output_fields, limit=16384):
        self.query_filters.append(filter)
        return self._rows


class _FakeLangChainStore:
    def __init__(self, hits):
        self._hits = hits
        self.exprs: list[str] = []

    def similarity_search_with_score(self, query, k=5, expr=None):
        self.exprs.append(expr)
        return self._hits


def test_dense_search_final_result_excludes_deleting_document(monkeypatch):
    hits = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    store = _FakeLangChainStore(hits)
    monkeypatch.setattr(vs, "get_milvus_client", lambda: _FakeMilvusClient())
    monkeypatch.setattr(vs, "get_vector_store", lambda: store)

    deletion_visibility.block(31)
    result = vs.search("问题", k=5, user_id=7)

    assert [doc.metadata["document_id"] for doc, _ in result] == [32]
    # Milvus 侧也带了排除条件
    assert store.exprs == ["user_id == 7 and document_id not in [31]"]


def test_sparse_search_final_result_excludes_deleting_document(monkeypatch):
    hits = [
        {
            "pk": 1,
            "distance": -1.2,
            "entity": {
                "text": "甲",
                "source": "db://documents/31",
                "filename": "a.md",
                "file_type": "text",
                "page": -1,
                "start_index": 0,
                "chunk_index": 0,
                "h1": "",
                "h2": "",
                "h3": "",
                "document_id": 31,
                "user_id": 7,
            },
        },
        {
            "pk": 2,
            "distance": -0.9,
            "entity": {
                "text": "乙",
                "source": "db://documents/32",
                "filename": "b.md",
                "file_type": "text",
                "page": -1,
                "start_index": 0,
                "chunk_index": 0,
                "h1": "",
                "h2": "",
                "h3": "",
                "document_id": 32,
                "user_id": 7,
            },
        },
    ]
    client = _FakeMilvusClient(hits=hits)
    monkeypatch.setattr(vs, "get_milvus_client", lambda: client)

    deletion_visibility.block(31)
    result = vs.search_sparse("问题", k=5, user_id=7)

    assert [doc.metadata["document_id"] for doc, _ in result] == [32]
    assert client.search_filters == ["user_id == 7 and document_id not in [31]"]


def test_fetch_vectors_excludes_deleting_document(monkeypatch):
    client = _FakeMilvusClient(rows=[{"pk": 2, "vector": [0.1, 0.2]}])
    monkeypatch.setattr(vs, "get_milvus_client", lambda: client)

    deletion_visibility.block(31)
    result = vs.fetch_vectors([1, 2], user_id=7)

    assert result == {2: [0.1, 0.2]}
    assert client.query_filters == [
        "user_id == 7 and pk in [1, 2] and document_id not in [31]"
    ]


def test_other_users_documents_are_not_affected(monkeypatch):
    hits = [(_chunk(31, 8, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    store = _FakeLangChainStore(hits)
    monkeypatch.setattr(vs, "get_milvus_client", lambda: _FakeMilvusClient())
    monkeypatch.setattr(vs, "get_vector_store", lambda: store)

    deletion_visibility.block(31)
    result = vs.search("问题", k=5, user_id=7)
    # 只影响被删除的 document_id，其他用户 / 其他文档不受影响
    assert [doc.metadata["document_id"] for doc, _ in result] == [32]


# ---------------------------------------------------------------------------
# _retrieve 最终结果（Dense / Hybrid / MMR / Rerank）
# ---------------------------------------------------------------------------

def _patch_retrieve(monkeypatch, *, dense, sparse=None, vectors=None, rerank=None):
    monkeypatch.setattr(rs, "settings", SimpleNamespace(
        rerank=SimpleNamespace(enabled=rerank is not None, candidate_k=20),
        hybrid=SimpleNamespace(enabled=sparse is not None, dense_k=20, sparse_k=20, rrf_k=60),
        query_rewrite=SimpleNamespace(enabled=False, max_queries=2),
        mmr=SimpleNamespace(enabled=vectors is not None, pool_k=50, lambda_mult=0.5),
    ))
    monkeypatch.setattr(rs, "vector_search", lambda q, k, user_id: dense)
    if sparse is not None:
        monkeypatch.setattr(rs, "search_sparse", lambda q, k, user_id: sparse)
    if vectors is not None:
        monkeypatch.setattr(rs, "fetch_vectors", lambda pks, user_id: vectors)
        monkeypatch.setattr(
            rs, "get_embedding",
            lambda: SimpleNamespace(embed_query=lambda q: [0.1, 0.2]),
        )
    if rerank is not None:
        monkeypatch.setattr(rs, "rerank_documents", lambda q, cands, k: rerank)


def test_retrieve_dense_final_result_excludes_deleting_document(monkeypatch):
    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    _patch_retrieve(monkeypatch, dense=dense)
    deletion_visibility.block(31)

    docs, _ = rs._retrieve("问题", 5, user_id=7)
    assert [d.metadata["document_id"] for d in docs] == [32]


def test_retrieve_hybrid_final_result_excludes_deleting_document(monkeypatch):
    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    sparse = [(_chunk(31, 7, 1), -1.0), (_chunk(33, 7, 3), -0.5)]
    _patch_retrieve(monkeypatch, dense=dense, sparse=sparse)
    deletion_visibility.block(31)

    docs, _ = rs._retrieve("问题", 5, user_id=7)
    assert 31 not in [d.metadata["document_id"] for d in docs]
    assert {32, 33} == {d.metadata["document_id"] for d in docs}


def test_retrieve_mmr_final_result_excludes_deleting_document(monkeypatch):
    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    vectors = {1: [0.1, 0.2], 2: [0.3, 0.4]}
    _patch_retrieve(monkeypatch, dense=dense, vectors=vectors)
    deletion_visibility.block(31)

    docs, _ = rs._retrieve("问题", 5, user_id=7)
    assert [d.metadata["document_id"] for d in docs] == [32]


def test_retrieve_rerank_final_result_excludes_deleting_document(monkeypatch):
    """重排把删除中的块排到最前时，最终结果仍必须剔除。"""
    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    reranked = [_chunk(31, 7, 1), _chunk(32, 7, 2)]
    _patch_retrieve(monkeypatch, dense=dense, rerank=reranked)
    deletion_visibility.block(31)

    docs, _ = rs._retrieve("问题", 5, user_id=7)
    assert [d.metadata["document_id"] for d in docs] == [32]


def test_rag_service_search_final_sources_exclude_deleting_document(monkeypatch):
    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    _patch_retrieve(monkeypatch, dense=dense)
    deletion_visibility.block(31)

    from app.schemas.rag import SearchRequest

    response = rs.RagService().search(SearchRequest(question="问题", k=5), user_id=7)
    assert [s.filename for s in response.sources] == ["doc-32.md"]


# ---------------------------------------------------------------------------
# Agent 知识库工具最终结果
# ---------------------------------------------------------------------------

def test_agent_search_tool_final_result_excludes_deleting_document(monkeypatch):
    from app.agent import tools as T

    dense = [(_chunk(31, 7, 1), 0.9), (_chunk(32, 7, 2), 0.8)]
    _patch_retrieve(monkeypatch, dense=dense)
    deletion_visibility.block(31)

    body = json.loads(_run(T._search_documents_impl(7, "问题", 5)))
    assert body["ok"] is True
    assert body["count"] == 1
    assert body["results"][0]["filename"] == "doc-32.md"


def test_agent_search_tool_returns_no_docs_when_only_deleting(monkeypatch):
    from app.agent import tools as T

    dense = [(_chunk(31, 7, 1), 0.9)]
    _patch_retrieve(monkeypatch, dense=dense)
    deletion_visibility.block(31)

    body = json.loads(_run(T._search_documents_impl(7, "问题", 5)))
    assert body["status"] == "no_docs"
    assert body["count"] == 0


def test_agent_get_document_tool_refuses_deleting_document(monkeypatch):
    from app.agent import tools as T

    async def fake(user_id, document_id):
        return SimpleNamespace(
            id=document_id,
            title="t",
            status="deleting",
            status_detail=None,
            created_at=None,
            content="正文",
        )

    monkeypatch.setattr(T, "_fetch_document", fake)
    body = json.loads(_run(T._get_document_impl(7, 31)))
    assert body["ok"] is False
    assert body["error_kind"] == "not_found"
    assert "正文" not in json.dumps(body, ensure_ascii=False)
