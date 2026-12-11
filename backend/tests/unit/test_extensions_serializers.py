"""阶段 MCP/Skill 扩展：serializers 专项测试。

重点不是"能输出 dict"，而是"**只**输出白名单里的键"：
    任何内部字段（env / args / trusted / allowed_tools / 本地名单）
    一旦出现在输出里，就是安全事故。

全部纯本地：不联网、不读库、不调用 LLM（纯度检查只起一个子进程）。
"""
from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from pathlib import Path

from app.extensions import serializers
from app.extensions.enums import McpTransportType, ServerStatus, SkillStatus, ToolPermission
from app.extensions.models import (
    McpServerConfig,
    McpToolDescriptor,
    SkillMetadata,
    ToolPolicyDecision,
)
from app.extensions.serializers import (
    SERVER_PUBLIC_KEYS,
    SKILL_PUBLIC_KEYS,
    TOOL_PUBLIC_KEYS,
    server_to_public,
    skill_to_public,
    tool_to_public,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------

def _config(**overrides):
    base = dict(
        name="filesystem",
        transport=McpTransportType.STDIO,
        command="npx -y @modelcontextprotocol/server-filesystem",
        args=("--root", "/data"),
        env={"GITHUB_TOKEN": "ghp_SECRET_VALUE"},
        description="本地文件读写",
    )
    base.update(overrides)
    return McpServerConfig(**base)


def _tool(**overrides):
    base = dict(
        server_name="filesystem",
        tool_name="read_file",
        description="读取文件",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        annotations={"readOnlyHint": True},
    )
    base.update(overrides)
    return McpToolDescriptor(**base)


def _skill(**overrides):
    base = dict(
        name="rag-evaluation",
        description="RAG 效果评测",
        status=SkillStatus.AVAILABLE,
        scenarios=("评测集回归", "参数对比"),
        source="skills/rag-evaluation/SKILL.md",
        updated_at="2026-11-28T10:12:00+08:00",
        reason=None,
    )
    base.update(overrides)
    return SkillMetadata(**base)


# --------------------------------------------------------------------------
# 一、合法投影
# --------------------------------------------------------------------------

def test_server_projection_basic():
    out = server_to_public(_config())
    assert out["id"] == "filesystem"
    assert out["name"] == "filesystem"
    assert out["transport"] == "stdio"
    assert out["enabled"] is True
    assert out["description"] == "本地文件读写"
    assert out["command"].startswith("npx -y")


def test_tool_projection_basic():
    out = tool_to_public(_tool())
    assert out["id"] == "filesystem::read_file"
    assert out["qualified_name"] == "filesystem::read_file"
    assert out["name"] == "read_file"
    assert out["server_id"] == "filesystem"
    assert out["input_schema"]["type"] == "object"


def test_skill_projection_basic():
    out = skill_to_public(_skill())
    assert out["name"] == "rag-evaluation"
    assert out["status"] == "available"
    assert out["scenarios"] == ["评测集回归", "参数对比"]
    assert out["source"] == "skills/rag-evaluation/SKILL.md"


def test_output_is_json_serializable():
    payload = {
        "server": server_to_public(_config()),
        "tool": tool_to_public(_tool()),
        "skill": skill_to_public(_skill()),
    }
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "filesystem" in dumped


# --------------------------------------------------------------------------
# 二、None / UNKNOWN / 空集合 的语义保留
# --------------------------------------------------------------------------

def test_unknown_status_preserved_not_converted():
    """没有运行状态来源时 status 必须是 None，不能变成 disconnected。"""
    out = server_to_public(_config())
    assert out["status"] is None
    assert out["status"] != ServerStatus.DISCONNECTED.value


def test_unknown_skill_status_preserved():
    out = skill_to_public(_skill(status=SkillStatus.UNKNOWN))
    assert out["status"] == "unknown"
    assert out["status"] != "available"
    assert out["status"] != "unavailable"


def test_none_fields_preserved():
    out = server_to_public(_config(command=None, url=None, description=None))
    assert out["command"] is None
    assert out["url"] is None
    assert out["description"] is None


def test_empty_tuple_becomes_empty_list_not_none():
    out = skill_to_public(_skill(scenarios=()))
    assert out["scenarios"] == []
    assert out["scenarios"] is not None


def test_tool_count_none_is_not_zero():
    out = server_to_public(_config())
    assert out["tool_count"] is None
    assert out["tool_count"] != 0


def test_runtime_fields_can_be_supplied_by_caller():
    """有来源时按原值输出（未来 MCP Client 提供）。"""
    out = server_to_public(
        _config(),
        status=ServerStatus.CONNECTED,
        tool_count=3,
        updated_at="2026-12-07T22:00:00+08:00",
        latency_ms=12.5,
        error=None,
    )
    assert out["status"] == "connected"
    assert out["tool_count"] == 3
    assert out["latency_ms"] == 12.5


# --------------------------------------------------------------------------
# 三、白名单：敏感字段一个都不能出现
# --------------------------------------------------------------------------

def test_env_never_leaks():
    out = server_to_public(_config())
    assert "env" not in out
    # 连值都不能以任何形式出现在输出里
    assert "ghp_SECRET_VALUE" not in json.dumps(out, ensure_ascii=False)
    assert "GITHUB_TOKEN" not in json.dumps(out, ensure_ascii=False)


def test_args_never_leaks():
    out = server_to_public(_config(args=("--token", "ghp_SECRET_VALUE")))
    assert "args" not in out
    assert "ghp_SECRET_VALUE" not in json.dumps(out, ensure_ascii=False)


def test_headers_key_never_present():
    """当前模型没有 headers 字段；将来若新增，也必须留在白名单之外。"""
    out = server_to_public(_config())
    assert "headers" not in out


def test_trust_policy_fields_never_leak():
    """信任策略是内部字段，投影里不能出现任何一项。"""
    out = server_to_public(_config())
    for key in (
        "trusted",
        "allowed_tools",
        "locally_verified_readonly_tools",
        "blocked_tools",
        "timeout_seconds",
    ):
        assert key not in out


def test_annotations_not_exposed_in_tool():
    """annotations 是外部声明，不可信；不对外暴露，避免前端自行推断权限。"""
    out = tool_to_public(_tool(annotations={"readOnlyHint": True, "destructiveHint": False}))
    assert "annotations" not in out
    assert "readOnlyHint" not in json.dumps(out, ensure_ascii=False)


def test_key_sets_match_whitelist_constants():
    """输出键集合必须与声明的白名单完全一致 —— 多一个键就说明有人偷偷加了字段。"""
    assert set(server_to_public(_config())) == SERVER_PUBLIC_KEYS
    assert set(tool_to_public(_tool())) == TOOL_PUBLIC_KEYS
    assert set(skill_to_public(_skill())) == SKILL_PUBLIC_KEYS


def test_no_dataclass_asdict_in_source():
    """禁止用 asdict / vars / __dict__ 全量导出（用 AST 检查，避开文档字符串里的举例）。"""
    tree = ast.parse(inspect.getsource(serializers))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in {"asdict", "vars"}:
                offenders.append(func.id)
            if isinstance(func, ast.Attribute) and func.attr == "asdict":
                offenders.append("asdict")
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            offenders.append("__dict__")
    assert offenders == [], f"发现了全量导出用法: {offenders}"


def test_projection_does_not_mutate_source():
    """投影不能改到内部对象；返回的 dict 改动也不应影响原对象。"""
    config = _config()
    out = server_to_public(config)
    out["name"] = "changed"
    assert config.name == "filesystem"

    descriptor = _tool()
    tool_out = tool_to_public(descriptor)
    tool_out["input_schema"]["type"] = "changed"
    # 浅拷贝只保护顶层键；这里断言顶层 dict 不是同一个对象
    assert tool_out["input_schema"] is not descriptor.input_schema


# --------------------------------------------------------------------------
# 四、Tool 权限投影
# --------------------------------------------------------------------------

def test_tool_permission_unknown_without_decision():
    out = tool_to_public(_tool())
    assert out["permission"] == "unknown"
    # 没有决策时不能声称"不需要确认"
    assert out["requires_confirmation"] is None


def test_tool_permission_from_decision():
    allowed = ToolPolicyDecision(permission=ToolPermission.ALLOWED)
    out = tool_to_public(_tool(), decision=allowed)
    assert out["permission"] == "allowed"
    assert out["requires_confirmation"] is False

    confirm = ToolPolicyDecision(permission=ToolPermission.CONFIRM)
    out = tool_to_public(_tool(), decision=confirm)
    assert out["permission"] == "confirm"
    assert out["requires_confirmation"] is True

    blocked = ToolPolicyDecision(permission=ToolPermission.BLOCKED)
    out = tool_to_public(_tool(), decision=blocked)
    assert out["permission"] == "blocked"
    assert out["requires_confirmation"] is False


# --------------------------------------------------------------------------
# 五、Skill source 安全化
# --------------------------------------------------------------------------

def test_skill_source_absolute_path_hidden():
    for bad in (
        "/etc/skills/x/SKILL.md",
        "\\server\\share\\x",
        "C:\\ai-project\\skills\\x",
        "D:/example-workspace/skills/x",
        "skills/../etc/passwd",
    ):
        out = skill_to_public(_skill(source=bad))
        assert out["source"] is None, bad


def test_skill_source_relative_kept():
    out = skill_to_public(_skill(source="skills/rag-evaluation/SKILL.md"))
    assert out["source"] == "skills/rag-evaluation/SKILL.md"


def test_skill_source_none_kept():
    assert skill_to_public(_skill(source=None))["source"] is None


# --------------------------------------------------------------------------
# 六、纯度
# --------------------------------------------------------------------------

def test_import_does_not_pull_heavy_dependencies():
    code = (
        "import sys;"
        "import app.extensions.serializers;"
        "bad=[m for m in ('fastapi','langgraph','langchain','langchain_core',"
        "'sqlalchemy','httpx','pydantic') if m in sys.modules];"
        "print(','.join(bad))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "", f"意外加载的重依赖: {proc.stdout.strip()}"
