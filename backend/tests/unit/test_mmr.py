"""mmr.mmr_select 单元测试。

被测：app/rag/mmr.py 的 mmr_select
依据：公式 MMR = argmax[ λ·sim(d,q) − (1−λ)·max sim(d,s) ]，
      实现里第一轮 max_sim 全 0（所以首条按相关性选），
      之后用 np.maximum 累积"与已选集合的最大相似度"。
用固定小向量，不调用 Embedding。
"""
import pytest
from langchain_core.documents import Document

from app.rag.mmr import mmr_select


def _d(pk: int) -> Document:
    return Document(page_content=f"t{pk}", metadata={"pk": pk})


# pk1 与 pk2 高度相似；pk3、pk4 各自独立
VECS = {
    1: [1.0, 0.0, 0.0, 0.0],
    2: [0.99, 0.10, 0.0, 0.0],
    3: [0.0, 1.0, 0.0, 0.0],
    4: [0.0, 0.0, 1.0, 0.0],
}
QUERY = [1.0, 0.05, 0.0, 0.0]
CANDS = [_d(1), _d(2), _d(3), _d(4)]


# ---------- 参数校验 ----------

@pytest.mark.parametrize("bad_k", [0, -1, True, 1.5])
def test_invalid_k_rejected(bad_k) -> None:
    with pytest.raises(ValueError, match="k"):
        mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=bad_k)


@pytest.mark.parametrize("bad_lambda", [1.5, -0.1, float("nan")])
def test_invalid_lambda_rejected(bad_lambda) -> None:
    with pytest.raises(ValueError, match="lambda_mult"):
        mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=2, lambda_mult=bad_lambda)


def test_dimension_mismatch_rejected() -> None:
    with pytest.raises(ValueError, match="维度"):
        mmr_select(CANDS, query_vector=[1.0, 0.0], vectors=VECS, k=2)


# ---------- 候选数 <= k：原样返回 ----------

def test_candidates_equal_k_returned_as_is() -> None:
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=4)
    assert [d.metadata["pk"] for d in out] == [1, 2, 3, 4]


def test_k_larger_than_candidates_returned_as_is() -> None:
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=99)
    assert [d.metadata["pk"] for d in out] == [1, 2, 3, 4]


def test_single_candidate() -> None:
    out = mmr_select([_d(1)], query_vector=QUERY, vectors=VECS, k=3)
    assert [d.metadata["pk"] for d in out] == [1]


def test_empty_candidates() -> None:
    assert mmr_select([], query_vector=QUERY, vectors=VECS, k=3) == []


# ---------- lambda 两端 ----------

def test_lambda_one_is_pure_relevance_order() -> None:
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=3, lambda_mult=1.0)
    assert [d.metadata["pk"] for d in out] == [1, 2, 3]


def test_lambda_zero_first_pick_follows_candidate_order() -> None:
    # λ=0 时第一轮所有分数为 0，argmax 返回第一个
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=3, lambda_mult=0.0)
    assert out[0].metadata["pk"] == 1


def test_lambda_zero_prefers_diverse_after_first() -> None:
    # 第一轮选 pk1 后，第二轮应避开与 pk1 最像的 pk2
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=3, lambda_mult=0.0)
    assert [d.metadata["pk"] for d in out] == [1, 3, 4]


def test_lambda_half_penalizes_similar_candidate() -> None:
    # λ=0.5 时 pk2（与 pk1 相似度 0.99+）应被压低，不能进 top-2
    out = mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=2, lambda_mult=0.5)
    assert 2 not in [d.metadata["pk"] for d in out]


def test_lambda_half_differs_from_lambda_one() -> None:
    a = [d.metadata["pk"] for d in mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=2, lambda_mult=0.5)]
    b = [d.metadata["pk"] for d in mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=2, lambda_mult=1.0)]
    assert a != b


# ---------- 缺向量 ----------

def test_missing_vectors_appended_at_tail() -> None:
    # 只有 pk1、pk3 有向量；pk2、pk4 补在末尾
    out = mmr_select(CANDS, query_vector=QUERY, vectors={1: VECS[1], 3: VECS[3]}, k=3)
    pks = [d.metadata["pk"] for d in out]
    assert len(out) == 3
    assert set(pks[:2]) == {1, 3}
    assert pks[2] == 2


def test_all_vectors_missing_falls_back_to_original_order() -> None:
    out = mmr_select(CANDS, query_vector=QUERY, vectors={}, k=2)
    assert [d.metadata["pk"] for d in out] == [1, 2]


def test_candidate_without_pk_treated_as_missing() -> None:
    no_pk = Document(page_content="no-pk", metadata={})
    out = mmr_select([_d(1), no_pk, _d(3)], query_vector=QUERY, vectors=VECS, k=2)
    assert len(out) == 2


# ---------- 稳定性与副作用 ----------

def test_repeated_calls_are_stable() -> None:
    a = [d.metadata["pk"] for d in mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=3, lambda_mult=0.5)]
    b = [d.metadata["pk"] for d in mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=3, lambda_mult=0.5)]
    assert a == b


def test_input_order_not_mutated() -> None:
    before = [d.metadata["pk"] for d in CANDS]
    mmr_select(CANDS, query_vector=QUERY, vectors=VECS, k=2, lambda_mult=0.5)
    assert [d.metadata["pk"] for d in CANDS] == before


def test_identical_vectors_tie_broken_by_candidate_order() -> None:
    # 四个候选向量完全相同 -> 相关性相同、相似度相同 -> 平局按候选顺序
    same = {i: [1.0, 0.0] for i in (1, 2, 3, 4)}
    out = mmr_select(CANDS, query_vector=[1.0, 0.0], vectors=same, k=2, lambda_mult=1.0)
    assert [d.metadata["pk"] for d in out] == [1, 2]
