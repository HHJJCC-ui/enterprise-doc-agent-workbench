"""API 依赖注入。

负责将数据库会话、Repository 和 Service 连接起来，
并提供认证依赖（从请求头解析当前用户）。
"""

import logging
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.user import User
from app.repositories.document_repository import DocumentRepository
from app.repositories.user_repository import UserRepository
from app.repositories.conversation_repository import ConversationRepository
from app.services.auth_service import AuthService
from app.services.document_service import DocumentService
from app.services.chat_service import ChatService
from app.services.rag_service import RagService
from app.services.ingest_service import IngestService
from app.services.upload_service import UploadService
from app.services.admin_service import AdminService
from app.services.idempotency_service import IdempotencyService
from app.core.redis_coordinator import get_client, RedisCoordinator



# ============================ 文档依赖 ============================

def get_document_repository(
        db: AsyncSession = Depends(get_db),
) -> DocumentRepository:
    """创建当前请求使用的 DocumentRepository。"""
    return DocumentRepository(db)


def get_document_service(
        repo: DocumentRepository = Depends(get_document_repository),
) -> DocumentService:
    """创建当前请求使用的 DocumentService。"""
    return DocumentService(repo)


# ============================ 认证依赖 ============================

def get_user_repository(
        db: AsyncSession = Depends(get_db),
) -> UserRepository:
    """创建当前请求使用的 UserRepository。

    注意：和 get_document_repository 用的是同一个 get_db，
    所以同一次请求里两者共享同一个 AsyncSession（FastAPI 会缓存依赖结果）。
    """
    return UserRepository(db)


def get_auth_service(
        user_repo: UserRepository = Depends(get_user_repository),
) -> AuthService:
    """创建当前请求使用的 AuthService。"""
    return AuthService(user_repo)


