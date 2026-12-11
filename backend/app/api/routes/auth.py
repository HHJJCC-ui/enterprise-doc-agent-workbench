"""认证路由：注册 / 登录 / 当前用户。

本层只做「调用 Service → 翻译成 HTTP 状态码」，
不含任何业务判断，也不直接操作数据库。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.dependencies import CurrentUser, get_auth_service
from app.core.config import settings
from app.core.login_rate_limit import (
    build_limiter,
    client_ip_of,
    normalize_username,
)
from app.schemas.auth import Token, UserLogin
from app.schemas.user import UserCreate, UserRead
from app.services.auth_service import AuthService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Auth"])


# 注册
@router.post(
    "/register",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    summary="注册",
)
async def register(
        payload: UserCreate,
        request: Request,
        auth_service: AuthService = Depends(get_auth_service),
) -> UserRead:
    """注册。

    🔴 AUTH-05：注册接口是用户名枚举通道（已占用 → 409）。
    本轮做两层缓解（不改变 201 / 409 的接口契约）：
      1. 失败频率限制：与登录共用限流器，账号维度 + IP 维度任一超限即 429；
      2. 时间对齐：`AuthService.register` 先哈希再查重，
         「已占用」与「注册成功」的耗时等价，消除时间差通道。
    彻底消除枚举需要改变接口契约（例如改为邮箱验证流程），不在本轮范围。
    """
    limiter = build_limiter()
    username = normalize_username(payload.username)
    ip = client_ip_of(request)

    decision = await limiter.is_blocked(username=username, ip=ip)
    if decision.blocked:
        logger.warning(
            "注册被限流拒绝 | scope=%s backend=%s", decision.scope, decision.backend,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="操作过于频繁，请稍后再试",
            headers={
                "Retry-After": str(settings.login_rate_limit.username_cooldown_seconds),
            },
        )

    user = await auth_service.register(payload)
    if user is None:
        # Service 返回 None 表示用户名已被占用
        await limiter.record_failure(username=username, ip=ip)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="用户名已被占用",
        )
    return user


# 登录
@router.post("/login", response_model=Token, summary="登录")
async def login(
        payload: UserLogin,
        request: Request,
        auth_service: AuthService = Depends(get_auth_service),
) -> Token:
    """登录。

    🔴 AUTH-01：失败频率限制。
      - 在**校验密码之前**先判定是否已在冷却期，避免被限流时仍消耗 bcrypt；
      - 账号维度与 IP 维度任一超限即拒绝；
      - 成功登录清除该账号与该来源的计数；
      - 🔴 拒绝响应不区分账号是否存在：计数对所有用户名一视同仁，
        因此 429 不会泄露账号存在性。
    """
    limiter = build_limiter()
    username = normalize_username(payload.username)
    ip = client_ip_of(request)

    decision = await limiter.is_blocked(username=username, ip=ip)
    if decision.blocked:
        # 只记维度与后端，不记用户名 / 密码 / 令牌
        logger.warning(
            "登录被限流拒绝 | scope=%s backend=%s", decision.scope, decision.backend,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="登录尝试过于频繁，请稍后再试",
            headers={
                "Retry-After": str(settings.login_rate_limit.username_cooldown_seconds),
                "WWW-Authenticate": "Bearer",
            },
        )

    token = await auth_service.login(payload)
    if token is None:
        await limiter.record_failure(username=username, ip=ip)
        # 🔴 只有一条提示，不区分「用户不存在」和「密码错误」——
        #    否则攻击者可以用登录接口枚举已注册的用户名。
        #
        #    手动抛 HTTPException(401) 时 FastAPI 不会自动加
        #    WWW-Authenticate 头，需要自己补（401 按规范应带）。
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await limiter.reset(username=username, ip=ip)
    return token


# 获取当前登录用户
@router.get("/me", response_model=UserRead, summary="获取当前登录用户")
async def read_me(current_user: CurrentUser) -> UserRead:
    # current_user 由 get_current_user 依赖提供。
    # 认证失败时依赖会先抛 401，本函数根本不会被执行。
    return current_user
