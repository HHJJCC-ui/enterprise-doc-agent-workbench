"""Agent 只读工具（Task 16）。

两个工具：
    search_documents(query, k)  语义检索文档片段，返回预览
    get_document(document_id)   按 id 读整篇文档，正文截断

     权限设计（本模块最重要的一点）
    user_id 不作为工具参数暴露给模型。
    工具由 build_readonly_tools(user_id=...) 生成闭包捕获，
    模型看到的 args_schema 里没有 user_id 字段。
    → 模型无法通过填参数去读别人的文档（总提示词硬约束）。

     为什么不用 RagService.search()
    它返回 SourceItem，而 SourceItem 不含正文（只有 filename/page/分数）。
    工具要给模型看的是内容，所以直接用 _retrieve() 拿 Document。

     _retrieve 的真实返回
    注解写的是 -> list[Document]，但两个 return 都返回 2 元组：
        (list[Document], list[str])
    必须解包：docs, _extras = rs._retrieve(...)

     输出边界
    k ≤ 10、query ≤ 500 字、每条预览 300 字、正文 2000 字。
    这些边界由工具自己守，不能指望模型守规矩。
"""

import json
import logging
from typing import Any

from fastapi.concurrency import run_in_threadpool
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolNode
from pydantic import BaseModel, Field

from app.db.session import AsyncSessionLocal
from app.models.document import STATUS_DELETING
from app.models.document import Document as DocumentORM
from app.rag.retrieval_status import RetrievalStatus, has_usable_evidence
from app.repositories.document_repository import DocumentRepository
from app.services import rag_service as rs
from app.services.document_service import DocumentService
from app.services.user_activity import UserInactiveError, ensure_user_active

# 保存日志
logger = logging.getLogger(__name__)

# 最大检索数量
MAX_K = 10
# 默认检索数量
DEFAULT_K = 5
# 最大查询长度
MAX_QUERY_CHARS = 500
# 最大每条预览长度
PREVIEW_CHARS = 300
# 限制单篇文档正文长度
MAX_CONTENT_CHARS = 2000

# 异常兜底提示。
# ToolNode 在工具自身抛出未捕获异常时把它作为 ToolMessage 内容。
# 必须是 JSON：output.parse_tool_status 据此判定 system_error，
# 不能让模型看到一句自然语言后自行猜测「是不是没资料」。
TOOL_ERROR_MESSAGE = json.dumps({
    "ok": False,
    "status": "error",
    "error_kind": "system_error",
    "error_code": "tool_execution_failed",
    "error": "工具执行失败，请稍后重试",
}, ensure_ascii=False)


# 统一处理工具执行成功时的返回结果。避免多个业务函数重复编写 JSON 序列化代码，保证成功结果具有统一的数据结构。
def _ok(payload: dict[str, Any]) -> str:
    """成功返回：JSON 字符串（工具返回值必须是 str）。"""
    return json.dumps({"ok": True, "status": "success", **payload}, ensure_ascii=False)


def _no_docs(note: str) -> str:
    """正常空结果：ok=True + status=no_docs，不是异常。"""
    return json.dumps({
        "ok": True,
        "status": "no_docs",
        "count": 0,
        "results": [],
        "note": note,
    }, ensure_ascii=False)


def _err(
        message: str,
        *,
        error_kind: str = "tool_error",
        error_code: str | None = None,
) -> str:
    """错误返回：区分 system_error / invalid_request / not_found。

    error_kind 只描述「错误性质」，不携带异常原文；
    error_code 是稳定枚举，供图和日志使用，不含连接串/密钥。
    """
    body: dict[str, Any] = {
        "ok": False,
        "status": "error",
        "error_kind": error_kind,
        "error": message,
    }
    if error_code:
        body["error_code"] = error_code
    return json.dumps(body, ensure_ascii=False)


def _system_err(message: str, *, error_code: str) -> str:
    """系统异常：Agent 图据此直接终止，不再让模型解释。"""
    return _err(message, error_kind="system_error", error_code=error_code)


