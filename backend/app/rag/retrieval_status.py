"""检索状态与异常分类（P0-03）。

目的：把「检索成功 / 正常空结果 / 低相关 / 系统异常」变成显式状态，
避免系统异常被压成一句字符串、再被 UI 归一化成 count=0。

状态口径：
    success       检索正常完成，且有结果
    no_docs       检索正常完成，但结果为空（不是异常）
    low_relevance 检索正常完成，有结果但相关性不足
                  —— 本阶段只定义、不赋值；赋值/拦截属于 P0-01，避免顺手实现门控
    error         检索过程中发生异常（Milvus / Embedding / Reranker / 未知）

约束：
    - 正常空结果不抛异常；
    - 系统异常不伪装成 no_docs；
    - error_code / error_type 保留内部诊断信息；
    - public_message 是对用户安全的文案，不含连接串、密钥、堆栈、异常原文。
"""
from dataclasses import dataclass
from enum import Enum

from langchain_core.documents import Document

# 项目统一的固定拒答文本。
# 🔴 所有入口必须用这一句，不允许各接口自造不同文案。
#    `app/agent/nodes.py` 从这里 re-export（保持 `N.REFUSE_TEXT` 可用）。
REFUSE_TEXT = "根据现有资料无法回答"


class RetrievalStatus(str, Enum):
    SUCCESS = "success"
    NO_DOCS = "no_docs"
    LOW_RELEVANCE = "low_relevance"  # 预留：P0-01 证据门控使用
    ERROR = "error"


@dataclass(frozen=True)
class RetrievalOutcome:
    """一次检索的完整结果：数据 + 状态 + 内部诊断。"""

    docs: list[Document]
    extras: list[str]
    status: RetrievalStatus
    error_code: str | None = None
    error_type: str | None = None
    public_message: str | None = None
    http_status: int = 200
    internal_detail: str | None = None


def has_usable_evidence(docs) -> bool:
    """是否存在**真正可用**的证据。

    🔴 RAG-02：`docs` 非空**不等于**有证据。必须逐条检查正文：

      * `page_content` 为 None / 空串 / 纯空白 -> 不算证据；
      * 全部结果都被安全过滤排除 -> 不算证据。

    复用项目现有的 `Document` 结构，**不改变检索排序与召回逻辑**：
    这里只做"有没有可用正文"的判断，不重新排序、不重新召回、不改分数。

    🔴 边界：本函数只看正文是否非空，**不判断相关性**。
       相关性由 rerank 分数与 `MIN_RERANK_SCORE` 门槛负责。
    """
    if not docs:
        return False
    for doc in docs:
        content = getattr(doc, "page_content", None)
        if isinstance(content, str) and content.strip():
            return True
    return False


class RetrievalError(RuntimeError):
    """检索失败：携带对用户安全的文案与内部诊断。

    http_status 只用于 RAG 路由映射（503 可重试 / 500 内部错误），
    不进入响应体；响应体只放 public_message。
    """

    def __init__(
            self,
            *,
            code: str,
            public_message: str,
            http_status: int = 503,
            error_type: str = "",
            internal_detail: str = "",
    ) -> None:
        super().__init__(public_message)
        self.code = code
        self.public_message = public_message
        self.http_status = http_status
        self.error_type = error_type
        self.internal_detail = internal_detail


def classify_exception(exc: BaseException) -> tuple[str, str, int]:
    """异常 -> (error_code, public_message, http_status)。

    只做类型判断，不读异常原文，避免把连接串/密钥写进对用户的文案。
    """
    # 延迟导入：避免 retrieval_status <- vectorstore/rerank 的模块级循环依赖
    from app.core.rerank import RerankError
    from app.rag.vectorstore import VectorStoreNotReady

    name = type(exc).__name__
    module = type(exc).__module__ or ""

    if isinstance(exc, VectorStoreNotReady):
        return "vector_store_not_ready", "知识库暂时不可用，请稍后重试", 503

    if isinstance(exc, RerankError):
        return "rerank_unavailable", "检索重排服务暂时不可用，请稍后重试", 503

    if module.startswith("openai"):
        if "Timeout" in name:
            return "embedding_timeout", "检索服务暂时不可用，请稍后重试", 503
        if "Connection" in name:
            return "embedding_unavailable", "检索服务暂时不可用，请稍后重试", 503
        if "RateLimit" in name:
            return "embedding_rate_limited", "检索服务暂时不可用，请稍后重试", 503
        return "embedding_error", "检索服务暂时不可用，请稍后重试", 503

    if module.startswith("pymilvus") or "Milvus" in name:
        return "vector_store_unavailable", "知识库暂时不可用，请稍后重试", 503

    if module.startswith("grpc") or "Grpc" in name:
        return "vector_store_unavailable", "知识库暂时不可用，请稍后重试", 503

    if module.startswith("httpx") and "Timeout" in name:
        return "upstream_timeout", "检索服务暂时不可用，请稍后重试", 503

    # 未知异常：不告诉客户端“稍后重试”，避免把代码 bug 伪装成可恢复故障
    return "retrieval_failed", "检索服务暂时不可用，请稍后重试", 500
