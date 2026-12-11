"""对话路由：单轮问答。

本层只做「调用 Service → 返回响应」，不含业务判断。
"""
from fastapi import APIRouter, Depends

from app.api.dependencies import CurrentUser, get_chat_service
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.chat_service import ChatService

router = APIRouter(prefix="/chat", tags=["Chat"])


@router.post("/simple", response_model=ChatResponse, summary="单轮对话（无 RAG）")
async def chat_simple(
        payload: ChatRequest,
        current_user: CurrentUser,
        chat_service: ChatService = Depends(get_chat_service),
) -> ChatResponse:
    # 本端点暂时用不到 current_user，但**必须要求认证**：
    #   ① 防止匿名调用白嫖 LLM 额度（每次请求都是真金白银）；
    #   ② Task 18 的按用户 Memory 会需要它。
    # 认证失败时依赖层已经抛 401，本函数根本不会执行。
    return await chat_service.simple(payload)
