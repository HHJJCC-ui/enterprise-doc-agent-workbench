"""RAG 问答与检索的请求 / 响应 Schema。

与 schemas/chat.py 的区别：
    本文件每个响应都带 sources（来源列表），因为 RAG 必须可溯源。
"""
from typing import Literal

from pydantic import BaseModel, Field, field_validator


# 单条检索来源
class SourceItem(BaseModel):
    """一条被检索到的文档块。"""

    filename: str = Field(description="来源文件名")
    source: str = Field(description="来源绝对路径")
    file_type: str = Field(description="规范化类型：text / markdown / pdf / docx / html")

    # 相似度分数。COSINE 度量下越大越相似，范围 0~1。
    # 前端可直接展示为「相关度」。
    score: float | None = Field(
        default=None,
        description="向量召回相似度（COSINE，越大越相似）；"
                    "仅被 BM25 召回、没有向量分的块为 null",
    )

    # BM25 关键词召回分。量纲与 COSINE 完全不同（实测为负数），
    # 只能用于比较"同一路内部谁更相关"，**不能**当相似度阈值。
    bm25_score: float | None = Field(
        default=None,
        description="BM25 关键词召回分（仅 Hybrid 启用时非 null；"
                    "量纲与 score 不同，不可直接比较）",
    )

    rerank_score: float | None = Field(
        default=None,
        description="重排序相关性分数（0~1，仅启用 rerank 时非 null）",
    )

    # 仅 PDF 有页码，且是 0-based。
    page: int | None = Field(default=None, description="PDF 页码（0-based，仅 PDF）")

    # Markdown 标题层级。可能是空串（Task 11 补齐时用的空串），
    # 也可能是 None（某些 Loader 不提供），所以用 str | None。
    h1: str | None = Field(default=None, description="一级标题")
    h2: str | None = Field(default=None, description="二级标题")
    h3: str | None = Field(default=None, description="三级标题")


# 检索请求
class SearchRequest(BaseModel):
    """纯检索请求体。"""

    question: str = Field(
        ..., min_length=1, max_length=500, description="检索问题"
    )
    k: int = Field(default=5, ge=1, le=10, description="返回的条数上限")

    @field_validator("question", mode="before")
    @classmethod
    def validate_question(cls, value: str) -> str:
        """校验检索问题"""
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("检索问题不能为空")
        return value


# 检索响应
class SearchResponse(BaseModel):
    """纯检索响应体（不调用模型）。"""

    question: str = Field(description="原始问题")
    sources: list[SourceItem] = Field(
        description="来源列表，按**最终排序**（启用 rerank 时按 rerank_score 降序，否则按 score 降序）"
    )
    status: Literal["success", "no_docs", "low_relevance"] = Field(
        default="success",
        description="检索状态：success 有结果 / no_docs 正常空结果 / low_relevance 低相关（预留给 P0-01）",
    )

    elapsed_ms: int = Field(description="检索耗时（毫秒）")
    # 仅 /chat/rag 且改写启用时非空；/search 恒为 None。
    rewritten_queries: list[str] | None = Field(
        default=None,
        description="LLM 改写出的额外检索查询（**不含**原问题）；仅 /chat/rag 且改写启用时非 null",
    )


# RAG 回答
class RagAnswer(BaseModel):
    """RAG 回答响应体。"""

    question: str = Field(description="原始问题")
    answer: str = Field(description="模型生成的回答")
    sources: list[SourceItem] = Field(description="回答所依据的来源列表")
    status: Literal["success", "no_docs", "low_relevance"] = Field(
        default="success",
        description="检索状态：success 有结果 / no_docs 正常空结果 / low_relevance 低相关（预留给 P0-01）",
    )
    model: str = Field(description="实际使用的模型名")
    elapsed_ms: int = Field(description="检索 + 生成总耗时（毫秒）")
    # 仅 /chat/rag 且改写启用时非空；/search 恒为 None。
    rewritten_queries: list[str] | None = Field(
        default=None,
        description="LLM 改写出的额外检索查询（**不含**原问题）；仅 /chat/rag 且改写启用时非 null",
    )