# auto_error=False：
#   默认的 True 在「没有 Authorization 头」时由 FastAPI 直接抛 401，
#   错误信息固定为英文 "Not authenticated"，我们无法改成中文，
#   也无法和「token 无效」用同一条提示。
#   关掉之后，所有异常情况都返回 None，由 get_current_user 统一处理。
bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
        credentials: Annotated[
            HTTPAuthorizationCredentials | None, Depends(bearer_scheme)
        ],
        user_repo: UserRepository = Depends(get_user_repository),
) -> User:
    """从 Authorization: Bearer <token> 解析出当前用户。

    任何一种失败都返回 401：
        没有 Authorization 头 / 头格式不对 / token 签名无效 /
        token 已过期 / token 格式损坏 / token 里缺 claim /
        token 里的用户已被删除

    🔴 为什么解析出 user_id 之后还要查一次库：
        token 反映的是「签发那一刻」的事实，数据库是「现在」的事实。
        用户可能已经被删除。token 只能回答「你是谁」，
        不能回答「你现在还在不在」—— 后者必须查当前状态。
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未认证或认证已失效",
        # 401 按 RFC 7235 必须带 WWW-Authenticate，
        # 客户端才知道该用哪种方式重新认证。
        headers={"WWW-Authenticate": "Bearer"},
    )

    # 没有 Authorization 头，或格式不是 "Bearer xxx"
    if credentials is None:
        raise unauthorized

    try:
        payload = decode_access_token(credentials.credentials)
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        # PyJWTError —— 签名无效 / 已过期 / 格式损坏 / 缺 claim（一定发生）
        # KeyError   —— payload 里没有 sub（当前 require 配置下不可达，防御性）
        # ValueError —— sub 不是数字（当前签发逻辑下不可达，防御性）
        # 三种情况处理方式相同，所以放一个 except。
        raise unauthorized

    # 🔴 重新查库，不信任 token 里的内容
    user = await user_repo.get(user_id)
    # 🔴 逻辑删除后旧 JWT 必须立即失效；不能只依赖登录时检查
    if user is None or not user.is_active:
        raise unauthorized

    return user


# ============================ 聊天依赖 ============================
def get_chat_service() -> ChatService:
    """创建 ChatService。
    注意：它**不依赖 get_db** —— 对话不碰数据库，
    所以这里没有 Repository，也没有 AsyncSession 参与。
    以后对话要落库（历史记录）时，才把 get_db 加进来。
    """
    return ChatService()

# ============================ RAG 依赖 ============================
def get_rag_service() -> RagService:
    """创建 RagService。

    注意：它**不依赖 get_db** —— RAG 检索走 Milvus，不碰 MySQL。
    """
    return RagService()

# ============================ 索引依赖 ============================
def get_ingest_service(
        repo: DocumentRepository = Depends(get_document_repository),
) -> IngestService:
    """
    创建当前请求使用的 IngestService。
    和 DocumentService 共用同一个 Repository（进而共用同一个 AsyncSession）：
    索引流程里既要读文档行，也要写 status，必须同一个事务。
    """
    return IngestService(repo)

# ============================ 文件上传依赖 ============================
def get_upload_service(
        repo: DocumentRepository = Depends(get_document_repository),
) -> UploadService:
    """创建当前请求使用的 UploadService。"""
    return UploadService(repo)
# 路由里可以直接写 current_user: CurrentUser，省掉一长串 Depends(...)
CurrentUser = Annotated[User, Depends(get_current_user)]


# ============================ 管理员权限 ============================
# 🔴 长期权限只依赖数据库 users.is_admin；环境变量白名单已移除。
logger = logging.getLogger(__name__)


async def require_admin(request: Request, current_user: CurrentUser) -> User:
    """MCP / Skill / 用户管理接口的统一授权依赖。

    未登录由 `get_current_user` 返回 401；
    已停用用户在 `get_current_user` 已返回 401；
    已登录但不是管理员 -> 403。
    """
    if not getattr(current_user, "is_active", False):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员权限",
        )

    logger.info(
        "管理员授权通过 | user_id=%s username=%s method=%s path=%s",
        current_user.id, getattr(current_user, "username", ""),
        request.method, request.url.path,
    )
    return current_user


AdminUser = Annotated[User, Depends(require_admin)]


def get_admin_service(
        db: AsyncSession = Depends(get_db),
        user_repo: UserRepository = Depends(get_user_repository),
) -> AdminService:
    """管理员服务 + 永久删除编排（共享同一个 AsyncSession 事务）。"""
    from app.repositories.account_data_repository import AccountDataRepository
    from app.repositories.user_deletion_repository import UserDeletionRepository
    from app.services.account_deletion_service import AccountDeletionService

    deletion_repo = UserDeletionRepository(db)
    data_repo = AccountDataRepository(db)
    deletion_service = AccountDeletionService(user_repo, deletion_repo, data_repo)
    return AdminService(user_repo, deletion_service=deletion_service)


# ============================ 会话依赖 ============================
def get_conversation_repository(
        db: AsyncSession = Depends(get_db),
) -> ConversationRepository:
    """创建当前请求使用的 ConversationRepository。"""
    return ConversationRepository(db)

# ============================ Redis 协调层依赖 ============================
def get_redis_coordinator() -> RedisCoordinator | None:
    """Redis 未启用 / lifespan 未触发时返回 None → Service 完全走旧路径。"""
    client = get_client()
    return RedisCoordinator(client) if client is not None else None

# ============================ 幂等依赖（B-02 / T5a）============================
def get_idempotency_service(
        db: AsyncSession = Depends(get_db),
        coordinator: RedisCoordinator | None = Depends(get_redis_coordinator),
) -> IdempotencyService:
    """创建当前请求使用的 IdempotencyService。

     与 get_conversation_repository 共享同一个 AsyncSession：
       FastAPI 对同一个 Depends(get_db) 会缓存结果（见本文件 L52-53）。
       会话归属校验先 commit，幂等 claim 之后才开新事务；
       因此 claim 内部遇到 1062 时的 rollback 不会回滚掉已提交的 touch。
    """
    return IdempotencyService(db, coordinator=coordinator)
