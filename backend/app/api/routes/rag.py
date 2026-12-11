"""RAG 路由：纯检索与带引用的回答。
本层只做「调用 Service → 返回响应」，不含业务判断。
 user_id 只能来自 current_user（JWT 验签 + 重新查库），
绝不能来自请求体 —— 请求体是客户端完全可控的。
"""
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import HTTPException

from app.api.dependencies import CurrentUser, get_rag_service
from app.api.request_id import STATE_KEY
from app.schemas.rag import RagAnswer, SearchRequest, SearchResponse
from app.services import deletion_fence
from app.services.deletion_fence import DeletionFencedError
from app.services.rag_service import RagService
from app.rag.retrieval_status import RetrievalError
#    刻意不设 prefix：
#    本路由要同时产出 /api/v1/search 与 /api/v1/chat/rag 两个「不同父路径」的端点，
#    所以 prefix 统一交给 main.py 的 include_router(prefix="/api/v1") 加。
#    若写成 prefix="/rag"，实际路径会变成 /api/v1/rag/search 与 /api/v1/rag/chat/rag。
router = APIRouter(tags=["RAG"])

logger = logging.getLogger(__name__)


def _retrieval_error(exc: RetrievalError, request_id: str | None = None) -> HTTPException:
    """把 RetrievalError 映射成 5xx。

    为什么不返回 200 + 空 sources：
    那会把「Milvus / Embedding / Reranker 故障」伪装成「没有相关内容」。
    响应体只放安全文案；error_code 走 Header，供前端/排障使用，不含敏感信息。
    request_id 同样走 Header，保证异常响应也可追踪（与中间件写入的值一致）。
    """
    logger.warning("检索失败 | code=%s http=%s request_id=%s", exc.code, exc.http_status, request_id)
    headers = {
        "X-Retrieval-Status": "error",
        "X-Error-Code": exc.code,
    }
    if request_id:
        headers["X-Request-ID"] = request_id
    return HTTPException(
        status_code=exc.http_status,
        detail=exc.public_message,
        headers=headers,
    )


def _request_id_of(request: Request) -> str | None:
    """读取中间件写入的请求追踪 ID（不自行生成）。"""
    return getattr(request.state, STATE_KEY, None)


# 纯检索接口
@router.post("/search", response_model=SearchResponse, summary="语义检索（不调用模型）")
async def search_documents(
        payload: SearchRequest,
        request: Request,
        current_user: CurrentUser,
        rag_service: RagService = Depends(get_rag_service),
) -> SearchResponse:
    # 所以任何登录用户都能检索到全部文档。这是已知缺口，待后续补充。
    # 为什么要 run_in_threadpool：
    # RagService 是同步的（vectorstore 也是同步的），直接在 async 路由里调用
    # 会阻塞事件循环 —— 一次 embedding HTTP + Milvus 查询期间，
    # 所有其他请求（包括 /health）都会卡住。
    # run_in_threadpool 把它丢进线程池，事件循环立刻释放。
    request_id = _request_id_of(request)
    try:
        return await run_in_threadpool(
            rag_service.search, payload, user_id=current_user.id, request_id=request_id
        )
    except RetrievalError as exc:
        raise _retrieval_error(exc, request_id) from exc


# RAG 回答接口
@router.post("/chat/rag", response_model=RagAnswer, summary="RAG 问答（检索 + 生成）")
async def rag_chat(
        payload: SearchRequest,
        request: Request,
        current_user: CurrentUser,
        rag_service: RagService = Depends(get_rag_service),
) -> RagAnswer:
    # 必须认证：每次请求都真实调用 LLM，是真金白银。
    # deepseek-flash 是推理模型，一次 invoke 可能十几秒 —— 更必须离开事件循环。
    # 🔴 删除隔离：RAG 会写用户证据快照（用户数据），删除开始后立即 409；
    #    快照 append 本身还会在写入许可内二次检查（覆盖在途请求）。
    try:
        deletion_fence.ensure_writable(current_user.id)
    except DeletionFencedError:
        raise HTTPException(
            status_code=409,
            detail="该账号正在被删除，本次请求已终止",
        )
    request_id = _request_id_of(request)
    try:
        return await run_in_threadpool(
            rag_service.answer, payload, user_id=current_user.id, request_id=request_id
        )
    except RetrievalError as exc:
        raise _retrieval_error(exc, request_id) from exc
