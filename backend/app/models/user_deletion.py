"""永久删除任务留痕表。

为什么独立成表而不是在 users 上加字段
---------------------------------------
    永久删除会物理删除 users 行（连带级联 documents / conversations 等）。
    任何写在 users 行上的“删除状态”字段都会随行一起消失，
    无法在删除失败后留下“删到哪一步、哪一步失败”的证据，也就无法安全重试。

    user_deletions 刻意 **不设外键指向 users**：
    任务记录必须在用户行消失后继续存在。user_id 只是“当时的数字快照”，
    配合 username 快照供管理员追溯，不承担参照完整性职责。

    同一 user_id 可以有多条记录（已完成的历史任务、或用户被删后重新注册的
    新账号），因此不能对 user_id 整列建唯一约束。

未完成任务的防重（MEDIUM-5）
---------------------------------------
    “一个用户最多一个未完成任务”由**生成列 + 唯一索引**在数据库层兜底：

        active_lock BIGINT AS (
            IF(status IN ('in_progress','failed'), user_id, NULL)
        ) STORED

    并对其建唯一索引 uq_user_deletions_active_lock：
      - 未完成（in_progress / failed）时 active_lock = user_id（非 NULL），
        第二条未完成任务会在 commit 时触发 1062 Duplicate entry；
      - completed 后 active_lock 变 NULL，MySQL 唯一索引允许多个 NULL，
        不影响同一用户的历史已完成任务；
    🔴 MySQL（含 9.x）不支持 PostgreSQL 式的部分唯一索引（partial index），
       生成列 + 唯一索引是 MySQL 上等价语义的标准实现，已按 9.5.0 实测可用。

    服务层正常路径先经 users 全表行锁串行化（lock_all_users）再查重，
    唯一约束只是“绕过 Service 直写表”时的最后防线。

owner_token（执行者 fencing）
---------------------------------------
    记录当前正在执行外部清理的执行者令牌（uuid4 hex）。
    run_external / finalize 的窗口开始时用条件 UPDATE（CAS）抢占：
        ... WHERE id=? AND status IN ('in_progress','failed')
    抢占失败的执行者立即退出，防止多个执行者同时处理同一任务、
    或并发请求互相覆盖状态。
"""
from datetime import datetime

from sqlalchemy import (
    BigInteger, Computed, DateTime, Index, Integer, JSON, String, UniqueConstraint,
    func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# 阶段常量（按执行顺序）。每个阶段都必须幂等，失败后可从该阶段重试。
STAGE_COLLECT = "collect"
# 🔴 账号删除一致性：把该用户全部文档标记为 deleting 并提交。
#    只有这一步提交成功之后，才允许开始任何无法随 MySQL 回滚的外部清理。
STAGE_ISOLATE = "isolate"
# 证据快照清理放在外部清理最前：UNKNOWN 归属会阻断后续所有破坏性清理。
STAGE_EVIDENCE = "evidence"
STAGE_MILVUS = "milvus"
STAGE_FILES = "files"
STAGE_REDIS = "redis"
STAGE_CHECKPOINT = "checkpoint"
STAGE_MYSQL = "mysql"
STAGE_DONE = "done"

STAGES = (
    STAGE_COLLECT,
    STAGE_ISOLATE,
    STAGE_EVIDENCE,
    STAGE_MILVUS,
    STAGE_FILES,
    STAGE_REDIS,
    STAGE_CHECKPOINT,
    STAGE_MYSQL,
    STAGE_DONE,
)

STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

# 参与“未完成任务防重”生成列判定的状态集合（必须与迁移 DDL 保持一致）。
ACTIVE_LOCK_STATUSES = (STATUS_IN_PROGRESS, STATUS_FAILED)


class UserDeletion(Base):
    """一次永久删除任务的持久化状态。"""
    __tablename__ = "user_deletions"
    __table_args__ = (
        Index("ix_user_deletions_user_status", "user_id", "status"),
        # 与迁移 f3c8a91d6e24 完全一致：生成列上的唯一约束。
        # 必须声明，否则 alembic autogenerate 会把约束判定为"多余"并生成 drop。
        UniqueConstraint("active_lock", name="uq_user_deletions_active_lock"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 目标用户数字 ID 快照；无 FK（用户行会被物理删除）。
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # 目标用户名快照，删除后仍可追溯“删的是谁”。
    username: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False,
        default=STATUS_IN_PROGRESS, server_default=text("'in_progress'"),
    )
    # 已完成到的阶段；失败时停在失败阶段，重试从此处继续。
    stage: Mapped[str] = mapped_column(
        String(20), nullable=False,
        default=STAGE_COLLECT, server_default=text("'collect'"),
    )
    # 归属快照：{"document_ids": [...], "thread_ids": [...], "storage_paths": [...]}
    # 必须在删除 users 行之前采集，否则级联删除后无法再拿到清单。
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    # 当前执行者 fencing 令牌（uuid4 hex）；仅防并发执行者，不承担安全语义。
    owner_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 脱敏错误摘要：只写错误类型，不写 SQL / 路径 / 密钥。
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # active_lock 生成列：由数据库按 status 自动计算（STORED）。
    # 🔴 必须映射（只读）：否则 `alembic check` / autogenerate 会把
    #    “模型里没有、数据库里有”的列与唯一约束判定为多余，
    #    未来自动生成迁移时可能产出 drop_column / drop_index 破坏防重。
    #    SQLAlchemy 对 Computed 列不会写入 INSERT/UPDATE，业务层无需赋值。
    #    DDL 见 alembic/versions/f3c8a91d6e24_add_user_deletions.py。
    active_lock: Mapped[int | None] = mapped_column(
        BigInteger,
        Computed(
            "IF(`status` IN ('in_progress','failed'), `user_id`, NULL)",
            persisted=True,
        ),
        nullable=True,
    )
