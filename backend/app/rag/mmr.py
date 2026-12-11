"""
MMR（Maximal Marginal Relevance，最大边际相关性）—— 在候选池中去冗余。

职责边界：
    只负责按照 MMR 公式从候选文档中挑选 k 条。
    不负责检索、Embedding、Milvus 操作，也不修改文档原有的分数。

为什么自己实现，而不是直接使用 LangChain 的 MMR 检索接口：
    1. 当前项目需要保留已有的检索分数，避免丢失 vector_score 等元数据。
    2. 当前项目已经完成 Hybrid Retrieval 和 RRF 融合，
       不希望 MMR 内部重新检索而绕过现有检索流程。
    3. 当前项目需要支持已经生成的查询向量和多查询扩展后的候选池。

为什么将 MMR 放在 Reranker 之前：
    MMR 使用向量相似度进行候选去冗余。
    Reranker 使用查询与文档的交互特征重新评估相关性。
    两者的判断依据不同。

    当前项目的冻结集实验表明，将 MMR 放在 Reranker 之后，
    会导致用例 #6 从命中变为未命中（6/6 → 5/6）。
    因此当前方案将 MMR 放在 Reranker 之前。
    该顺序依据当前项目的实验结果确定。

公式：
    MMR(d) = lambda * sim(d, q)
             - (1 - lambda) * max(sim(d, s)), s ∈ S

其中：
    C：候选文档集合。
    S：已经选中的文档集合。
    q：查询向量。
    d：当前待选择的候选文档。
    sim(d, q)：候选文档与查询的余弦相似度。
    max(sim(d, s))：候选文档与已选文档集合中的最大余弦相似度。
    lambda：相关性与去冗余之间的权衡参数。

注意：
    lambda 越大，越重视查询相关性。
    lambda 越小，越重视候选文档之间的差异性。
"""

from collections.abc import Sequence

import numpy as np
from langchain_core.documents import Document


