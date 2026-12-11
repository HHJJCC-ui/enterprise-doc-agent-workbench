"""
RRF（Reciprocal Rank Fusion）—— 把两路召回按排名融合成一路。
职责边界：
    只做「融合 + 去重 + 排序」，纯函数。
    不做向量化、不做检索、不碰 Milvus、不调用任何网络。

为什么用 RRF 而不是加权分数：
    COSINE 是 0~1 的相似度，BM25 是无界分（实测负数 -1.027）。
    直接加权必须先把两者归一化，而归一化对候选集分布敏感 ——
    换个查询、换个 k，同一篇文档的归一化分就变了。
    RRF 只用**排名**：score = Σ 1/(rrf_k + rank)，与分数量纲无关。

为什么用 metadata["pk"] 去重：
    它是 Milvus 主键，全局唯一；用 (document_id, chunk_index) 也可以，
    但 pk 已经在返回结果里，不需要额外假设。
"""
from langchain_core.documents import Document

# 文献默认值。越大越"平权"（把排名差异压平）。
DEFAULT_RRF_K = 60


# 计算 RRF 分数。
# 通用的多路融合函数，可以融合两路、三路或更多路结果
def rrf_fuse_many(
        lists: list[list[tuple[Document, float]]],
        *,
        score_keys: list[str | None],
        rrf_k: int = DEFAULT_RRF_K,
) -> list[Document]:
    """
    把 N 路召回按排名融合成一路。
    score_keys 与 lists 等长：
    "vector_score" / "bm25_score"  把这一路的原始分写进 metadata
    None                           这一路只贡献排名，不记分
    同一个 score_key 被多路写入时取 **max**：
    多个 query 都召回同一块时，保留"最相似的那次"，而不是最后一次覆盖。
    """
    # 判断平滑参数是否为正整数
    if rrf_k <= 0:
        raise ValueError(f"rrf_k 必须为正整数，收到 {rrf_k!r}")

    # 判断 score_keys 是否与 lists 等长
    if len(score_keys) != len(lists):
        raise ValueError(
            f"lists 与 score_keys 长度不一致：{len(lists)} vs {len(score_keys)}"
        )

    # 创建一个空列表来存储融合后的文档
    slots: dict[int, dict] = {}

    # 把多个可迭代对象中的对应元素组合起来
    for items, score_key in zip(lists, score_keys):
        # 遍历每个文档,取出文档块和分数,并根据排名更新 slots
        for rank, (doc, score) in enumerate(items, start=1):
            # 如果没有pk,则抛出异常
            pk = doc.metadata.get("pk")
            if pk is None:
                raise ValueError(
                    "候选缺少 metadata['pk']，无法去重。"
                    "请通过 vectorstore.search() / search_sparse() 获取候选。"
                )
            # 查找这篇文档是否已经进入 slots 中
            slot = slots.get(int(pk))
            # 如果槽不存在,则创建一个空字典
            if slot is None:
                slot = {
                    "doc": doc,
                    "scores": {},
                    "rrf_scores": 0.0,
                }
                # 给当前文档的槽赋值
                slots[int(pk)] = slot
            # 计算当前文档的 RRF 分数
            slot["rrf_scores"] += 1.0 / (rrf_k + rank)

            # 如果当前检索路有分数保存字段，才执行后面的原始分数记录操作。
            if score_key:
                # 获取之前保存的分数
                prev = slot["scores"].get(score_key)
                # 把分数变成 float 类型
                value = float(score)

                # 决定保存哪个分数
                slot["scores"][score_key] = value if prev is None else max(prev, value)

    # 构造融合后的文档列表
    fused = [
        Document(
            page_content=slot["doc"].page_content,
            metadata={
                **slot["doc"].metadata,
                "vector_score": slot["scores"].get("vector_score"),
                "bm25_score": slot["scores"].get("bm25_score"),
                "rrf_scores": slot["rrf_scores"],
            }
        )
        for slot in slots.values()
    ]

    # 根据 RRF 分数倒序排序
    fused.sort(key=lambda d: (-d.metadata["rrf_scores"], int(d.metadata["pk"])))
    return fused


# 把原来的两路 RRF 融合函数封装起来，调用通用的 rrf_fuse_many()，将向量检索（Dense）和关键词检索（Sparse/BM25）的结果融合成一个文档列表。
def rrf_fuse(
        dense: list[tuple[Document, float]],
        sparse: list[tuple[Document, float]],
        *,
        rrf_k: int = DEFAULT_RRF_K,
) -> list[Document]:
    return rrf_fuse_many(
        lists=[dense, sparse],
        score_keys=["vector_score", "bm25_score"],
        rrf_k=rrf_k,
    )
