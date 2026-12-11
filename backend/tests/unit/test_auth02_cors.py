"""AUTH-02：CORS 配置安全。

🔴 覆盖真实中间件路径：用 `app.main.cors_middleware_kwargs()`（生产唯一真源）
   构造应用并真实发起请求（含 OPTIONS 预检）。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.middleware.cors import CORSMiddleware

from app.core.config import CorsSettings, settings
from app.main import cors_middleware_kwargs

TRUSTED = "https://kb.example.com"
EVIL = "https://evil.example.net"


def _run(coro):
    return asyncio.run(coro)


def _app_with_current_settings() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CORSMiddleware, **cors_middleware_kwargs())

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.post("/echo")
    async def echo(payload: dict):
        return payload

    return app


async def _request(app: FastAPI, method: str, path: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, path, **kwargs)


# ---------------------------------------------------------------------------
# 1. 缺少配置时的安全默认行为
# ---------------------------------------------------------------------------

def test_default_config_allows_no_cross_origin():
    """🔴 安全默认：未配置来源 = 不允许任何跨域，绝不退化为 `*`。"""
    assert settings.cors.allow_origins == []
    assert settings.cors.allow_credentials is False

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(app, "GET", "/ping", headers={"Origin": TRUSTED})
        assert r.status_code == 200
        assert "access-control-allow-origin" not in r.headers
    _run(scenario())


def test_default_config_rejects_preflight():
    async def scenario():
        app = _app_with_current_settings()
        r = await _request(
            app, "OPTIONS", "/ping",
            headers={
                "Origin": TRUSTED,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in r.headers
    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 通配符被拒绝
# ---------------------------------------------------------------------------

def test_wildcard_origin_is_rejected_by_config():
    for field in ("allow_origins", "allow_methods", "allow_headers", "expose_headers"):
        with pytest.raises(Exception) as exc:
            CorsSettings(**{field: ["*"]})
        assert "通配符" in str(exc.value), field


def test_wildcard_mixed_with_real_origin_is_rejected():
    with pytest.raises(Exception):
        CorsSettings(allow_origins=[TRUSTED, "*"])


# ---------------------------------------------------------------------------
# 3. 白名单 / 非白名单
# ---------------------------------------------------------------------------

def test_whitelisted_origin_is_allowed(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(app, "GET", "/ping", headers={"Origin": TRUSTED})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == TRUSTED
        assert r.headers.get("vary") == "Origin"
    _run(scenario())


def test_non_whitelisted_origin_gets_no_cors_headers(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(app, "GET", "/ping", headers={"Origin": EVIL})
        # 🔴 不可信来源不能获得浏览器可访问的跨域响应
        assert "access-control-allow-origin" not in r.headers
    _run(scenario())


def test_same_origin_request_is_unaffected(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(app, "GET", "/ping")
        assert r.status_code == 200
    _run(scenario())


# ---------------------------------------------------------------------------
# 4. OPTIONS 预检 / 方法 / 请求头
# ---------------------------------------------------------------------------

def test_preflight_allowed_for_whitelisted_origin(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(
            app, "OPTIONS", "/ping",
            headers={
                "Origin": TRUSTED,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == TRUSTED
        assert "authorization" in r.headers["access-control-allow-headers"].lower()
    _run(scenario())


def test_preflight_rejected_for_non_whitelisted_origin(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(
            app, "OPTIONS", "/ping",
            headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"},
        )
        assert "access-control-allow-origin" not in r.headers
    _run(scenario())


def test_disallowed_method_is_not_advertised(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])
    monkeypatch.setattr(settings.cors, "allow_methods", ["GET", "POST"])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(
            app, "OPTIONS", "/ping",
            headers={"Origin": TRUSTED, "Access-Control-Request-Method": "TRACE"},
        )
        allowed = r.headers.get("access-control-allow-methods", "")
        assert "TRACE" not in allowed.upper()
    _run(scenario())


def test_disallowed_header_is_not_advertised(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])
    monkeypatch.setattr(settings.cors, "allow_headers", ["Authorization"])

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(
            app, "OPTIONS", "/ping",
            headers={
                "Origin": TRUSTED,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-secret-header",
            },
        )
        allowed = r.headers.get("access-control-allow-headers", "").lower()
        assert "x-secret-header" not in allowed
    _run(scenario())


# ---------------------------------------------------------------------------
# 5. allow_credentials 与来源组合
# ---------------------------------------------------------------------------

def test_credentials_with_explicit_whitelist(monkeypatch):
    monkeypatch.setattr(settings.cors, "allow_origins", [TRUSTED])
    monkeypatch.setattr(settings.cors, "allow_credentials", True)

    async def scenario():
        app = _app_with_current_settings()
        r = await _request(app, "GET", "/ping", headers={"Origin": TRUSTED})
        assert r.headers["access-control-allow-origin"] == TRUSTED
        assert r.headers["access-control-allow-credentials"] == "true"
        # 🔴 凭据模式下绝不能出现 `*`
        assert r.headers["access-control-allow-origin"] != "*"
    _run(scenario())


def test_credentials_never_pair_with_wildcard():
    """`allow_credentials=True` + `*` 在配置层就被拒绝。"""
    with pytest.raises(Exception):
        CorsSettings(allow_origins=["*"], allow_credentials=True)


# ---------------------------------------------------------------------------
# 6. 最终配置要求
# ---------------------------------------------------------------------------

def test_default_methods_and_headers_are_minimal():
    assert settings.cors.allow_methods == ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
    assert "Authorization" in settings.cors.allow_headers
    assert "Content-Type" in settings.cors.allow_headers
    assert "Idempotency-Key" in settings.cors.allow_headers
    assert "X-Request-ID" in settings.cors.allow_headers
    assert settings.cors.expose_headers == ["X-Request-ID"]
    # 不提供 allow_origin_regex：宽泛正则会连带放行相似域名
    assert not hasattr(settings.cors, "allow_origin_regex")


def test_config_cleaning_deduplicates_and_trims():
    cfg = CorsSettings(allow_origins=[f" {TRUSTED} ", TRUSTED, ""])
    assert cfg.allow_origins == [TRUSTED]