def mmr_select(
    candidates: list[Document],
    *,
    query_vector: Sequence[float],
    vectors: dict[int, Sequence[float]],
    k: int = 5,
    lambda_mult: float = 0.5,
) -> list[Document]:
    """
    从 candidates 中按照 MMR 公式挑选 k 条文档。

    参数：
        candidates:
            候选文档列表。原始顺序作为平局时的稳定排序依据。

        query_vector:
            查询向量。

        vectors:
            以 Milvus 主键 pk 为键、文档向量为值的映射。

        k:
            期望返回的文档数量，必须为正整数。

        lambda_mult:
            相关性与去冗余的权衡参数，取值范围为 [0, 1]。

    返回：
        新的文档列表，不修改 candidates 和原有文档元数据。

        有向量的文档参与 MMR 选择。
        缺少向量的文档不参与 MMR，并在结果末尾按原始顺序补入，
        但返回数量不会超过 k。

    注意：
        当候选数量不超过 k 时，直接返回原始候选列表的副本。
    """

    # 1. 检查 k 是否为正整数。
    # bool 是 int 的子类，因此需要单独排除 True 和 False。
    if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
        raise ValueError(f"k 必须为正整数，收到 {k!r}")

    # 2. 检查 lambda_mult 是否位于 [0, 1]。
    if (
        isinstance(lambda_mult, bool)
        or not isinstance(lambda_mult, (int, float, np.integer, np.floating))
        or not np.isfinite(lambda_mult)
        or not 0.0 <= lambda_mult <= 1.0
    ):
        raise ValueError(
            f"lambda_mult 必须是 [0, 1] 范围内的有限数值，"
            f"收到 {lambda_mult!r}"
        )

    # 将权衡参数统一转换为浮点数。
    lambda_mult = float(lambda_mult)

    # 3. 候选数量不超过 k 时，无须执行 MMR。
    if len(candidates) <= k:
        return list(candidates)

    # 4. 分离有向量和缺少向量的候选文档。
    usable: list[Document] = []
    missing: list[Document] = []

    for doc in candidates:
        # 获取文档对应的 Milvus 主键。
        pk = doc.metadata.get("pk")

        # 没有主键，或者主键对应的向量不存在，则无法参与 MMR。
        if pk is None or int(pk) not in vectors:
            missing.append(doc)
        else:
            usable.append(doc)

    # 5. 如果所有候选都缺少向量，则退化为按原始顺序返回前 k 条。
    if not usable:
        return list(candidates)[:k]

    # 6. 将候选文档向量组合成二维 NumPy 数组。
    # matrix.shape = (候选文档数量, 向量维度)
    matrix = np.asarray(
        [vectors[int(doc.metadata["pk"])] for doc in usable],
        dtype=np.float32,
    )

    # 检查候选向量是否为二维数组。
    if matrix.ndim != 2:
        raise ValueError(
            f"候选向量必须组成二维数组，实际形状为 {matrix.shape}"
        )

    # 检查候选向量是否包含 NaN 或无穷大。
    if not np.all(np.isfinite(matrix)):
        raise ValueError("候选向量包含 NaN 或无穷大")

    # 7. 计算每个候选向量的 L2 范数。
    # keepdims=True 保留列维度，方便后续逐行归一化。
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)

    # 将范数为 0 的分母替换为 1，避免除以零。
    # 注意：零向量归一化后仍然是零向量。
    norms[norms == 0] = 1.0

    # 将候选向量归一化。
    matrix = matrix / norms

    # 8. 将查询向量转换为一维 NumPy 数组。
    query = np.asarray(query_vector, dtype=np.float32)

    # 检查查询向量是否为一维数组。
    if query.ndim != 1:
        raise ValueError(
            f"查询向量必须是一维数组，实际形状为 {query.shape}"
        )

    # 检查查询向量与候选向量的维度是否一致。
    if query.shape[0] != matrix.shape[1]:
        raise ValueError(
            f"查询向量维度 {query.shape[0]} "
            f"与候选向量维度 {matrix.shape[1]} 不一致"
        )

    # 检查查询向量是否包含 NaN 或无穷大。
    if not np.all(np.isfinite(query)):
        raise ValueError("查询向量包含 NaN 或无穷大")

    # 9. 归一化查询向量。
    query_norm = float(np.linalg.norm(query))

    # 零向量无法提供有效的方向信息，避免除以零。
    if query_norm == 0.0:
        query = np.zeros_like(query)
    else:
        query = query / query_norm

    # 10. 计算每篇候选文档与查询的余弦相似度。
    # relevance.shape = (n,)
    relevance = matrix @ query

    # 11. 计算候选文档两两之间的余弦相似度。
    # similarity.shape = (n, n)
    similarity = matrix @ matrix.T

    # 12. 确定参与 MMR 的候选数量和目标选择数量。
    count = len(usable)
    target = min(k, count)

    # 保存已经被 MMR 选中的候选文档索引。
    selected: list[int] = []

    # True 表示尚未选中，False 表示已经选中。
    alive = np.ones(count, dtype=bool)

    # 记录每篇候选文档与已选文档集合之间的最大相似度。
    # 初始时尚无已选文档，因此暂时初始化为 0。
    max_sim = np.zeros(count, dtype=np.float32)

    # 13. 迭代选择 MMR 分数最高的候选文档。
    while len(selected) < target:

        # 计算 MMR 分数：
        # 相关性越高越好；与已选文档越相似，惩罚越大。
        score = (
            lambda_mult * relevance
            - (1.0 - lambda_mult) * max_sim
        )

        # 将已经选中的文档排除，防止重复选择。
        score[~alive] = -np.inf

        # 找到当前 MMR 分数最高的文档索引。
        # np.argmax 在平局时返回第一个最大值，因此保留原始候选顺序。
        best = int(np.argmax(score))

        # 将该文档加入已选索引列表。
        selected.append(best)

        # 标记该文档已经被选中。
        alive[best] = False

        # 更新每篇候选文档与已选文档集合之间的最大相似度。
        # 第一次选择时直接初始化，避免负相似度被初始的 0 截断。
        if len(selected) == 1:
            max_sim[:] = similarity[best]
        else:
            np.maximum(
                max_sim,
                similarity[best],
                out=max_sim,
            )

    # 14. 根据选中的索引，获取对应文档。
    picked = [usable[i] for i in selected]

    # 15. 如果选出的有向量文档不足 k 条，
    # 按原始顺序补入缺少向量的文档，但不超过 k 条。
    for doc in missing:
        if len(picked) >= k:
            break
        picked.append(doc)

    # 16. 返回 MMR 选择结果，不修改原始候选列表。
    return picked