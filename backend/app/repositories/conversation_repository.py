from datetime import datetime

from sqlalchemy import select

from app.models.conversation import Conversation
from app.repositories.base import BaseRepository


# 会话仓库
class ConversationRepository(BaseRepository[Conversation]):
    """会话仓库"""
    model = Conversation

    # 分页查询当前用户的会话
    async def list_by_user(self, user_id: int, skip: int, limit: int) -> list[Conversation]:
        # 创建查询
        stmt = (
            select(Conversation).
            where(Conversation.user_id == user_id).
            order_by(Conversation.updated_at.desc(), Conversation.id.desc()).
            offset(skip).
            limit(limit)
        )
        # 执行查询
        result = await self.db.execute(stmt)
        # 返回查询结果
        return list(result.scalars().all())

    # 根据会话ID和用户ID查询会话
    async def get_owned(self, user_id: int, conversation_id: int) -> Conversation | None:
        # 创建查询
        stmt = (
            select(Conversation).
            where(Conversation.user_id == user_id, Conversation.id == conversation_id)
        )
        # 执行查询
        result = await self.db.execute(stmt)
        # 返回查询结果
        return result.scalar_one_or_none()

    # 根据线程ID和用户ID查询会话
    async def get_by_thread(self, user_id: int, thread_id: int) -> Conversation | None:
        # 创建查询
        stmt = (
            select(Conversation).
            where(Conversation.user_id == user_id, Conversation.thread_id == thread_id)
        )
        # 执行查询
        result = await self.db.execute(stmt)
        # 返回查询结果
        return result.scalar_one_or_none()

    # 更新会话活动时间，必要时更新标题
    async def touch(self, conv: Conversation, title: str | None = None) -> Conversation:
        # 更新会话活动时间
        conv.updated_at = datetime.now()
        # 更新标题
        if title and conv.title == "新对话":
            conv.title = title[:100]
        # 提交进数据库，不提交事务
        await self.db.flush()
        # 刷新会话
        await self.db.refresh(conv)
        # 返回会话
        return conv
