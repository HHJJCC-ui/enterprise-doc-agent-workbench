"""eval.metrics 单元测试。

被测：app/eval/metrics.py 全部 10 个纯函数。
本文件额外承担 4 个历史 bug 的**回归保护**（Task 12.6 验收时发现并修复）：

  1. first_hit_rank 曾把 `return 0` 缩进在 for 循环体内 → 只看第一条；
     正确答案排第 2/3 位时被误判为未命中（MRR 退化成 hit@1）。
  2. 空 docs 时 first_hit_rank 曾返回 None → reciprocal_rank(None) 抛 TypeError。
  3. percentile 曾返回 np.float32 → 落盘 json.dumps 抛 TypeError。
  4. redundancy 曾可能把对角线（自身相似度 1.0）计入均值。
"""
import json

import pytest
from langchain_core.documents import Document

from app.eval import metrics as m


def _d(filename: str, text: str) -> Document:
    return Document(page_content=text, metadata={"filename": filename})


# ==================== _matched ====================

def test_matched_requires_filename_and_all_evidence() -> None:
    assert m._matched(_d("a.md", "块重叠取百分之十"), "a.md", ["百分之十"]) is True


def test_matched_false_when_filename_differs() -> None:
    assert m._matched(_d("b.md", "百分之十"), "a.md", ["百分之十"]) is False


def test_matched_false_when_evidence_missing() -> None:
    assert m._matched(_d("a.md", "无关内容"), "a.md", ["百分之十"]) is False


def test_matched_empty_evidence_accepts_any_text() -> None:
    # all([]) 为 True —— 这就是"冻结集没有 expect_evidence 时退化为文件级判定"的机制
    assert m._matched(_d("a.md", "任意内容"), "a.md", []) is True


# ==================== hit_at_k / hit_doc_at_k ====================

def test_hit_at_k_true_when_block_matches() -> None:
    docs = [_d("a.md", "无关"), _d("a.md", "块重叠取百分之十")]
    assert m.hit_at_k(docs, expect_source="a.md", expect_evidence=["百分之十"]) is True


def test_hit_at_k_false_when_only_doc_matches() -> None:
    # 回归保护：文件名对但证据不在 → hit=False（但 hit_doc=True）
    docs = [_d("a.md", "无关内容")]
    assert m.hit_at_k(docs, expect_source="a.md", expect_evidence=["百分之十"]) is False
    assert m.hit_doc_at_k(docs, expect_source="a.md") is True


def test_hit_at_k_empty_docs() -> None:
    assert m.hit_at_k([], expect_source="a.md", expect_evidence=["x"]) is False


def test_hit_doc_at_k_empty_docs() -> None:
    assert m.hit_doc_at_k([], expect_source="a.md") is False


# ==================== first_hit_rank（历史 bug 1 & 2）====================

