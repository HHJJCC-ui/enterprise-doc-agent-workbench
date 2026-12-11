"""hybrid.rrf_fuse_many 单元测试。

被测：app/rag/hybrid.py 的 rrf_fuse_many / rrf_fuse
依据：实现里的公式 slot["rrf_scores"] += 1.0 / (rrf_k + rank)，rank 从 1 开始，
      排序键 (-rrf_scores, pk)，同一 score_key 多路写入取 max。

期望值全部按公式手算，不是猜的：
  k=60，路1: A(1) B(2) C(3)，路2: B(1) D(2) A(3)
  A = 1/61 + 1/63 = 0.032266
  B = 1/62 + 1/61 = 0.032522   ← 最高（两路都靠前）
  C = 1/63        = 0.015873
  D = 1/62        = 0.016129
  排序：B > A > D > C
"""
import pytest
from langchain_core.documents import Document

from app.rag.hybrid import rrf_fuse, rrf_fuse_many


def _d(pk: int, text: str = "") -> Document:
    return Document(page_content=text or f"doc-{pk}", metadata={"pk": pk, "filename": f"f{pk}.md"})


# ---------- 核心：多路融合的分数与排序 ----------

def test_two_way_fusion_scores_and_order() -> None:
    dense = [(_d(1), 0.9), (_d(2), 0.8), (_d(3), 0.7)]
    sparse = [(_d(2), -5.0), (_d(4), -6.0), (_d(1), -7.0)]

    fused = rrf_fuse_many([dense, sparse], score_keys=["vector_score", "bm25_score"], rrf_k=60)

    assert [d.metadata["pk"] for d in fused] == [2, 1, 4, 3]

    by_pk = {d.metadata["pk"]: d for d in fused}
    assert by_pk[2].metadata["rrf_scores"] == pytest.approx(1 / 62 + 1 / 61)
    assert by_pk[1].metadata["rrf_scores"] == pytest.approx(1 / 61 + 1 / 63)
    assert by_pk[4].metadata["rrf_scores"] == pytest.approx(1 / 62)
    assert by_pk[3].metadata["rrf_scores"] == pytest.approx(1 / 63)


def test_original_scores_recorded_per_route() -> None:
    dense = [(_d(1), 0.9)]
    sparse = [(_d(1), -5.0)]
    fused = rrf_fuse_many([dense, sparse], score_keys=["vector_score", "bm25_score"], rrf_k=60)
    assert fused[0].metadata["vector_score"] == pytest.approx(0.9)
    assert fused[0].metadata["bm25_score"] == pytest.approx(-5.0)


def test_missing_route_score_is_none() -> None:
    # 只被 dense 召回：bm25_score 必须是 None，不能伪造 0.0
    fused = rrf_fuse_many([[(_d(1), 0.9)], [(_d(2), -5.0)]],
                          score_keys=["vector_score", "bm25_score"], rrf_k=60)
    by_pk = {d.metadata["pk"]: d for d in fused}
    assert by_pk[1].metadata["vector_score"] == pytest.approx(0.9)
    assert by_pk[1].metadata["bm25_score"] is None
    assert by_pk[2].metadata["vector_score"] is None
    assert by_pk[2].metadata["bm25_score"] == pytest.approx(-5.0)


def test_same_score_key_takes_max_across_routes() -> None:
    # 多个 query 都召回同一块时，保留"最相似的那次"，不是最后一次覆盖
    route_a = [(_d(1), 0.50)]
    route_b = [(_d(1), 0.82)]
    route_c = [(_d(1), 0.61)]
    fused = rrf_fuse_many([route_a, route_b, route_c],
                          score_keys=["vector_score", "vector_score", "vector_score"], rrf_k=60)
    assert fused[0].metadata["vector_score"] == pytest.approx(0.82)


def test_score_key_none_contributes_rank_only() -> None:
    fused = rrf_fuse_many([[(_d(1), 0.9)], [(_d(1), 0.1)]],
                          score_keys=["vector_score", None], rrf_k=60)
    assert fused[0].metadata["vector_score"] == pytest.approx(0.9)
    assert fused[0].metadata["bm25_score"] is None
    # 两路都贡献了排名
    assert fused[0].metadata["rrf_scores"] == pytest.approx(1 / 61 + 1 / 61)


# ---------- 边界 ----------

def test_empty_lists_returns_empty() -> None:
    assert rrf_fuse_many([], score_keys=[]) == []


def test_all_routes_empty_returns_empty() -> None:
    assert rrf_fuse_many([[], []], score_keys=["vector_score", "bm25_score"]) == []


def test_single_route_preserves_order() -> None:
    dense = [(_d(1), 0.9), (_d(2), 0.8), (_d(3), 0.7)]
    fused = rrf_fuse_many([dense], score_keys=["vector_score"], rrf_k=60)
    assert [d.metadata["pk"] for d in fused] == [1, 2, 3]
    assert fused[0].metadata["rrf_scores"] == pytest.approx(1 / 61)


def test_tie_broken_by_pk_ascending() -> None:
    # 两路完全对称 -> 同分 -> 按 pk 升序，保证结果可复现
    dense = [(_d(1), 0.9), (_d(2), 0.8)]
    sparse = [(_d(2), -1.0), (_d(1), -2.0)]
    fused = rrf_fuse_many([dense, sparse], score_keys=["vector_score", "bm25_score"], rrf_k=60)
    assert fused[0].metadata["rrf_scores"] == pytest.approx(fused[1].metadata["rrf_scores"])
    assert [d.metadata["pk"] for d in fused] == [1, 2]


# ---------- 参数校验 ----------

def test_rrf_k_must_be_positive() -> None:
    with pytest.raises(ValueError, match="rrf_k"):
        rrf_fuse_many([[(_d(1), 0.9)]], score_keys=["vector_score"], rrf_k=0)


def test_rrf_k_negative_rejected() -> None:
    with pytest.raises(ValueError, match="rrf_k"):
        rrf_fuse_many([[(_d(1), 0.9)]], score_keys=["vector_score"], rrf_k=-1)


def test_score_keys_length_mismatch_rejected() -> None:
    with pytest.raises(ValueError, match="长度不一致"):
        rrf_fuse_many([[(_d(1), 0.9)]], score_keys=["vector_score", "bm25_score"])


def test_missing_pk_rejected() -> None:
    doc = Document(page_content="x", metadata={"filename": "a.md"})
    with pytest.raises(ValueError, match="pk"):
        rrf_fuse_many([[(doc, 0.9)]], score_keys=["vector_score"])


# ---------- 两路封装 rrf_fuse ----------

def test_rrf_fuse_wrapper_matches_many() -> None:
    dense = [(_d(1), 0.9), (_d(2), 0.8)]
    sparse = [(_d(2), -1.0), (_d(3), -2.0)]
    a = rrf_fuse(dense, sparse, rrf_k=60)
    b = rrf_fuse_many([dense, sparse], score_keys=["vector_score", "bm25_score"], rrf_k=60)
    assert [d.metadata["pk"] for d in a] == [d.metadata["pk"] for d in b]
    for x, y in zip(a, b):
        assert x.metadata["rrf_scores"] == pytest.approx(y.metadata["rrf_scores"])
