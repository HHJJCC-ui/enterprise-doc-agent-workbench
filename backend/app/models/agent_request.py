"""Request 级幂等记录（

只存「这一轮请求的身份、状态、结果与租约」。
不存 question 原文（只有 sha256 指纹）、不存中间步骤（属于 checkpoint）、
不存 Redis 状态镜像（Redis 是缓存，丢了回查本表）。

状态：processing / completed / failed / recovery_required。
唯一完成证据 = status='completed' AND answer IS NOT NULL（第三轮裁决）。
"""
from datetime import datetime
from sqlalchemy import (
    JSON, DateTime, ForeignKeyConstraint, Index, Integer, String, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# 定义Request模型类、继承自Base
class AgentRequest(Base):
    # 表名
    __tablename__ = "agent_requests"
    # 设计表级约束和索引
    __table_args__ = (
        # 唯一约束：user_id + request_id
        UniqueConstraint("user_id", "request_id",
                         name="uq_agent_requests_user_request"),
        # 添加外键约束：user_id -> users.id和级联删除
        ForeignKeyConstraint(["user_id"], ["users.id"],
                             name="fk_agent_requests_user_id_users",
                             ondelete="CASCADE"),
        # 添加过期时间索引
        Index("ix_agent_requests_expires", "expires_at"),
        # 添加会话复合索引
        Index("ix_agent_requests_thread", "thread_id", "created_at"),
    )
    # 定义主键自增字段
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 定义用户ID字段
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # 定义请求ID字段
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 定义会话线程ID字段
    thread_id: Mapped[str] = mapped_column(String(150), nullable=False)
    # 定义问题指纹字段
    question_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 定义状态字段
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="processing")
    # 定义所有者字段
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 定义版本字段
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    # 定义租期时间字段
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # 定义过期时间字段
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # 定义回答字段,可为空,mysql类型EDIUMTEXT,其他数据库类型TEXT
    answer: Mapped[str | None] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    # 定义来源字段
    sources: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 定义模型字段
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 定义异常字段,可为空
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 定义创建时间字段
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    # 定义更新时间字段
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    # 定义完成时间字段,可为空
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