def test_first_hit_rank_position_1() -> None:
    docs = [_d("a.md", "百分之十"), _d("b.md", "x")]
    assert m.first_hit_rank(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 1


def test_first_hit_rank_scans_beyond_first_document() -> None:
    """历史 bug 1 的回归保护：正确答案在第 2 位时必须返回 2，而不是 0。"""
    docs = [_d("b.md", "无关"), _d("a.md", "百分之十")]
    assert m.first_hit_rank(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 2


def test_first_hit_rank_position_3() -> None:
    docs = [_d("b.md", "无关"), _d("c.md", "无关"), _d("a.md", "百分之十")]
    assert m.first_hit_rank(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 3


def test_first_hit_rank_returns_zero_when_absent() -> None:
    docs = [_d("b.md", "无关")]
    assert m.first_hit_rank(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 0


def test_first_hit_rank_empty_docs_returns_zero_not_none() -> None:
    """历史 bug 2 的回归保护：空 docs 必须返回 0（int），不能返回 None。"""
    rank = m.first_hit_rank([], expect_source="a.md", expect_evidence=["x"])
    assert rank == 0
    assert isinstance(rank, int)


def test_first_hit_rank_skips_doc_with_right_name_wrong_text() -> None:
    # 第 1 条文件名对但没证据；第 3 条才对 → 应返回 3
    docs = [_d("a.md", "无关"), _d("b.md", "无关"), _d("a.md", "百分之十")]
    assert m.first_hit_rank(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 3


# ==================== reciprocal_rank ====================

def test_reciprocal_rank_zero_is_zero() -> None:
    """历史 bug 2 的配套保护：rank=0 必须返回 0.0，不能崩。"""
    assert m.reciprocal_rank(0) == 0.0


def test_reciprocal_rank_one_is_one() -> None:
    assert m.reciprocal_rank(1) == 1.0


def test_reciprocal_rank_two_is_half() -> None:
    assert m.reciprocal_rank(2) == 0.5


# ==================== recall_at_k ====================

def test_recall_partial_coverage() -> None:
    docs = [_d("a.md", "百分之十")]
    assert m.recall_at_k(docs, expect_source="a.md", expect_evidence=["百分之十", "切点截断"]) == 0.5


def test_recall_full_coverage() -> None:
    docs = [_d("a.md", "百分之十，防止切点截断")]
    assert m.recall_at_k(docs, expect_source="a.md", expect_evidence=["百分之十", "切点截断"]) == 1.0


def test_recall_no_evidence_returns_zero() -> None:
    # 无证据点：recall 无定义，实现返回 0.0（调用方应改记 None，见 run_eval）
    docs = [_d("a.md", "x")]
    assert m.recall_at_k(docs, expect_source="a.md", expect_evidence=[]) == 0.0


def test_recall_source_not_found() -> None:
    docs = [_d("b.md", "百分之十")]
    assert m.recall_at_k(docs, expect_source="a.md", expect_evidence=["百分之十"]) == 0.0


def test_recall_empty_docs() -> None:
    assert m.recall_at_k([], expect_source="a.md", expect_evidence=["x"]) == 0.0


# ==================== doc_coverage ====================

def test_doc_coverage_counts_distinct_files() -> None:
    docs = [_d("a.md", "x"), _d("a.md", "y"), _d("b.md", "z")]
    assert m.doc_coverage(docs) == 2


def test_doc_coverage_empty() -> None:
    assert m.doc_coverage([]) == 0


# ==================== redundancy（历史 bug 4）====================

def test_redundancy_excludes_diagonal() -> None:
    """历史 bug 4 的回归保护。

    3 个向量：两个相同 + 一个正交。
      正确（triu 上三角 3 个元素）：(1.0 + 0 + 0) / 3 = 0.3333
      错误（sim.mean() 全部 9 个元素）：5 / 9 = 0.5556
    用 3 条而不是 2 条才能区分：2 条时两种算法都得 1.0，看不出差别。
    （实测：注入 sim.mean() 的错误实现后本断言失败，见变异验证记录）
    """
    value = m.redundancy([[1.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
    assert value == pytest.approx(1 / 3, abs=1e-6)


def test_redundancy_two_identical_is_one() -> None:
    assert m.redundancy([[1.0, 0.0], [1.0, 0.0]]) == pytest.approx(1.0, abs=1e-6)


def test_redundancy_orthogonal_is_zero() -> None:
    assert m.redundancy([[1.0, 0.0], [0.0, 1.0]]) == pytest.approx(0.0, abs=1e-6)


def test_redundancy_single_vector_is_zero() -> None:
    assert m.redundancy([[1.0, 0.0]]) == 0.0


def test_redundancy_empty_is_zero() -> None:
    assert m.redundancy([]) == 0.0


def test_redundancy_handles_zero_vector_without_nan() -> None:
    # 零向量归一化时分母被替换为 1，不应产生 NaN
    value = m.redundancy([[0.0, 0.0], [1.0, 0.0]])
    assert value == pytest.approx(0.0, abs=1e-6)


# ==================== percentile（历史 bug 3）====================

def test_percentile_p50() -> None:
    assert m.percentile([1, 2, 3, 4], 50) == pytest.approx(2.5)


def test_percentile_returns_python_float() -> None:
    """历史 bug 3 的回归保护：必须返回 float，不能是 np.float32。"""
    value = m.percentile([1.0, 2.0, 3.0], 95)
    assert type(value) is float


def test_percentile_result_is_json_serializable() -> None:
    """历史 bug 3 的直接复现：np.float32 会让 json.dumps 抛 TypeError。"""
    value = m.percentile([1.0, 2.0, 3.0], 50)
    assert json.dumps({"p": value}) == '{"p": 2.0}'


def test_percentile_empty_returns_zero() -> None:
    assert m.percentile([], 50) == 0.0


# ==================== majority ====================

def test_majority_true_when_more_than_half() -> None:
    assert m.majority([True, True, False]) is True


def test_majority_false_when_exactly_half() -> None:
    # 严格多数：2/4 不算通过
    assert m.majority([True, True, False, False]) is False


def test_majority_false_when_less_than_half() -> None:
    assert m.majority([True, False, False]) is False


def test_majority_empty_is_false() -> None:
    assert m.majority([]) is False


def test_majority_single_true() -> None:
    assert m.majority([True]) is True
