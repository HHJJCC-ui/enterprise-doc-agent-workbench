"""用户表"""

from datetime import datetime
from sqlalchemy import Boolean, DateTime, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class User(Base):
    """用户表"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 用户名唯一。登录用它，不用邮箱（避免引入邮箱验证复杂度）。
    username: Mapped[str] = mapped_column(
        String(50), nullable=False, unique=True, index=True
    )

    # bcrypt 哈希固定 60 字节。留 255 是为了以后换算法不砍列。
    # ⚠️ 这个字段只在服务端内部使用，任何对外 Schema 都不 expose 它。
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)

    # 创建时间
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    # 管理员标记：只由管理员管理中心 / 本地初始化脚本修改。
    # 🔴 Python 默认值与数据库默认值保持一致，历史行由迁移回填为 0。
    is_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    # 逻辑删除标记：False = 已停用/已删除，不能登录，旧 JWT 也会被拒绝。
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )


