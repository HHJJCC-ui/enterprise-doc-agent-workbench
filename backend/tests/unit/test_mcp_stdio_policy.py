"""STDIO 命令白名单多边界与最小子进程环境测试。

🔴 全部使用真实文件路径；不执行危险命令，只做路径解析与拒绝判断。
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.mcp import registry as registry_module
from app.mcp.bootstrap import load_mcp_servers_from_env, register_mcp_servers
from app.mcp.client import McpClient, McpClientState
from app.mcp.config_store import ConfigStoreError, McpConfigStore
from app.mcp.errors import McpConnectionError
from app.mcp.registry import McpRegistry
from app.mcp.stdio_policy import (
    STDIO_ALLOWLIST_ENV,
    STDIO_PASSTHROUGH_ENV,
    build_stdio_child_env,
    check_stdio_allowed,
)

PY = sys.executable
FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


def _set_allowlist(monkeypatch, command: str = PY, args=(FAKE_SERVER,)) -> None:
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV, shlex.join([command, *(str(arg) for arg in args)]))


def _stdio_config(command: str = PY, args=(FAKE_SERVER,), name: str = "policy-test"):
    return McpServerConfig(
        name=name,
        transport=McpTransportType.STDIO,
        command=command,
        args=tuple(str(arg) for arg in args),
    )


# --------------------------------------------------------------------------
# 白名单路径严格性
# --------------------------------------------------------------------------

def test_empty_allowlist_denies(monkeypatch):
    monkeypatch.delenv(STDIO_ALLOWLIST_ENV, raising=False)
    reason = check_stdio_allowed(PY, (str(FAKE_SERVER),))
    assert reason and STDIO_ALLOWLIST_ENV in reason


def test_valid_absolute_prefix_is_allowed(monkeypatch):
    _set_allowlist(monkeypatch)
    assert check_stdio_allowed(PY, (str(FAKE_SERVER), "--mode", "ok")) is None


def test_bare_command_entry_is_denied(monkeypatch):
    monkeypatch.setenv(STDIO_ALLOWLIST_ENV, f"python {FAKE_SERVER}")
    reason = check_stdio_allowed("python", (str(FAKE_SERVER),))
    assert reason and "白名单" in reason


def test_submitted_bare_command_is_denied_even_if_path_changed(monkeypatch, tmp_path):
    _set_allowlist(monkeypatch)
    fake_python = tmp_path / "python.exe"
    fake_python.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path))
    reason = check_stdio_allowed("python", (str(FAKE_SERVER),))
    assert reason and "绝对路径" in reason


def test_dotdot_path_is_denied(monkeypatch):
    _set_allowlist(monkeypatch)
    python_path = Path(PY)
    tricky = python_path.parent.parent / ".." / python_path.parent.name / python_path.name
    reason = check_stdio_allowed(str(tricky), (str(FAKE_SERVER),))
    assert reason and ".." in reason


def test_symlinked_command_is_denied(monkeypatch, tmp_path):
    link = tmp_path / "python-link.exe"
    try:
        os.symlink(PY, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建符号链接")
    _set_allowlist(monkeypatch, command=str(link))
    reason = check_stdio_allowed(str(link), (str(FAKE_SERVER),))
    assert reason and "符号链接" in reason


def test_posix_case_sensitive_comparison(monkeypatch):
    _set_allowlist(monkeypatch, command=PY.upper())
    monkeypatch.setattr("app.mcp.stdio_policy.os.name", "posix")
    reason = check_stdio_allowed(PY, (str(FAKE_SERVER),))
    assert reason and "白名单" in reason


# --------------------------------------------------------------------------
# 多边界强制
# --------------------------------------------------------------------------

def test_client_start_enforces_before_spawning(monkeypatch):
    _set_allowlist(monkeypatch)
    client = McpClient(_stdio_config(command="python"))

    async def scenario():
        with pytest.raises(McpConnectionError):
            await client.start()
        assert client.state is not McpClientState.READY

    asyncio.run(scenario())


def test_registry_register_enforces(monkeypatch):
    _set_allowlist(monkeypatch)
    with pytest.raises(McpConnectionError):
        McpRegistry().register(_stdio_config(command="python"))


def test_env_config_load_skips_disallowed_stdio(monkeypatch):
    monkeypatch.delenv(STDIO_ALLOWLIST_ENV, raising=False)
    monkeypatch.setenv("MCP_SERVERS_JSON", json.dumps([{
        "name": "ops-stdio", "transport": "stdio", "command": PY,
        "args": [str(FAKE_SERVER)],
    }]))
    accepted, errors = load_mcp_servers_from_env()
    assert accepted == []
    assert errors and "白名单" in errors[0]


def test_file_config_load_skips_disallowed_stdio(tmp_path, monkeypatch):
    monkeypatch.delenv(STDIO_ALLOWLIST_ENV, raising=False)
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"version": 1, "servers": [{
        "name": "file-stdio", "transport": "stdio", "command": PY,
        "args": [str(FAKE_SERVER)],
    }]}), encoding="utf-8")
    monkeypatch.setenv("MCP_SERVERS_FILE", str(path))

    reg = McpRegistry()
    register_mcp_servers(reg)
    assert "file-stdio" not in reg.names()


# --------------------------------------------------------------------------
# 子进程环境与敏感信息
# --------------------------------------------------------------------------

def test_child_env_is_minimal_and_passthrough_is_explicit(monkeypatch):
    monkeypatch.setenv(STDIO_PASSTHROUGH_ENV, "MCP_TEST_TOKEN")
    monkeypatch.setenv("MCP_TEST_TOKEN", "should-pass")
    monkeypatch.setenv("UNRELATED_SECRET", "should-not-pass")

    env = build_stdio_child_env()
    assert env.get("MCP_TEST_TOKEN") == "should-pass"
    assert "UNRELATED_SECRET" not in env
    # 基础运行变量必须存在（Windows 上大小写不敏感）
    assert any(key.upper() == "PATH" for key in env)
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_invalid_passthrough_config_denies_all(monkeypatch):
    monkeypatch.setenv(STDIO_PASSTHROUGH_ENV, "MCP_TEST_TOKEN,BAD-NAME")
    monkeypatch.setenv("MCP_TEST_TOKEN", "should-not-pass")
    env = build_stdio_child_env()
    assert "MCP_TEST_TOKEN" not in env


def test_config_store_rejects_inline_env(tmp_path):
    store = McpConfigStore(tmp_path / "mcp.json")
    raw = {
        "name": "with-secret", "transport": "stdio", "command": PY,
        "args": [str(FAKE_SERVER)],
        "env": {"GITHUB_TOKEN": "fake-inline-value"},
    }
    with pytest.raises(ConfigStoreError) as exc:
        asyncio.run(store.add(raw))
    assert "env" in str(exc.value)
    assert "fake-inline-value" not in str(exc.value)
    assert not (tmp_path / "mcp.json").exists()


def test_load_configs_rejects_file_with_inline_env(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"version": 1, "servers": [{
        "name": "with-secret", "transport": "stdio", "command": PY,
        "args": [str(FAKE_SERVER)],
        "env": {"GITHUB_TOKEN": "fake-inline-value"},
    }]}), encoding="utf-8")
    configs, errors = McpConfigStore(path).load_configs()
    assert configs == []
    assert errors and "env" in errors[0]
    assert "fake-inline-value" not in errors[0]
