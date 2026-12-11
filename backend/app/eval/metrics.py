"""检索评估指标 —— 全部是纯函数。

职责边界：
    只做「给定检索结果 + 期望 → 算一个数」。
    不检索、不读文件、不碰 Milvus、不调模型、不写磁盘。

为什么单独抽成模块：
    指标是评估框架里唯一需要反复验证正确性的部分。
    纯函数才能单测；混在 CLI 里就只能靠"跑一遍看数字像不像"。
"""

from collections.abc import Sequence

import numpy as np
from langchain_core.documents import Document


# 创建一个辅助函数，输入一个文本块，检查它是否满足两个条件：1. 来源文件名正确。2. 正文包含全部预期证据。
def _matched(
        doc: Document,
        expect_source: str,
        expect_evidence: Sequence[str],
) -> bool:
    """
    文档块是否匹配预期。
    检查文档的来源文件名是否与预期一致，正文是否包含全部预期证据。
    """
    # 检查来源文件名是否匹配
    if doc.metadata.get("filename") != expect_source:
        # 来源文件名不匹配，直接返回 False
        return False
    # 检查正文是否包含全部预期证据
    return all(
        eva in doc.page_content
        for eva in expect_evidence
    )


# 创建一个函数，输入前 \(k\) 条检索结果，逐条检查，只要有一条通过 _matched()，就返回 True；否则返回 False。
def hit_at_k(
        docs: Sequence[Document],
        *,
        expect_source: str,
        expect_evidence: Sequence[str],
) -> bool:
    """块级命中：文件名 + 证据都对。"""
    return any(
        _matched(doc, expect_source, expect_evidence)
        for doc in docs
    )


# 创建一个函数，输入前 \(k\) 条检索结果，逐条检查，只要文档名匹配，就返回 True；否则返回 False。
def hit_doc_at_k(
        docs: Sequence[Document],
        *,
        expect_source: str,
) -> bool:
    """文档级命中：文件名对。"""
    return any(
        doc.metadata.get("filename") == expect_source
        for doc in docs
    )


# 创建一个函数，用于得到第一次完整命中的结果排名第几
def first_hit_rank(
        docs: Sequence[Document],
        *,
        expect_source: str,
        expect_evidence: Sequence[str],
) -> int:
    """第一个块级命中所在的排名（1-based）；未命中返回 0。"""
    for index, doc in enumerate(docs, start=1):
        # 检查文档是否匹配预期
        if _matched(
                doc, expect_source, expect_evidence
        ):
            return index
        # 如果没有匹配的文档，返回 0
    return 0


# 创建一个函数把排名转换为分数
def reciprocal_rank(rank: int) -> float:
    """倒数排名,如果排名为 0，返回 0。"""
    return 1.0 / rank if rank > 0 else 0.0


# 创建一个函数来计算证据覆盖率（命中率 = 命中的证据数 / 总证据数）
def recall_at_k(
        docs: Sequence[Document],
        *,
        expect_source: str,
        expect_evidence: Sequence[str],
) -> float:
    """证据覆盖率（命中率 = 命中的证据数 / 总证据数）"""
    # 如果预期证据为空，返回 0
    if not expect_evidence:
        return 0.0
    # 取出所有证据的文档
    texts = [doc.page_content for doc in docs if doc.metadata.get("filename") == expect_source]
    # 如果没有证据，返回 0
    if not texts:
        return 0.0
    # 预期证据数
    total_evidence = len(expect_evidence)
    # 命中证据数
    hit_evidence = sum(1 for eva in expect_evidence if any(eva in text for text in texts))
    # 返回命中率
    return hit_evidence / total_evidence


# 创建一个函数用于统计不同来源文件的数量
def doc_coverage(docs: Sequence[Document]) -> int:
    """不同来源文件的数量"""
    return len({doc.metadata.get("filename") for doc in docs})


# 创建一个函数，来计算检索结果的相似度
def redundancy(
        vectors: Sequence[Sequence[float]],
) -> float:
    """
    top-k 向量之间的平均两两余弦相似度。
    必须排除对角线：np.triu_indices(n, 1) 只取上三角，
    否则每个向量与自身的相似度 1.0 会把均值抬高。
    """
    # 统计向量数量
    count = len(vectors)
    # 如果向量数量小于 2，返回 0
    if count < 2:
        return 0.0

    # 把向量矩阵化
    matrix = np.array(vectors, dtype=np.float32)
    # 计算每个向量的范数
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    # 把0范数的向量设为1，避免除0错误
    norms[norms == 0.0] = 1.0
    # 归一化
    matrix = matrix / norms
    # 计算文档与候选文档之间的相似度
    similarities = matrix @ matrix.T
    # 取出上三角的索引对
    upper = np.triu_indices(count, 1)
    # 返回上三角的平均值
    return float(np.mean(similarities[upper]).mean())


# 创建一个函数来计算百分位数
def percentile(
        values: Sequence[float],
        p: float,
) -> float:
    """计算百分位数"""
    # 判断values是否为空
    if not values:
        return 0.0
    # 计算百分位数
    return float(np.percentile(
        (np.array(values, dtype=np.float32)),
        p,
    ))


# 创建一个函数,判断一组布尔值中，True 的数量是否严格超过一半
def majority(flags: Sequence[bool]) -> bool:
    """判断一组布尔值中，True 的数量是否严格超过一半"""
    # 判断flags是否为空
    if not flags:
        return False
    #如果true的数量超过一半，返回true
    return sum(1 for flag in flags if flag) * 2 > len(flags)
