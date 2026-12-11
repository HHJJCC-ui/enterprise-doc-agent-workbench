"""MCP HTTP 认证配置的校验与脱敏。

覆盖本阶段最重要的一条安全边界：
    **配置只允许出现环境变量名，不允许出现令牌值。**
"""

from __future__ import annotations

from app.extensions.enums import McpAuthType, McpTransportType
from app.extensions.mcp_config import validate_mcp_server
from app.extensions.models import McpHttpAuth, McpServerConfig
from app.extensions.serializers import SERVER_PUBLIC_KEYS, server_to_public


def _http(**extra) -> dict:
    base = {
        "name": "remote",
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
    }
    base.update(extra)
    return base


def test_bearer_with_env_reference_is_accepted():
    result = validate_mcp_server(_http(
        auth={"type": "bearer", "token_env": "MCP_TOKEN_REMOTE"}))
    assert result.valid
    config = result.value
    assert config is not None
    assert config.auth is not None
    assert config.auth.type is McpAuthType.BEARER
    assert config.auth.token_env == "MCP_TOKEN_REMOTE"


def test_custom_headers_accept_env_references():
    result = validate_mcp_server(_http(
        headers_env={"X-Api-Key": "MCP_HEADER_API_KEY"}))
    assert result.valid
    assert result.value.headers_env == {"X-Api-Key": "MCP_HEADER_API_KEY"}


def test_token_env_must_use_mcp_prefix():
    result = validate_mcp_server(_http(
        auth={"type": "bearer", "token_env": "OPENAI_API_KEY"}))
    assert not result.valid
    assert result.issues[0].code == "auth_token_env_invalid"


def test_plaintext_token_field_is_rejected():
    """用户想把令牌直接写进配置 —— 必须明确拒绝，而不是静默丢掉。"""
    result = validate_mcp_server(_http(
        auth={"type": "bearer", "token": "sk-live-plaintext"}))
    assert not result.valid
    assert any(issue.code == "auth_unknown_field" for issue in result.issues)
    for issue in result.issues:
        assert "sk-live-plaintext" not in issue.message


def test_bearer_requires_token_env():
    result = validate_mcp_server(_http(auth={"type": "bearer"}))
    assert not result.valid
    assert result.issues[0].code == "auth_token_env_required"


def test_unsupported_auth_type_is_rejected():
    result = validate_mcp_server(_http(auth={"type": "oauth2"}))
    assert not result.valid
    assert result.issues[0].code == "auth_type_invalid"


def test_reserved_header_is_rejected():
    result = validate_mcp_server(_http(headers_env={"Authorization": "MCP_TOKEN_X"}))
    assert not result.valid
    assert result.issues[0].code == "header_name_reserved"


def test_authorization_header_is_case_insensitively_reserved():
    """Bearer 认证负责 Authorization；自定义头不允许大小写变体抢占它。"""
    for name in ("Authorization", "authorization", "AUTHORIZATION"):
        result = validate_mcp_server(_http(
            auth={"type": "bearer", "token_env": "MCP_TOKEN_X"},
            headers_env={name: "MCP_HEADER_AUTH"},
        ))
        assert not result.valid
        assert result.issues[0].code == "header_name_reserved"

    ok = validate_mcp_server(_http(
        auth={"type": "bearer", "token_env": "MCP_TOKEN_X"},
        headers_env={"X-Trace": "MCP_HEADER_TRACE"},
    ))
    assert ok.valid


def test_stdio_cannot_have_http_auth():
    result = validate_mcp_server({
        "name": "local",
        "transport": "stdio",
        "command": "python",
        "auth": {"type": "bearer", "token_env": "MCP_TOKEN_X"},
    })
    assert not result.valid
    assert result.issues[0].code == "transport_conflict"


def test_public_projection_hides_token_env_and_env_values():
    config = McpServerConfig(
        name="remote",
        transport=McpTransportType.HTTP,
        url="https://mcp.example.com/mcp",
        auth=McpHttpAuth(type=McpAuthType.BEARER, token_env="MCP_TOKEN_REMOTE"),
        env={"SECRET": "ghp_should_not_leak"},
        headers_env={"X-Api-Key": "MCP_HEADER_API_KEY"},
    )
    view = server_to_public(config, source="file")
    assert set(view) == SERVER_PUBLIC_KEYS
    assert view["auth_type"] == "bearer"
    assert "MCP_TOKEN_REMOTE" not in str(view)
    assert "ghp_should_not_leak" not in str(view)
    assert "headers_env" not in view
