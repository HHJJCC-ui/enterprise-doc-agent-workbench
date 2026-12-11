"""健康检查：区分"进程活着"与"可以接单"。

🔴 /health 是历史接口，语义保持不变（静态 ok），任何已有调用都不受影响。
🔴 /health/live 不访问任何第三方依赖 —— 上游模型抖动不等于进程死亡。
🔴 /health/ready 只把"必要依赖"作为门控：当前是 MySQL。
   Redis 是可选加速层（设计上不可用时降级 MySQL-only），Milvus Lite 是
   进程内嵌且只读探测才安全 —— 两者如实报告状态，但不伪造通过、也不阻断就绪。
"""
import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.redis_coordinator import get_client
from app.db.session import verify_connection
from app.rag.vectorstore import get_milvus_client

health_router = APIRouter(tags=["Health"])

_CHECK_TIMEOUT = 2.0


@health_router.get("/health", summary="健康检查（兼容历史接口）")
def health():
    return {"status": "ok"}


@health_router.get("/health/live", summary="存活检查")
def health_live():
    """Liveness：只判断进程可响应，不触碰 MySQL / Redis / Milvus / 外部 API。"""
    return {"status": "alive"}


def _milvus_check() -> str:
    """只对已经存在的客户端做只读探测，绝不在健康检查里创建向量库。"""
    if get_milvus_client.cache_info().currsize == 0:
        return "not_initialized"
    try:
        client = get_milvus_client()
        return "ok" if client.has_collection(settings.vectorstore.collection_name) else "empty"
    except Exception as exc:  # noqa: BLE001 - 健康检查必须返回结构化状态
        return f"error:{type(exc).__name__}"


async def _redis_check() -> str:
    if not settings.redis.enabled:
        return "disabled"
    client = get_client()
    if client is None:
        return "unavailable"
    try:
        await asyncio.wait_for(client.ping(), timeout=_CHECK_TIMEOUT)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error:{type(exc).__name__}"


@health_router.get("/health/ready", summary="就绪检查")
async def health_ready():
    """Readiness：MySQL 连通才 ready；其他依赖如实列出，不泄露配置信息。"""
    checks: dict[str, str] = {}

    try:
        await asyncio.wait_for(verify_connection(), timeout=_CHECK_TIMEOUT)
        checks["mysql"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["mysql"] = f"error:{type(exc).__name__}"

    checks["redis"] = await _redis_check()
    try:
        checks["milvus"] = await asyncio.wait_for(
            asyncio.to_thread(_milvus_check), timeout=_CHECK_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001
        checks["milvus"] = f"error:{type(exc).__name__}"

    ready = checks["mysql"] == "ok"
    payload = {
        "status": "ready" if ready else "not_ready",
        "ready": ready,
        "checks": checks,
    }
    return JSONResponse(status_code=200 if ready else 503, content=payload)