# 规范化 Document metadata 中的检索分数。避免因为分数缺失、类型异常或布尔值导致返回数据不规范。
def _num(value: Any) -> float | None:
    """规范化分数：确保是 float，范围 [0, 1]。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


# 规范化文档页码。项目中非 PDF 文档的 page 可能是 -1，需要将无效页码转换为 None，避免向模型返回错误页码信息。
def _page(meta: dict[str, Any]) -> int | None:
    """page 在非 PDF 文档里是 -1（METADATA_DEFAULTS），归一成 None。"""
    page = meta.get("page")
    return page if isinstance(page, int) and page >= 0 else None


# 把文档的一级、二级、三级标题组合成一条章节路径。方便 Agent 理解检索结果来自文档的哪个位置。
def _section(meta: dict[str, Any]) -> str | None:
    """把文档的一级、二级、三级标题组合成一条章节路径。"""
    pars = [meta.get(key) for key in ("h1", "h2", "h3")]
    text = "/".join(part for part in pars if part)
    return text or None


# 定义一个允许检索文档工具允许模型传入的参数
class SearchDocumentsArgs(BaseModel):
    """检索文档工具参数"""
    query: str = Field(..., description="检索问题，用自然语言描述，1~500 字")
    k: int = Field(DEFAULT_K, ge=1, le=MAX_K, description=f"返回条数，1~{MAX_K}")


# 定义一个允许获取文档工具允许模型传入的参数
class GetDocumentArgs(BaseModel):
    """获取文档工具参数"""
    document_id: int = Field(..., ge=1, description="文档 id，来自 search_documents 或用户提供")


# 真正执行知识库语义检索。它是 search_documents 工具的底层业务实现，负责调用项目现有 RAG 检索服务，获取 Document，并将结果整理成适合 Agent 阅读的 JSON 字符串。
async def _search_documents_impl(user_id: int, query: str, k: int = DEFAULT_K) -> str:
    """执行知识库语义检索"""
    # 🔴 AGT-04：执行边界必须重新确认用户仍然有效。
    #    工具对象是闭包捕获 user_id 创建的，创建时有效不代表现在有效；
    #    用户被停用后，旧工具对象 / 在途图节点 / 挂起恢复都不能继续执行。
    #    校验在**任何检索 / 外部调用之前**完成。
    try:
        await ensure_user_active(user_id)
    except UserInactiveError as exc:
        return _err("账号当前不可执行该操作", error_kind="forbidden",
                    error_code="user_inactive")

    # 清理问题的首尾空格，避免检索结果中包含空格
    text = (query or "").strip()
    # 判断问题是否为空
    if not text:
        return _err("检索问题不能为空", error_kind="invalid_request",
                    error_code="invalid_query")
    # 判断问题长度是否超过最大查询长度
    if len(text) > MAX_QUERY_CHARS:
        return _err(f"检索问题长度不能超过 {MAX_QUERY_CHARS} 字",
                    error_kind="invalid_request", error_code="query_too_long")
    # args_schema 已限制 1~10；这里再夹一次，兜住「绕过 tool 直接调 impl」的情况
    k = max(1, min(int(k), MAX_K))

    # 调用 RAG 检索服务
    try:
        # _retrieve 是同步的（内部有 embedding / Milvus / rerank 的阻塞调用），
        # 必须丢线程池，否则会卡住事件循环。
        outcome = await run_in_threadpool(
            rs.retrieve_with_status, text, k, user_id=user_id, use_rewrite=False
        )
    except Exception as exc:
        # 兜底：retrieve_with_status 本身已捕获检索异常；这里防线程池/编程错误
        logger.warning("工具 search_documents 失败 | type=%s", type(exc).__name__)
        return _system_err("检索服务暂时不可用，请稍后再试",
                           error_code="retrieval_failed")

    # 系统异常：显式 error，不伪装成 no_docs
    if outcome.status is RetrievalStatus.ERROR:
        logger.warning(
            "工具 search_documents 系统异常 | code=%s type=%s",
            outcome.error_code, outcome.error_type,
        )
        return _system_err(
            outcome.public_message or "检索服务暂时不可用，请稍后再试",
            error_code=outcome.error_code or "retrieval_failed",
        )

    # 正常空结果：ok=True + no_docs
    # 🔴 RAG-02：`docs` 非空不等于有证据。空正文 / 纯空白正文的 Chunk
    #    必须按"没有可用证据"处理，否则模型会拿一个空资料块当依据。
    if not has_usable_evidence(outcome.docs):
        return _no_docs("知识库中没有检索到相关内容")

    # 整理检索结果
    results = []
    # 遍历每个文档，提取必要的信息
    for doc in outcome.docs:
        meta = doc.metadata or {}
        results.append({
            "filename": meta.get("filename"),
            "page": _page(meta),
            "section": _section(meta),
            "vector_score": _num(meta.get("vector_score")),
            "rerank_score": _num(meta.get("rerank_score")),
            "preview": (doc.page_content or "")[:PREVIEW_CHARS],
        })

    # 返回整理结果
    return _ok({"count": len(results), "results": results})


# 负责从数据库中获取指定文档。
# 它是数据库读取的独立封装层，负责创建短期数据库会话、构造 Repository 和 Service，并调用文档查询方法。
# 将它独立出来，也方便单元测试时 Mock 替换，不需要连接真实数据库。
async def _fetch_document(user_id: int, document_id: int) -> DocumentORM | None:
    """
    按 (document_id, user_id) 取文档；不属于该用户时返回 None。
    单独抽出来是为了测试能替换它（不必造真实数据库会话）。
    工具自己开短会话：不跨轮持有，避免长 Agent 循环耗尽连接池。
    """
    # 创建数据库会话
    async with AsyncSessionLocal() as session:
        # 构造 Repository 和 Service
        repo = DocumentRepository(session)
        service = DocumentService(repo)
        # 调用查询方法
        return await service.get(document_id, user_id=user_id)


# 真正执行单篇文档读取。
# 它是 get_document 工具的底层业务实现，负责调用 _fetch_document() 获取当前用户有权访问的文档，处理不存在或无权访问的情况，并限制正文长度，最后将文档信息转换为 JSON 字符串。
# 它负责调用 _fetch_document() 获取当前用户有权访问的文档，处理不存在或无权访问的情况，并限制正文长度，最后将文档信息转换为 JSON 字符串。
async def _get_document_impl(user_id: int, document_id: int) -> str:
    """获取文档"""
    # 🔴 AGT-04：执行边界重新确认用户仍然有效（见 _search_documents_impl 说明）。
    try:
        await ensure_user_active(user_id)
    except UserInactiveError:
        return _err("账号当前不可执行该操作", error_kind="forbidden",
                    error_code="user_inactive")

    # 检查文档id是否小于1
    if document_id < 1:
        return _err("文档id不能小于1", error_kind="invalid_request",
                    error_code="invalid_document_id")

    try:
        # 调用数据库查询方法
        doc = await _fetch_document(user_id, document_id)
    except Exception as exc:
        logger.warning("工具 get_document 失败 | type=%s", type(exc).__name__)
        # 数据库异常是系统异常，不是「文档不存在」
        return _system_err("获取文档失败，请稍后再试",
                           error_code="document_store_unavailable")

    # 如果文档不存在
    if doc is None:
        # 不存在/越权是正常业务结果，让模型知道即可，不触发系统错误分支
        return _err(f"文档 {document_id} 不存在", error_kind="not_found",
                    error_code="document_not_found")

    # 🔴 RAG-01：删除中的文档不能作为知识库依据返回给模型。
    #    与「不存在」走同一条 not_found 分支，不泄露删除进度。
    if getattr(doc, "status", None) == STATUS_DELETING:
        return _err(f"文档 {document_id} 不存在", error_kind="not_found",
                    error_code="document_not_found")

    # 正文
    content = doc.content or ""
    # 返回文档内容
    return _ok({
        "document": {
            "id": doc.id,
            "title": doc.title,
            "status": doc.status,
            "status_detail": doc.status_detail,
            "created_at": doc.created_at.isoformat() if doc.created_at else None,
            "content": content[:MAX_CONTENT_CHARS],
            "content_length": len(content),
            "truncated": len(content) > MAX_CONTENT_CHARS,
        }
    })


# 负责创建两个 LangChain 工具，并将当前已认证用户的 user_id 通过闭包绑定到工具内部。
# 它是连接底层业务函数与 Agent 工具调用的桥梁。
def build_readonly_tools(user_id: int) -> list[BaseTool]:
    """构造绑定到某个已认证用户的只读工具。
    user_id 必须来自认证层，不能来自模型输出。
    非法值直接抛 ValueError —— 这是编码错误，不该被静默吞掉。
    """
    # 检查 user_id 是否为整数
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("user_id 必须是正整数，且只能来自认证上下文")

    # 函数签名必须与 args_schema 严格一致：
    # 实测签名与 schema 不符时，装饰期不报错，调用期 TypeError。
    @tool(args_schema=SearchDocumentsArgs)
    async def search_documents(query: str, k: int = DEFAULT_K) -> str:
        """
        在企业知识库中按语义检索相关文档片段。
        需要查某个事实、参数、配置或章节内容时使用。
        返回若干条结果，每条含文件名、页码、章节、分数和正文预览。
        如果 count 为 0，说明知识库里确实没有相关内容，不要编造答案。
        """
        return await _search_documents_impl(user_id, query, k)

    # 将 _get_document_impl() 包装成 LangChain 可以识别和调用的工具。模型通过这个工具读取指定文档的正文。
    @tool(args_schema=GetDocumentArgs)
    async def get_document(document_id: int) -> str:
        """
        按文档 id 读取一篇文档的正文。
        超过 2000 字会被截断：truncated 为 true 时，content_length 是原始长度。
        document_id 必须来自 search_documents 的结果或用户明确提供。
        """
        return await _get_document_impl(user_id, document_id)

    return [search_documents, get_document]


def build_tool_node(user_id: int) -> ToolNode:
    """给 Task 17 的 Agent Loop 预留：一个已绑定权限的 ToolNode。

    handle_tool_errors 用固定话术而不是 True：
        实测 True 会把完整异常（含数据库地址、密钥）原样回给模型。
    它只是「别让整图崩」的兜底，真正的防泄露靠工具内部的 try/except。
    """
    return ToolNode(build_readonly_tools(user_id), handle_tool_errors=TOOL_ERROR_MESSAGE)
