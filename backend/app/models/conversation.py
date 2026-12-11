"""
对话模型,用于记录用户的对话信息，
本模型只负责保存会话归属、会话标识、标题和时间信息，不存储聊天消息内容。
聊天消息及状态由 langgraph-checkpoint-mysql 管理。
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# 创建对话表
class Conversation(Base):
    # 表名
    __tablename__ = "conversations"
    # 唯一约束必须显式命名（Column 的 unique 只接受 bool）：
    # 命名后与迁移里的 uq_conversations_thread_id 对齐，autogenerate 不再误报
    # 「removed uq_conversations_thread_id / added ix_conversations_thread_id」。
    __table_args__ = (
        UniqueConstraint("thread_id", name="uq_conversations_thread_id"),
    )
    # 主键
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, )
    # 会话归属用户
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    # 会话标识（唯一性由上面的 __table_args__ 提供，不叠 index=True）
    thread_id: Mapped[str] = mapped_column(String(150), nullable=False)
    # 会话标题
    title: Mapped[str] = mapped_column(String(100), nullable=False, server_default="新对话")
    # 创建时间
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    # 更新时间
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                 onupdate=func.now())
