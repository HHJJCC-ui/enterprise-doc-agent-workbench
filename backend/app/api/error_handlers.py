"""上游模型服务异常 → HTTP 状态码映射。

设计原则：
    只把**确实属于"服务暂时不可用"**的异常映射成 503（客户端可重试）；
    配置错误 / 请求格式错误 / 程序 bug 仍然返回 500，不伪装成"稍后重试"。

    不向客户端返回 API Key、堆栈或上游原始报错 —— 只给一句可读提示。
    日志里只记异常类型与请求路径，不记上游 message（可能含敏感片段）。

覆盖范围：
    只注册 openai.APIError 家族的处理器，其他异常（ValueError、SQLAlchemy 异常等）
    完全不受影响，继续走 FastAPI 默认处理。
"""
import logging

import openai
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# 语义上属于"上游暂时不可用"的异常：客户端稍后重试可能成功。
# 注意 APITimeoutError 是 APIConnectionError 的子类，两者都列无害。
UNAVAILABLE_ERRORS: tuple[type[BaseException], ...] = (
    openai.APITimeoutError,        # 请求超时
    openai.APIConnectionError,     # 连不上（DNS / 网络 / 连接被拒）
    openai.RateLimitError,         # 429 限流
    openai.InternalServerError,    # 上游 5xx
)

_UNAVAILABLE_DETAIL = "模型服务暂时不可用，请稍后重试"
_FAILED_DETAIL = "模型调用失败"


def is_service_unavailable(exc: BaseException) -> bool:
    """该异常是否属于"上游服务不可用"（应映射 503）。"""
    return isinstance(exc, UNAVAILABLE_ERRORS)


def register_llm_error_handlers(app: FastAPI) -> None:
    """在 app 上注册 openai.APIError 的处理器。"""

    @app.exception_handler(openai.APIError)
    async def _handle_llm_error(request: Request, exc: openai.APIError) -> JSONResponse:
        if is_service_unavailable(exc):
            logger.warning(
                "上游模型服务不可用 | type=%s path=%s",
                type(exc).__name__,
                request.url.path,
            )
            return JSONResponse(status_code=503, content={"detail": _UNAVAILABLE_DETAIL})

        # 鉴权失败 / 请求格式错误 / 其他上游错误：属于配置或代码问题，不是"稍后重试"。
        logger.error(
            "模型调用失败（非服务不可用） | type=%s path=%s",
            type(exc).__name__,
            request.url.path,
        )
        return JSONResponse(status_code=500, content={"detail": _FAILED_DETAIL})


# --------------------------------------------------------------------------
# Pydantic 422 敏感输入脱敏
# --------------------------------------------------------------------------

_SENSITIVE_KEYS = frozenset({
    "env", "token", "password", "passwd", "secret", "authorization",
    "headers", "api_key", "apikey", "credential", "credentials",
})
_REDACTED = "***已脱敏***"


def _contains_sensitive_key(value: object) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                return True
            if _contains_sensitive_key(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_sensitive_key(item) for item in value)
    return False


def _json_safe(value: object) -> object:
    """把 Pydantic ctx 里的异常对象等转换成可 JSON 序列化内容。"""
    if isinstance(value, BaseException):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(child) for child in value]
    return value


def redact_validation_errors(exc: RequestValidationError) -> list[dict]:
    """保留 loc/msg/type，但把敏感字段的 input/ctx 替换掉。

    FastAPI 默认 422 会把请求体原样放进 `detail[].input`。
    用户误把令牌写进 `env` / `auth.token` 时，响应会回显该值。
    """
    redacted: list[dict] = []
    for error in exc.errors():
        item = {key: _json_safe(value) for key, value in dict(error).items()}
        loc = item.get("loc", ())
        sensitive = (
            any(str(part).lower() in _SENSITIVE_KEYS for part in loc)
            or _contains_sensitive_key(item.get("input"))
        )
        if sensitive:
            if "input" in item:
                item["input"] = _REDACTED
            if "ctx" in item:
                item["ctx"] = {}
        redacted.append(item)
    return redacted


def register_validation_error_handler(app: FastAPI) -> None:
    """注册 422 脱敏处理器；不改变状态码与 loc/msg 形状。"""

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        logger.info("请求参数校验失败 | path=%s", request.url.path)
        return JSONResponse(
            status_code=422,
            content={"detail": redact_validation_errors(exc)},
        )
