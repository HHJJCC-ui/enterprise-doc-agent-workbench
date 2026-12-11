"""error_handlers 单元测试。

验证两件事：
  1. 分类正确：超时/连接/限流/上游5xx → 503；鉴权/格式错误 → 500。
  2. FastAPI 集成正确：真实走一次 ASGI 请求，看返回的状态码与响应体。

不调用真实 LLM —— 异常对象用 httpx 构造，路由里直接 raise。
"""
import asyncio

import httpx
import openai
import pytest
from fastapi import FastAPI

from app.api.error_handlers import is_service_unavailable, register_llm_error_handlers

_REQ = httpx.Request("POST", "http://test/v1/chat")


def _timeout() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=_REQ)


def _connection() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=_REQ)


def _rate_limit() -> openai.RateLimitError:
    return openai.RateLimitError("429", response=httpx.Response(429, request=_REQ), body=None)


def _server_error() -> openai.InternalServerError:
    return openai.InternalServerError("500", response=httpx.Response(500, request=_REQ), body=None)


def _auth_error() -> openai.AuthenticationError:
    return openai.AuthenticationError("401", response=httpx.Response(401, request=_REQ), body=None)


def _bad_request() -> openai.BadRequestError:
    return openai.BadRequestError("400", response=httpx.Response(400, request=_REQ), body=None)


# ==================== 分类函数 ====================

@pytest.mark.parametrize("factory", [_timeout, _connection, _rate_limit, _server_error])
def test_unavailable_errors_classified_as_503(factory) -> None:
    assert is_service_unavailable(factory()) is True


@pytest.mark.parametrize("factory", [_auth_error, _bad_request])
def test_config_or_request_errors_not_unavailable(factory) -> None:
    # 鉴权失败/请求格式错误不是"服务不可用"，不能返回 503 让客户端盲目重试
    assert is_service_unavailable(factory()) is False


def test_plain_exception_not_unavailable() -> None:
    assert is_service_unavailable(ValueError("x")) is False


def test_runtime_error_not_unavailable() -> None:
    assert is_service_unavailable(RuntimeError("缺少 LLM_API_KEY")) is False


# ==================== FastAPI 集成 ====================

def _build_app(exc_factory) -> FastAPI:
    app = FastAPI()
    register_llm_error_handlers(app)

    @app.get("/boom")
    async def _boom():            # noqa: ANN202
        raise exc_factory()

    @app.get("/ok")
    async def _ok() -> dict:      # noqa: ANN202
        return {"ok": True}

    return app


def _get(app: FastAPI, path: str) -> httpx.Response:
    async def _run() -> httpx.Response:
        # raise_app_exceptions=False：未处理异常由 ServerErrorMiddleware 转成 500，
        # 而不是被 ASGITransport 重新抛出 —— 这样才能断言"默认行为没被 handler 改变"。
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)
    return asyncio.run(_run())


@pytest.mark.parametrize("factory", [_timeout, _connection, _rate_limit, _server_error])
def test_http_status_is_503_for_unavailable(factory) -> None:
    resp = _get(_build_app(factory), "/boom")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "模型服务暂时不可用，请稍后重试"


@pytest.mark.parametrize("factory", [_auth_error, _bad_request])
def test_http_status_is_500_for_config_errors(factory) -> None:
    resp = _get(_build_app(factory), "/boom")
    assert resp.status_code == 500
    assert resp.json()["detail"] == "模型调用失败"


def test_response_does_not_leak_internal_details() -> None:
    # 上游原始 message 里可能带 endpoint / key 片段，不能透传给客户端
    resp = _get(_build_app(_auth_error), "/boom")
    body = resp.text
    for leak in ("401", "sk-", "Bearer", "Traceback", "openai."):
        assert leak not in body


def test_normal_route_unaffected() -> None:
    # 注册了 handler 之后，正常路由仍然 200
    resp = _get(_build_app(_timeout), "/ok")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_other_exceptions_keep_default_behaviour() -> None:
    """只处理 openai.APIError；其他异常不应被这个 handler 接管。"""
    app = FastAPI()
    register_llm_error_handlers(app)

    @app.get("/value-error")
    async def _v():               # noqa: ANN202
        raise ValueError("普通业务异常")

    resp = _get(app, "/value-error")
    assert resp.status_code == 500
    # 默认 500 的响应体是 "Internal Server Error"（纯文本），不是我们的 JSON
    assert "模型调用失败" not in resp.text
