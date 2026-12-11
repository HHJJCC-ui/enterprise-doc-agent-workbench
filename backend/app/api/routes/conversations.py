import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, get_db, get_conversation_repository
from app.models.conversation import Conversation
from app.repositories.conversation_repository import ConversationRepository
from app.schemas.conversation import (
    ConversationCreate,
    ConversationRead,
    ConversationUpdate,
)
from langchain_core.messages import AIMessage, HumanMessage
from app.agent.graph import _checkpointer_ctx, build_react_graph
from app.schemas.conversation import MessageRead
from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError

# 创建模块路由模块
router = APIRouter(prefix="/conversations", tags=["conversations"])


# 分页查询会话路由
@router.get("", response_model=list[ConversationRead], summary="分页查询会话")
async def list_conversations(
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
        skip: int = Query(0, description="偏移量"),
        limit: int = Query(10, description="每页数量"),
) -> list[ConversationRead]:
    """分页查询会话"""
    return await repo.list_by_user(current_user.id, skip, limit)


# 创建会话并生成 thread_id 路由
@router.post("", response_model=ConversationRead, status_code=status.HTTP_201_CREATED,
             summary="创建会话并生成 thread_id")
async def create_conversation(
        payload: ConversationCreate,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
) -> ConversationRead:
    """创建会话并生成 thread_id

    🔴 HIGH-3 删除隔离：create 是唯一会产生**新** thread_id 的业务入口，
    必须拦截“删除开始前已通过认证”的在途请求，防止快照外新会话产生。

    第四阶段缺口四：fence 检查与 add/commit 必须同处一个写入许可内，
    否则检查通过后仍可能写入快照外的新会话。
    """
    try:
        # 生成 thread_id
        thread_id = f"u{current_user.id}:{uuid.uuid4().hex[:16]}"

        async with write_gate.acquire_async(current_user.id):
            deletion_fence.ensure_writable(current_user.id)
            # 创建会话
            conv = Conversation(
                user_id=current_user.id,
                thread_id=thread_id,
                title=(payload.title or "新对话").strip() or "新对话",
            )
            # 添加到数据库
            await repo.add(conv)
            # 提交事务
            await repo.commit()
            # 返回会话
            return conv
    except DeletionFencedError:
        raise HTTPException(
            status_code=409,
            detail="该账号正在被删除，无法创建会话",
        )


# 修改会话标题路由
@router.patch("/{conversation_id}", response_model=ConversationRead, summary="修改会话标题")
async def rename_conversation(
        conversation_id: int,
        payload: ConversationUpdate,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
):
    """修改会话标题"""
    # 查询会话
    conv = await repo.get_owned(current_user.id, conversation_id)
    # 如果会话不存在
    if not conv:
        raise HTTPException(
            status_code=404,
            detail="会话不存在",
        )

    # 🔴 MEDIUM-4：修改标题是既有数据变更，删除期间必须拒绝。
    try:
        async with write_gate.acquire_async(current_user.id):
            deletion_fence.ensure_writable(current_user.id)
            # 更新标题
            await repo.update(conv, title=payload.title.strip())
            # 提交事务
            await repo.commit()
            await repo.db.refresh(conv)
    except DeletionFencedError:
        raise HTTPException(
            status_code=409,
            detail="该账号正在被删除，无法修改会话",
        )
    # 返回会话
    return conv


# 删除会话路由
@router.delete(
    "/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除会话（只删元数据）",
)
async def delete_conversation(
        conversation_id: int,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
):
    """删除会话（只删元数据）"""
    # 查询会话
    conv = await repo.get_owned(current_user.id, conversation_id)
    # 如果会话不存在
    if not conv:
        raise HTTPException(
            status_code=404,
            detail="会话不存在",
        )
    # 🔴 MEDIUM-4：删除会话是既有数据变更，删除期间必须拒绝。
    try:
        async with write_gate.acquire_async(current_user.id):
            deletion_fence.ensure_writable(current_user.id)
            # 删除会话
            await repo.delete(conv)
            # 提交事务
            await repo.commit()
    except DeletionFencedError:
        raise HTTPException(
            status_code=409,
            detail="该账号正在被删除，无法删除会话",
        )


def _filter_messages(messages: list) -> list[MessageRead]:
    """只保留可展示的 user/assistant 正文；系统提示、工具结果、决策轮全部过滤。"""
    out: list[MessageRead] = []
    for msg in messages:
        if isinstance(msg, HumanMessage):
            role = "user"
        elif (
                isinstance(msg, AIMessage)
                and not getattr(msg, "tool_calls", None)
                and msg.content
        ):
            role = "assistant"
        else:
            continue
        out.append(MessageRead(
            id=getattr(msg, "id", "") or "",
            role=role,
            content=str(msg.content),
        ))
    return out


# 查询会话历史消息路由
@router.get("/{conversation_id}/messages", response_model=list[MessageRead], summary="查询会话历史消息")
async def list_conversation_messages(
        conversation_id: int,
        current_user: CurrentUser,
        repo: ConversationRepository = Depends(get_conversation_repository),
        limit: int = Query(50, ge=1, le=100, description="返回最近 N 条"),
):
    # 根据会话id和用户id来查询会话
    conv = await repo.get_owned(current_user.id, conversation_id)
    # 如果会话不存在
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")
    # 重新连接 LangGraph Checkpointer，构建当前用户的 Agent 图，然后读取指定会话之前保存的状态。
    async with _checkpointer_ctx() as saver:
        # 构建当前用户的 Agent 图
        graph = build_react_graph(current_user.id, checkpointer=saver)
        # 读取指定会话之前保存的状态
        state = await graph.aget_state(
            {"configurable": {"thread_id": conv.thread_id}}
        )
    # 从状态中提取消息（新会话无 checkpoint 时返回空列表，不伪造欢迎语）
    messages = (state.values.get("messages", []) if state else [])
    return _filter_messages(messages)[-limit:]
