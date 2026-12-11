"""Agent 图测试。

不依赖真实 Milvus / LLM：
    _retrieve 用 monkeypatch 替换（通过 nodes.rs 访问），
    get_llm 用假对象替换（记录调用次数）。
"""
from langchain_core.documents import Document
from langchain_core.messages import AIMessage

from app.agent import nodes
from app.agent.graph import build_graph


class _FakeLLM:
    """假模型：只记调用次数，返回固定 AIMessage。"""

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return AIMessage(
            content="块大小 500，块重叠 150。",
            response_metadata={"model_name": "fake-model"},
        )


def _doc(pk: int = 1, rerank_score: float | None = 0.9) -> Document:
    """构造一个候选块。

    rerank_score 默认 0.9 —— 高于 nodes.MIN_RERANK_SCORE，表示"确实相关"。
    传 None 模拟 rerank 关闭（metadata 里没有这个键）。
    """
    metadata = {"pk": pk, "filename": "rag.md", "file_type": "markdown"}
    if rerank_score is not None:
        metadata["rerank_score"] = rerank_score
    return Document(
        page_content="块大小 500，块重叠 150。",
        metadata=metadata,
    )


def _run(monkeypatch, *, docs=None, raises=None):
    """跑一次图，返回 (最终 state, 假 LLM)。"""
    fake = _FakeLLM()
    monkeypatch.setattr(nodes, "get_llm", lambda temperature=None: fake)

    def _fake_retrieve(question, k, *, user_id, use_rewrite=False):
        if raises is not None:
            raise raises
        return (docs or [], [])

    monkeypatch.setattr(nodes.rs, "_retrieve", _fake_retrieve)

    graph = build_graph()
    out = graph.invoke({"question": "块大小多少", "user_id": 52, "k": 3})
    return out, fake


def test_graph_compiles() -> None:
    assert build_graph() is not None


def test_with_results_goes_to_generate(monkeypatch) -> None:
    out, fake = _run(monkeypatch, docs=[_doc()])
    assert out["route"] == "generate"
    assert out["answer"]
    assert fake.calls == 1
    assert len(out["sources"]) == 1


def test_empty_retrieval_refuses_without_llm(monkeypatch) -> None:
    """核心验收：检索为空时走 refuse，且 LLM 一次都不调。"""
    out, fake = _run(monkeypatch, docs=[])
    assert out["route"] == "refuse"
    assert out["answer"] == nodes.REFUSE_TEXT
    assert fake.calls == 0
    assert out["sources"] == []
    assert out["error"] == ""


def test_retrieve_error_refuses_without_llm(monkeypatch) -> None:
    out, fake = _run(monkeypatch, raises=RuntimeError("milvus down"))
    assert out["route"] == "refuse"
    assert fake.calls == 0
    assert "RuntimeError" in out["error"]


def test_generate_records_model_name(monkeypatch) -> None:
    out, _ = _run(monkeypatch, docs=[_doc()])
    assert out["model"] == "fake-model"


def test_refuse_leaves_model_empty(monkeypatch) -> None:
    out, _ = _run(monkeypatch, docs=[])
    assert out["model"] == ""


# ---------- 相关度门槛（Top-K 永远返回 k 条，所以"非空"不等于"有资料"）----------

def test_low_rerank_score_refuses_without_llm(monkeypatch) -> None:
    """实测：问"食堂午饭几点开"仍会返回 3 条不相关块（rerank 0.00~0.11）。

    没有这道门槛，拒答分支就是死代码，那次 LLM 调用白花。
    """
    out, fake = _run(monkeypatch, docs=[_doc(1, rerank_score=0.01), _doc(2, rerank_score=0.002)])
    assert out["route"] == "refuse"
    assert out["answer"] == nodes.REFUSE_TEXT
    assert fake.calls == 0
    assert out["sources"] == []
    assert out["error"].startswith("low_relevance")


def test_score_just_below_threshold_refuses(monkeypatch) -> None:
    # 门槛是严格小于：正好等于 0.5 视为"够相关"
    below = nodes.MIN_RERANK_SCORE - 0.001
    out, fake = _run(monkeypatch, docs=[_doc(1, rerank_score=below)])
    assert out["route"] == "refuse"
    assert fake.calls == 0


def test_score_at_threshold_generates(monkeypatch) -> None:
    out, fake = _run(monkeypatch, docs=[_doc(1, rerank_score=nodes.MIN_RERANK_SCORE)])
    assert out["route"] == "generate"
    assert fake.calls == 1


def test_max_score_used_not_first(monkeypatch) -> None:
    # 用 max 而不是 docs[0]：避免排序意外时把"有一条很相关"误判成"都不相关"
    out, fake = _run(monkeypatch, docs=[_doc(1, rerank_score=0.01), _doc(2, rerank_score=0.95)])
    assert out["route"] == "generate"
    assert fake.calls == 1


def test_missing_rerank_score_falls_back_to_generate(monkeypatch) -> None:
    """rerank 关闭时 metadata 没有 rerank_score → 无法判断 → 退回生成，不瞎拒答。"""
    out, fake = _run(monkeypatch, docs=[_doc(1, rerank_score=None)])
    assert out["route"] == "generate"
    assert fake.calls == 1
