import logging

from fastapi import FastAPI
from contextlib import asynccontextmanager
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api.error_handlers import (
    register_llm_error_handlers,
    register_validation_error_handler,
)
from app.api.request_id import REQUEST_ID_HEADER, RequestIDMiddleware
from app.api.routes import health, documents, auth, chat,rag,stream,conversations,agent,skills,mcp,admin
from app.core.config import settings
from app.core.security_headers import SecurityHeadersMiddleware
from app.db.checkpointer import close_pool, init_pool, setup_checkpoint_tables
from app.db.retry import retry_db_startup
from app.db.session import close_engine, verify_connection
from app.core.redis_coordinator import close_redis, init_redis

logger = logging.getLogger(__name__)


async def _retry_db(component: str, operation) -> None:
    """统一使用 Settings 里的启动重试参数，避免两套池参数漂移。"""
    d = settings.db
    await retry_db_startup(
        operation,
        component=component,
        attempts=d.retry_attempts,
        initial_delay=d.retry_initial_delay,
        max_delay=d.retry_max_delay,
        total_timeout=d.retry_total_timeout,
        logger=logger,
    )


async def _shutdown_resources() -> None:
    """统一释放所有启动阶段创建的资源；单项失败不影响其余项。"""
    try:
        from app.services import instance_guard
        await instance_guard.release_instance_lock()
    except Exception:  # noqa: BLE001 - 退出阶段不抛
        logger.exception("永久删除单实例锁释放失败（已忽略）")

    try:
        from app.mcp.registry import registry
        await registry.close_all()
    except Exception:  # noqa: BLE001 - 退出阶段不抛
        logger.exception("MCP 连接关闭失败（已忽略）")

    for name, closer in (
        ("checkpointer 连接池", close_pool),
        ("Redis 客户端", close_redis),
        ("业务数据库连接池", close_engine),
    ):
        try:
            await closer()
        except Exception:  # noqa: BLE001 - 退出阶段不抛
            logger.exception("%s 关闭失败（已忽略）", name)


#创建生命周期管理器
@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        # ① 业务库探测：Engine 在 import 时创建，此处第一次真实连接。
        await _retry_db("业务数据库", verify_connection)
        # ② RAG-01：把数据库里所有「删除中」的文档同步进检索隔离注册表。
        #    🔴 fail closed：同步失败说明无法确认哪些文档正在删除，
        #    此时放行启动等于允许删除中的文档继续被检索 —— 直接拒绝启动。
        from app.services.document_deletion import sync_visibility_from_db

        await _retry_db("文档删除隔离同步", sync_visibility_from_db)
        # ③ Checkpointer 池：与业务库是两套独立池，同样需要启动重试。
        await init_pool(app)
        # ④ 官方 setup() 幂等建 checkpoint 表，先于任何 Agent 请求。
        await _retry_db("checkpoint 表初始化", setup_checkpoint_tables)
        # ⑤ Redis 可选协调层（未启用时为 no-op）。
        await init_redis(app)
        # ⑥ 永久删除单实例锁：拿不到直接拒绝启动（多实例部署不支持）。
        #    这是跨进程保护，覆盖 docker compose --scale backend=2 等场景。
        from app.services import instance_guard
        await instance_guard.require_instance_lock()
        # ⑦ 登记 MCP Server（只登记不连接；配置写错只记日志，不影响启动）
        from app.mcp.bootstrap import register_mcp_servers
        from app.mcp.registry import registry

        register_mcp_servers(registry)
    except BaseException:
        # 初始化中途失败：释放已创建的池，不留下半开连接。
        await _shutdown_resources()
        raise

    # ⑧ RAG-01：继续所有未完成的文档删除（标记后退出 / 向量删一半 / 删行失败）。
    #    单篇失败只记日志（文档保持不可检索、恢复依据保留），绝不阻断启动。
    try:
        from app.services.document_deletion import recover_pending_document_deletions

        await recover_pending_document_deletions()
    except Exception:  # noqa: BLE001 - 恢复失败不阻断启动，文档保持隔离
        logger.exception("未完成的文档删除恢复失败（已忽略，相关文档保持不可检索）")

    # ⑨ 账号删除：只读发现未完成的永久删除任务并留痕。
    #    🔴 启动期**绝不**自动删除用户数据：恢复必须由管理员显式触发
    #    （重新调用永久删除接口）。user_deletions 不设外键指向 users，
    #    用户行被物理删除后任务记录仍然存在，是唯一持久化恢复依据。
    try:
        from app.services.account_deletion_service import (
            discover_pending_account_deletions,
        )

        pending = await discover_pending_account_deletions()
        for item in pending:
            logger.warning(
                "发现未完成的账号永久删除任务，需管理员重试 | task_id=%s user_id=%s "
                "status=%s stage=%s attempts=%s",
                item["task_id"], item["user_id"], item["status"],
                item["stage"], item["attempts"],
            )
    except Exception:  # noqa: BLE001 - 只读发现失败不阻断启动
        logger.exception("未完成账号删除任务发现失败（已忽略）")

    try:
        yield
    finally:
        await _shutdown_resources()

