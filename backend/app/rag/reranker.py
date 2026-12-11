"""Reranker —— 在「初步召回」与「最终构建 Context」之间重排候选文档。

在数据流中的位置：
    Question → Retriever → Candidate Documents → ★ Reranker ★ → Top-N → Context → Prompt → LLM

职责边界：
    只做「重新排序」。
    不做向量化（embeddings）、不做召回（vectorstore）、不生成回答（LLM）、
    不写向量库、不建 Milvus 集合。

🔴 Reranker 只能重排**已经召回**的候选，
   不能弥补 Retriever 完全没有召回正确文档的问题。
   所以初步召回数量必须显著大于最终保留数量。
"""

from langchain_core.documents import Document
from app.core.rerank import rerank as call_rerank


# 重排序文档
def rerank_documents(
        query: str,
        documents: list[Document],
        top_n: int,
) -> list[Document]:
    """
    按 query 与候选文档的相关性重排，返回前 top_n 个 Document。
    元数据必须原样保留：source / filename / file_type / page /
    start_index / chunk_index 一个都不能改、不能丢 ——
    它们是「来源可溯源」的全部依据。
    这里**只**额外写入 `rerank_score`，绝不覆盖原有字段。
    rerank_score` 是**重排序模型给出的相关性分数**（0~1，越大越相关），
    **不是回答正确率**，也**不能**与向量相似度 `score` 混为一谈 ——
    两者来自不同模型，量纲不同、不可直接比较。
    """
    # 先判断文档是否为空，为空则直接返回空列表
    if not documents:
        return []

    # 调用重排序模型，获取文档的相关性分数
    pairs = call_rerank(query, [doc.page_content for doc in documents], top_n=top_n)

    # 根据分数排序,返回前 top_n 个文档的列表
    out: list[Document] = []
    for index, rerank_score in pairs[:top_n]:
        if not 0 <= index < len(documents):
            raise ValueError(
                f"重排序服务返回了越界下标 {index}（候选数 {len(documents)}）"
            )
        # 从原始文档列表中获取对应文档
        src = documents[index]
        # 复制原始文档，避免修改原列表
        out.append(
            Document(
                page_content=src.page_content,
                metadata={
                    **src.metadata,
                    "rerank_score": rerank_score,
                }
            )
        )
    return out
