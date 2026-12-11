"""Thread 级执行占用（

第三轮源码确认 AIOMySQLSaver.aput/aput_writes 没有跨请求 fencing，
因此第一版从源头保证「同一 thread 在任一时刻只有一个执行者」：
    status = idle / processing / recovery_required
    active_request_id + owner_id + version 决定「谁有权释放」。

不存答案、不存 sources、不设独立租约（租约只在 agent_requests，避免两处不一致）。
"""
from datetime import datetime

from sqlalchemy import (
    DateTime, ForeignKeyConstraint, Integer, String,
    UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# 定义线程执行占用模型
class ThreadExecution(Base):
    # 定义表名
    __tablename__ = "thread_execution"
    # 定义表级约束
    __table_args__ = (
        # 定义唯一约束，user_id, thread_id
        UniqueConstraint("user_id", "thread_id", name="uq_thread_execution_user_thread"),
        # 定义外键约束，user_id, users.id
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_thread_execution_user_id_users", ondelete="CASCADE"),
    )
    # 定义主键id
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 定义用户id字段
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # 定义线程id字段
    thread_id: Mapped[str] = mapped_column(String(150), nullable=False)
    # 定义请求占用id字段
    active_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 定义所有者id字段
    owner_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 定义版本字段
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    # 定义状态字段
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="idle")
    # 定义占用时间字段
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 定义更新时间字段
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now(),
    )