# 创建 FastAPI 实例
app = FastAPI(
    title="rag", description="A simple RAG application", version="1.0.0",
    lifespan=lifespan)

# 上游模型服务异常 -> 503 / 500（只处理 openai.APIError 家族）
register_llm_error_handlers(app)
# 422 响应中的敏感输入（env/token 等）必须脱敏
register_validation_error_handler(app)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class InstanceWriteGuard:
    """多实例 fail closed：非单实例锁持有者拒绝一切写请求（纯 ASGI）。

    🔴 不使用 BaseHTTPMiddleware：它会改变取消/异常传播语义
       （客户端取消会被转成 "No response returned"）。
       GET/HEAD/OPTIONS 只读，不受影响。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        from app.services import instance_guard

        if not await instance_guard.is_instance_leader():
            response = JSONResponse(
                status_code=503,
                content={
                    "detail": "当前实例未持有单实例写锁，已拒绝写入；请保持单实例部署"
                },
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(InstanceWriteGuard)

def cors_middleware_kwargs() -> dict:
    """CORS 中间件参数（唯一真源）。

    🔴 AUTH-02：全部来自显式配置，安全默认 = 空来源列表。
       测试通过同一个函数构造应用，覆盖的是真实配置路径。
    """
    return {
        "allow_origins": settings.cors.allow_origins,
        "allow_credentials": settings.cors.allow_credentials,
        "allow_methods": settings.cors.allow_methods,
        "allow_headers": settings.cors.allow_headers,
        "expose_headers": settings.cors.expose_headers,
        "max_age": settings.cors.max_age,
    }


# 配置 CORS 中间件
# 🔴 AUTH-02：来源 / 方法 / 请求头全部来自显式配置，安全默认 = 空列表
#    （不允许任何跨域）。缺少配置时**绝不**退化为 `*`；
#    `*` 在配置校验阶段就被拒绝（见 app/core/config.py 的 CorsSettings）。
app.add_middleware(CORSMiddleware, **cors_middleware_kwargs())

# 请求追踪 ID（阶段16E-1）：后添加者更外层，确保所有响应（含异常）都带上 Header。
app.add_middleware(RequestIDMiddleware)

# 🔴 SEC-07：安全响应头。最后添加 = 最外层，覆盖所有响应
#    （含 CORS 预检、ExceptionMiddleware 生成的 4xx/5xx，以及未捕获异常的 500）。
app.add_middleware(SecurityHeadersMiddleware)

# 挂载路由
app.include_router(health.health_router)
app.include_router(documents.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")
app.include_router(rag.router, prefix="/api/v1")
app.include_router(stream.router, prefix="/api/v1")
app.include_router(conversations.router, prefix="/api/v1")
app.include_router(agent.router, prefix="/api/v1")
app.include_router(skills.router, prefix="/api/v1")
app.include_router(mcp.router, prefix="/api/v1")
app.include_router(admin.router, prefix="/api/v1")
