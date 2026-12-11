"""SEC-07：安全响应头。

🔴 覆盖真实中间件路径：
   - 真实 `app.main.app`（正常响应 / 401 / 404 / 422 / Swagger）；
   - 真实 `SecurityHeadersMiddleware` 包裹的最小应用（403 / 500 / HTTPS HSTS）。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.security_headers import SecurityHeadersMiddleware, build_security_headers
from app.main import app as real_app

REQUIRED_ALWAYS = (
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "permissions-policy",
)


def _run(coro):
    return asyncio.run(coro)


def _assert_common(headers, where: str):
    for name in REQUIRED_ALWAYS:
        assert name in headers, f"{where} 缺少 {name}"
    assert headers["x-content-type-options"] == "nosniff", where
    assert headers["x-frame-options"] == "DENY", where
    assert headers["referrer-policy"] == "no-referrer", where


# ---------------------------------------------------------------------------
# 1. 真实应用：正常响应 / 401 / 404 / 422 / Swagger
# ---------------------------------------------------------------------------

def test_normal_response_has_security_headers():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.get("/health")
        assert r.status_code == 200
        _assert_common(r.headers, "200 /health")
        assert r.headers["cache-control"] == "no-store"
        # 🔴 HTTP 部署不得发送 HSTS
        assert "strict-transport-security" not in r.headers
    _run(scenario())


def test_401_response_has_security_headers():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.get("/api/v1/auth/me")
        assert r.status_code == 401
        _assert_common(r.headers, "401")
    _run(scenario())


def test_404_response_has_security_headers():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.get("/api/v1/definitely-not-a-route")
        assert r.status_code == 404
        _assert_common(r.headers, "404")
    _run(scenario())


def test_422_response_has_security_headers():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.post("/api/v1/auth/login", json={"username": "x"})
        assert r.status_code == 422
        _assert_common(r.headers, "422")
    _run(scenario())


def test_swagger_and_openapi_are_not_broken():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            docs = await c.get("/docs")
            spec = await c.get("/openapi.json")
        assert docs.status_code == 200
        assert spec.status_code == 200
        _assert_common(docs.headers, "/docs")
        _assert_common(spec.headers, "/openapi.json")
        # 🔴 未设置 CSP：Swagger UI 依赖内联脚本与样式
        assert "content-security-policy" not in docs.headers
    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 403 / 500（真实中间件 + 最小应用）
# ---------------------------------------------------------------------------

def _mini_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/forbidden")
    async def forbidden():
        raise HTTPException(status_code=403, detail="需要管理员权限")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("未捕获异常")

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    return app


def test_403_response_has_security_headers():
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=_mini_app()), base_url="http://test") as c:
            r = await c.get("/forbidden")
        assert r.status_code == 403
        _assert_common(r.headers, "403")
    _run(scenario())


def test_unhandled_500_still_has_security_headers():
    """🔴 未捕获异常的 500 由 ServerErrorMiddleware 在外层生成，
    本中间件必须主动兜住并补齐安全头。"""
    async def scenario():
        transport = ASGITransport(app=_mini_app(), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/boom")
        assert r.status_code == 500
        _assert_common(r.headers, "500")
    _run(scenario())


# ---------------------------------------------------------------------------
# 3. HSTS：只在真实 HTTPS 上发送
# ---------------------------------------------------------------------------

def test_hsts_absent_on_http():
    headers = build_security_headers({"type": "http", "scheme": "http"}, _FakeHeaders({}))
    names = [n for n, _ in headers]
    assert "Strict-Transport-Security" not in names


def test_hsts_present_on_https():
    headers = build_security_headers({"type": "http", "scheme": "https"}, _FakeHeaders({}))
    values = dict(headers)
    assert values["Strict-Transport-Security"] == "max-age=31536000"


def test_forwarded_proto_is_not_trusted_by_default():
    """🔴 任何客户端都能伪造 X-Forwarded-Proto；默认不得据此发送 HSTS。"""
    assert settings.security_headers.trust_forwarded_proto is False
    headers = build_security_headers(
        {"type": "http", "scheme": "http"},
        _FakeHeaders({"x-forwarded-proto": "https"}),
    )
    assert "Strict-Transport-Security" not in [n for n, _ in headers]


def test_forwarded_proto_used_only_when_explicitly_trusted(monkeypatch):
    monkeypatch.setattr(settings.security_headers, "trust_forwarded_proto", True)
    headers = build_security_headers(
        {"type": "http", "scheme": "http"},
        _FakeHeaders({"x-forwarded-proto": "https"}),
    )
    assert "Strict-Transport-Security" in [n for n, _ in headers]


def test_hsts_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings.security_headers, "hsts_enabled", False)
    headers = build_security_headers({"type": "http", "scheme": "https"}, _FakeHeaders({}))
    assert "Strict-Transport-Security" not in [n for n, _ in headers]


def test_hsts_include_subdomains_opt_in(monkeypatch):
    monkeypatch.setattr(settings.security_headers, "hsts_include_subdomains", True)
    headers = build_security_headers({"type": "http", "scheme": "https"}, _FakeHeaders({}))
    assert dict(headers)["Strict-Transport-Security"].endswith("; includeSubDomains")


# ---------------------------------------------------------------------------
# 4. 不覆盖已有响应头 / 不影响 CORS / 开发环境兼容
# ---------------------------------------------------------------------------

def test_existing_headers_are_not_overwritten():
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/preset")
    async def preset():
        from fastapi.responses import JSONResponse

        return JSONResponse(
            {"ok": True},
            headers={"X-Frame-Options": "SAMEORIGIN", "Cache-Control": "public, max-age=60"},
        )

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/preset")
        # 🔴 已有同名头不被覆盖（避免与可信代理设置的响应头冲突）
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
        assert r.headers["cache-control"] == "public, max-age=60"
        assert r.headers["x-content-type-options"] == "nosniff"
    _run(scenario())


def test_security_headers_do_not_break_cors(monkeypatch):
    from starlette.middleware.cors import CORSMiddleware

    from app.main import cors_middleware_kwargs

    monkeypatch.setattr(settings.cors, "allow_origins", ["https://kb.example.com"])
    app = FastAPI()
    app.add_middleware(CORSMiddleware, **cors_middleware_kwargs())
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/ping", headers={"Origin": "https://kb.example.com"})
        assert r.headers["access-control-allow-origin"] == "https://kb.example.com"
        _assert_common(r.headers, "CORS + 安全头")
    _run(scenario())


def test_dev_environment_is_not_locked_to_https():
    """开发环境（HTTP + Vite 代理）不得收到 HSTS。"""
    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.get("/health")
        assert r.status_code == 200
        assert "strict-transport-security" not in r.headers
    _run(scenario())


def test_no_csp_is_set():
    """后端只返回 JSON（+ Swagger UI），不设置 CSP。"""
    headers = build_security_headers({"type": "http", "scheme": "http"}, _FakeHeaders({}))
    assert "Content-Security-Policy" not in [n for n, _ in headers]


def test_middleware_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings.security_headers, "enabled", False)

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=real_app), base_url="http://test") as c:
            r = await c.get("/health")
        assert "x-content-type-options" not in r.headers
    _run(scenario())


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class _FakeHeaders:
    def __init__(self, mapping: dict):
        self._m = {k.lower(): v for k, v in mapping.items()}

    def get(self, key, default=""):
        return self._m.get(str(key).lower(), default)
