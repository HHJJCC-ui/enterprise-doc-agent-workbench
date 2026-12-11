from datetime import datetime
from sqlalchemy import DateTime, Integer, String, Text, func, ForeignKey, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from app.db.base import Base


# 文档状态常量（RAG-01：新增 deleting）。
# 🔴 deleting 是**终态前置状态**：一旦进入，文档不可检索、不可更新、不可重新索引，
#    只能被删除流程继续推进（删向量 → 删行）或由恢复流程重试。
STATUS_PENDING = "pending"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_DELETING = "deleting"


# 文档表
class Document(Base):
    """文档表"""
    # 文档表名
    __tablename__ = "documents"
    # 文档ID
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 文档创建人ID,不能为空
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    # 文档标题,不能为空
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    # 文档正文：MySQL 下是 MEDIUMTEXT(16 MiB)。
    # 列宽只是"存得下"的保证，**不是业务上限** ——
    # 业务上限是 UPLOAD_MAX_CONTENT_BYTES（默认 1 MiB），在 UploadService 里校验。
    # with_variant：非 MySQL 方言（将来跑 SQLite 单测）仍用 Text，避免未知类型报错。
    content: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"),
        nullable=False,
    )
    # 文档创建时间,默认当前时间
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    # 文档状态,默认 active
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="pending"
    )
    # 索引失败时的诊断信息；成功时为 NULL（不写空串）
    status_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # 原文件的服务器绝对路径；NULL = JSON 接口建的文档，没有原文件。
    # 内部字段，不放进 DocumentRead —— 绝不通过 API 返回给客户端。
    storage_path: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # 🔴 RAG-01：乐观锁版本号。所有会改变文档状态 / 内容的写入都必须带
    #    「version == 期望值」的条件更新（CAS），rowcount==1 才算成功。
    #    删除流程在标记 deleting 时记下标记后的版本号，
    #    最终删行前必须复核版本未变 —— 版本不匹配一律停止破坏性操作。
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    # 🔴 RAG-01：删除执行者 fencing 令牌（uuid4 hex）。
    #    多个执行者（并发请求 / 恢复流程 / 重试）同时处理同一文档时，
    #    只有令牌匹配的执行者可以继续删向量、删行、写失败留痕。
    delete_token: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 🔴 RAG-01：删除尝试次数（每次 claim / 接管 +1），仅用于可观测与排查。
    delete_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
