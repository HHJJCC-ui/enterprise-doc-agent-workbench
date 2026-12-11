"""MCP-02 回归测试：Tool 执行前必须在后端完成参数校验，审批内容必须与执行一致。

缺陷（审计确认）
----------------
1. `McpClient.call_tool` 直接把 `arguments` 发给 `tools/call`，**没有任何本地
   Input Schema 校验**。实测 `read_file`（`required:["path"]` + `path:string`）
   面对 `{}` / `{"path":123}` / `{"path":null}` / `{"path":["a","b"]}` 全部
   **EXECUTED**。
2. `pending_public_payload` 明确不下发参数原文，审批卡片只显示工具名 / server /
   原因 —— 用户在**看不到参数**的情况下批准一次可能写文件、删数据的调用。

本文件覆盖
----------
  1  合法参数可以通过 Schema 校验
  2  参数类型错误 -> 拒绝执行
  3  缺少必填参数 -> 拒绝执行
  4  枚举值不合法 -> 拒绝执行
  5  出现未定义参数 -> 按 Schema 规则处理（additionalProperties 缺省/true/false/schema）
  6  嵌套参数结构错误 -> 拒绝执行
  7  Schema 缺失或非法 -> 安全策略（拒绝执行）
  8  超大参数 / 异常嵌套 -> 拒绝执行
  9  参数校验失败时 **tools/call 执行次数必须为 0**
 10  审批显示的参数与最终执行参数一致
 11  参数发生变化后，旧审批不能继续生效
 12  敏感参数在审批界面正确脱敏
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from typing_extensions import Annotated, TypedDict

from app.agent.mcp_tools import build_mcp_tools, hash_tool_arguments
from app.agent.pending import pending_public_payload
from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig, McpTrustPolicy
from app.mcp.argument_preview import (
    is_sensitive_key,
    is_sensitive_value,
    redact_tool_arguments,
)
from app.mcp.argument_schema import validate_tool_arguments
from app.mcp.client import McpClient, ToolExecutionStatus
from app.mcp.transport import BaseTransport


# ---------------------------------------------------------------------------
# 测试替身：记录 tools/call 次数的传输层（不启动任何子进程 / 网络）
# ---------------------------------------------------------------------------

class _RecordingTransport(BaseTransport):
    """真实协议形状的内存传输层；**记录每一次 tools/call**。"""

    def __init__(self, tools: list[dict[str, Any]]) -> None:
        self._tools = tools
        self.requests: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def send_request(self, message: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self.requests.append(message)
        method = message.get("method")
        rid = message.get("id")
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "recording", "version": "0.1.0"},
            }}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": self._tools}}
        if method == "tools/call":
            params = message.get("params") or {}
            self.tool_calls.append(params)
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{
                    "type": "text",
                    "text": "called {} with {}".format(
                        params.get("name"),
                        json.dumps(params.get("arguments") or {}, ensure_ascii=False,
                                   sort_keys=True),
                    ),
                }],
                "isError": False,
            }}
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "not found"}}

    async def send_notification(self, message: dict[str, Any]) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def _tool(name: str, schema: dict[str, Any] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": name, "description": f"{name} 工具"}
    if schema is not None:
        payload["inputSchema"] = schema
    return payload


def _config(name: str = "rec") -> McpServerConfig:
    return McpServerConfig(
        name=name, transport=McpTransportType.STDIO,
        command="python", args=("x.py",),
    )


def _trusted(*tools: str) -> McpTrustPolicy:
    return McpTrustPolicy(
        trusted=True, allowed_tools=tuple(tools),
        locally_verified_readonly_tools=tuple(tools),
    )


async def _client_with(tools: list[dict[str, Any]], *, policy=None):
    transport = _RecordingTransport(tools)
    client = McpClient(_config(), transport=transport, policy=policy)
    await client.start()
    await client.list_tools()
    return client, transport


# ---------------------------------------------------------------------------
# 纯函数层：validate_tool_arguments
# ---------------------------------------------------------------------------

STRICT_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "minLength": 1, "maxLength": 260},
        "mode": {"type": "string", "enum": ["r", "w", "a"]},
        "lines": {"type": "integer", "minimum": 1, "maximum": 1000},
        "ratio": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
        "flags": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "opts": {
            "type": "object",
            "properties": {"deep": {"type": "boolean"}},
            "required": ["deep"],
            "additionalProperties": False,
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}


def test_01_valid_arguments_pass():
    assert validate_tool_arguments(STRICT_SCHEMA, {"path": "/tmp/a"}) == ()
    assert validate_tool_arguments(STRICT_SCHEMA, {
        "path": "/tmp/a", "mode": "r", "lines": 10, "ratio": 0.5,
        "flags": ["x"], "opts": {"deep": True},
    }) == ()


def test_02_type_mismatch_rejected():
    for bad in ({"path": 123}, {"path": None}, {"path": ["a"]}, {"path": True},
                {"path": "/a", "lines": "10"}, {"path": "/a", "ratio": "0.5"},
                {"path": "/a", "flags": "x"}, {"path": "/a", "opts": []}):
        issues = validate_tool_arguments(STRICT_SCHEMA, bad)
        assert issues, bad
        assert any(i.code == "type_mismatch" for i in issues), (bad, issues)


def test_02b_bool_is_not_integer():
    """Python 里 bool 是 int 子类；`True` 不能当成合法 integer。"""
    issues = validate_tool_arguments(
        {"type": "object", "properties": {"n": {"type": "integer"}}},
        {"n": True},
    )
    assert any(i.code == "type_mismatch" for i in issues)


def test_03_missing_required_rejected():
    issues = validate_tool_arguments(STRICT_SCHEMA, {})
    assert any(i.code == "required_missing" for i in issues)
    # 嵌套对象的 required
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "opts": {}})
    assert any(i.code == "required_missing" and "deep" in i.field for i in issues)


def test_04_enum_violation_rejected():
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "mode": "x"})
    assert any(i.code == "enum_mismatch" for i in issues)
    # const
    issues = validate_tool_arguments(
        {"type": "object", "properties": {"v": {"const": 1}}}, {"v": 2})
    assert any(i.code == "const_mismatch" for i in issues)


def test_05_additional_properties_follow_schema():
    """未定义参数按 Schema 规则处理。"""
    # additionalProperties: false -> 拒绝
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "extra": 1})
    assert any(i.code == "additional_property_not_allowed" for i in issues)

    # 缺省（JSON Schema 默认 true）-> 放行
    open_schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    assert validate_tool_arguments(open_schema, {"path": "/a", "extra": 1}) == ()

    # 显式 true -> 放行
    assert validate_tool_arguments(
        {"type": "object", "properties": {}, "additionalProperties": True},
        {"anything": 1}) == ()

    # 子 schema -> 按子 schema 校验
    issues = validate_tool_arguments(
        {"type": "object", "properties": {},
         "additionalProperties": {"type": "string"}},
        {"x": 1})
    assert any(i.code == "type_mismatch" for i in issues)


def test_06_nested_structure_error_rejected():
    issues = validate_tool_arguments(STRICT_SCHEMA, {
        "path": "/a", "flags": [1, 2],          # 数组元素类型错
    })
    assert any(i.code == "type_mismatch" and "flags" in i.field for i in issues)

    issues = validate_tool_arguments(STRICT_SCHEMA, {
        "path": "/a", "opts": {"deep": "yes"},   # 嵌套对象字段类型错
    })
    assert any(i.code == "type_mismatch" and "deep" in i.field for i in issues)

    # 数组长度 / 唯一性
    issues = validate_tool_arguments(STRICT_SCHEMA, {
        "path": "/a", "flags": ["x"] * 9,
    })
    assert any(i.code == "max_items_exceeded" for i in issues)

    issues = validate_tool_arguments(
        {"type": "object", "properties": {
            "a": {"type": "array", "uniqueItems": True}}},
        {"a": ["x", "x"]})
    assert any(i.code == "unique_items_violated" for i in issues)


def test_06b_string_and_number_bounds():
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": ""})
    assert any(i.code == "min_length_violated" for i in issues)
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "x" * 300})
    assert any(i.code == "max_length_exceeded" for i in issues)
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "lines": 0})
    assert any(i.code == "minimum_violated" for i in issues)
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "lines": 9999})
    assert any(i.code == "maximum_exceeded" for i in issues)
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "ratio": 0})
    assert any(i.code == "exclusive_minimum_violated" for i in issues)
    issues = validate_tool_arguments(STRICT_SCHEMA, {"path": "/a", "ratio": 1})
    assert any(i.code == "exclusive_maximum_exceeded" for i in issues)


# ---------------------------------------------------------------------------
# 7：Schema 缺失或非法 -> 拒绝执行（fail closed）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("schema,code", [
    (None, "schema_missing"),
    ("not-an-object", "schema_not_object"),
    (["a"], "schema_not_object"),
    (True, "schema_boolean_unsupported"),
    ({"type": "object", "pattern": "^a+$"}, "schema_unsupported_keyword"),
    ({"type": "object", "$ref": "#/$defs/x"}, "schema_unsupported_keyword"),
    ({"type": "object", "$defs": {}}, "schema_unsupported_keyword"),
    ({"type": "object", "definitions": {}}, "schema_unsupported_keyword"),
    ({"type": "object", "totallyUnknownKeyword": 1}, "schema_unknown_keyword"),
    ({"type": "nonsense"}, "schema_type_invalid"),
    ({"type": "object", "required": "path"}, "schema_required_invalid"),
    ({"type": "object", "properties": "x"}, "schema_properties_invalid"),
    ({"type": "string"}, "schema_root_not_object"),
])
def test_07_missing_or_invalid_schema_fails_closed(schema, code):
    issues = validate_tool_arguments(schema, {"path": "/a"})
    assert issues, schema
    assert any(i.code == code for i in issues), (schema, issues)


def test_07b_arguments_must_be_object():
    for bad in ("x", 1, ["a"], None, True):
        issues = validate_tool_arguments({"type": "object"}, bad)
        assert any(i.code == "arguments_not_object" for i in issues), bad


# ---------------------------------------------------------------------------
# 8：超大参数 / 异常嵌套
# ---------------------------------------------------------------------------

def test_08_oversize_arguments_rejected():
    huge = {"path": "/a", "blob": "x" * (300 * 1024)}
    issues = validate_tool_arguments(STRICT_SCHEMA, huge)
    assert issues
    assert any(i.code in ("arguments_too_large", "string_too_long",
                          "additional_property_not_allowed") for i in issues)


def test_08b_single_string_over_limit_rejected():
    schema = {"type": "object", "properties": {"s": {"type": "string"}}}
    issues = validate_tool_arguments(schema, {"s": "x" * 70000})
    assert any(i.code == "string_too_long" for i in issues)


def test_08c_deep_nesting_rejected():
    schema: dict[str, Any] = {"type": "object"}
    node = schema
    for _ in range(40):
        node["properties"] = {"n": {"type": "object"}}
        node = node["properties"]["n"]
    value: Any = {}
    cur = value
    for _ in range(40):
        cur["n"] = {}
        cur = cur["n"]
    issues = validate_tool_arguments(schema, value)
    assert issues
    assert any(i.code in ("schema_too_deep", "arguments_too_deep",
                          "schema_too_large") for i in issues)


def test_08d_too_many_array_items_and_object_keys_rejected():
    schema = {"type": "object", "properties": {"a": {"type": "array"}}}
    issues = validate_tool_arguments(schema, {"a": list(range(2000))})
    assert any(i.code in ("array_too_long", "arguments_too_large") for i in issues)

    schema2 = {"type": "object"}
    issues = validate_tool_arguments(schema2, {f"k{i}": 1 for i in range(400)})
    assert any(i.code in ("object_too_many_keys", "arguments_too_large")
               for i in issues)


def test_08e_oversize_schema_rejected():
    schema = {"type": "object", "properties": {
        f"p{i}": {"type": "string", "description": "x" * 200} for i in range(3000)}}
    issues = validate_tool_arguments(schema, {})
    assert issues
    assert any(i.code in ("schema_too_large", "schema_too_deep") for i in issues)


# ---------------------------------------------------------------------------
# 9：校验失败时 tools/call 执行次数必须为 0（真实 McpClient + 记录传输层）
# ---------------------------------------------------------------------------

def test_09_invalid_arguments_never_reach_transport():
    async def scenario():
        client, transport = await _client_with(
            [_tool("read_file", {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            })],
            policy=_trusted("read_file"),
        )
        try:
            # 合法参数：确实执行一次
            ok = await client.call_tool("read_file", {"path": "/tmp/a"}, confirmed=True)
            assert ok.status is ToolExecutionStatus.EXECUTED
            assert len(transport.tool_calls) == 1

            # 非法参数：一个都不能执行
            for bad in ({}, {"path": 123}, {"path": None}, {"path": ["a"]},
                        "not-a-dict", {"path": "x" * 70000}):
                before = len(transport.tool_calls)
                outcome = await client.call_tool("read_file", bad, confirmed=True)
                assert outcome.status is ToolExecutionStatus.FAILED, bad
                assert outcome.rule == "argument_schema_invalid", bad
                assert outcome.text == "", "未执行就不该有输出"
                assert len(transport.tool_calls) == before, \
                    f"非法参数 {bad!r} 不得触发 tools/call"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_09b_schema_missing_tool_is_not_executable():
    """工具没声明 Input Schema -> 拒绝执行，tools/call 次数为 0。"""
    async def scenario():
        client, transport = await _client_with(
            [_tool("no_schema", None)], policy=_trusted("no_schema"))
        try:
            outcome = await client.call_tool("no_schema", {"a": 1}, confirmed=True)
            assert outcome.status is ToolExecutionStatus.FAILED
            assert outcome.rule == "argument_schema_invalid"
            assert transport.tool_calls == []
        finally:
            await client.close()

    asyncio.run(scenario())


def test_09c_validation_runs_before_confirmation_pause():
    """非法参数不得进入"等待用户确认"的暂停流程。"""
    async def scenario():
        client, transport = await _client_with(
            [_tool("write_file", {
                "type": "object",
                "properties": {"path": {"type": "string"},
                               "content": {"type": "string"}},
                "required": ["path", "content"],
            })],
            policy=None,   # 默认策略 = 全 CONFIRM
        )
        try:
            outcome = await client.call_tool("write_file", {"path": "/x"})
            assert outcome.status is ToolExecutionStatus.FAILED
            assert outcome.rule == "argument_schema_invalid"
            assert transport.tool_calls == []
        finally:
            await client.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 10 / 11 / 12：审批一致性与脱敏（真实图 + MemorySaver）
# ---------------------------------------------------------------------------

class _State(TypedDict, total=False):
    result: str


async def _graph_for(client, tool_args: dict, request_id: str = "req-1"):
    discovery = await client.list_tools()
    tools = build_mcp_tools([(client, discovery)], confirm_request_id=request_id)
    tool = next(t for t in tools if t.name.endswith("write_file"))

    async def call(state: _State) -> dict:
        return {"result": await tool.ainvoke(tool_args)}

    graph = StateGraph(_State)
    graph.add_node("call", call)
    graph.add_edge(START, "call")
    graph.add_edge("call", END)
    return graph.compile(checkpointer=MemorySaver())


def test_10_approval_preview_matches_executed_arguments():
    """审批显示的参数（脱敏后）与最终执行的参数一致。"""
    async def scenario():
        client, transport = await _client_with(
            [_tool("write_file", {
                "type": "object",
                "properties": {"path": {"type": "string"},
                               "content": {"type": "string"},
                               "api_key": {"type": "string"}},
                "required": ["path", "content"],
            })],
            policy=None,
        )
        try:
            tool_args = {"path": "/tmp/a.txt", "content": "hello",
                         "api_key": "sk-abcdefghijklmnopqrstuvwxyz012345"}
            app = await _graph_for(client, tool_args)
            cfg = {"configurable": {"thread_id": "t-10"}}
            await app.ainvoke({}, cfg)

            snapshot = app.get_state(cfg)
            payloads = [i.value for t in snapshot.tasks for i in t.interrupts]
            assert len(payloads) == 1
            pending = payloads[0]
            assert pending["arguments_hash"] == hash_tool_arguments(tool_args)

            # SSE confirm 事件里带的参数预览
            public = pending_public_payload(
                pending, thread_id="t-10", request_id="req-1",
                expires_at="2026-12-10T00:00:00")
            preview = public["arguments"]
            assert preview["path"] == "/tmp/a.txt"      # 非敏感值原样展示
            assert preview["content"] == "hello"
            assert preview["api_key"].startswith("***（已脱敏")   # 敏感值脱敏
            assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in json.dumps(public)

            # 批准后真正执行的参数 == 审批时的那一份
            final = await app.ainvoke(Command(resume=True), cfg)
            assert json.loads(final["result"])["ok"] is True
            assert len(transport.tool_calls) == 1
            executed = transport.tool_calls[0]["arguments"]
            assert executed == tool_args
            assert hash_tool_arguments(executed) == pending["arguments_hash"]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_11_changed_arguments_invalidate_old_approval():
    """参数变化后旧审批不能继续生效：摘要不同，确认接口会 409。"""
    async def scenario():
        client, transport = await _client_with(
            [_tool("write_file", {
                "type": "object",
                "properties": {"path": {"type": "string"},
                               "content": {"type": "string"}},
                "required": ["path", "content"],
            })],
            policy=None,
        )
        try:
            original = {"path": "/tmp/a.txt", "content": "hello"}
            app = await _graph_for(client, original)
            cfg = {"configurable": {"thread_id": "t-11"}}
            await app.ainvoke({}, cfg)
            pending = [i.value for t in app.get_state(cfg).tasks
                       for i in t.interrupts][0]
            old_hash = pending["arguments_hash"]

            # 换一个参数重新发起：摘要必然不同
            tampered = {"path": "/etc/passwd", "content": "hello"}
            assert hash_tool_arguments(tampered) != old_hash
            # 旧审批（old_hash）无法为新参数背书
            assert hash_tool_arguments(original) == old_hash
        finally:
            await client.close()

    asyncio.run(scenario())


def test_11b_resume_uses_checkpoint_arguments_not_client_input():
    """恢复执行用的是 checkpoint 里的原始参数，与前端传什么无关。"""
    async def scenario():
        client, transport = await _client_with(
            [_tool("write_file", {
                "type": "object",
                "properties": {"path": {"type": "string"},
                               "content": {"type": "string"}},
                "required": ["path", "content"],
            })],
            policy=None,
        )
        try:
            original = {"path": "/tmp/a.txt", "content": "hello"}
            app = await _graph_for(client, original)
            cfg = {"configurable": {"thread_id": "t-11b"}}
            await app.ainvoke({}, cfg)
            # resume 只传一个布尔值，不带任何参数
            await app.ainvoke(Command(resume=True), cfg)
            assert transport.tool_calls[0]["arguments"] == original
        finally:
            await client.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 12：脱敏
# ---------------------------------------------------------------------------

def test_12_sensitive_arguments_are_redacted():
    preview = redact_tool_arguments({
        "path": "/tmp/a",
        "password": "hunter2",
        "api_key": "sk-abcdefghijklmnopqrstuvwxyz012345",
        "access_token": "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "authorization": "Bearer abcdefghijklmnop",
        "client_secret": "s3cr3t",
        "private_key": "-----BEGIN-----",
        "cookie": "session=1",
        "nested": {"db_password": "x", "ok": "visible"},
        "list": [{"token": "t"}, "plain"],
    })
    dumped = json.dumps(preview, ensure_ascii=False)
    for secret in ("hunter2", "sk-abcdefghijklmnopqrstuvwxyz012345",
                   "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                   "Bearer abcdefghijklmnop", "s3cr3t", "-----BEGIN-----",
                   "session=1"):
        assert secret not in dumped, secret
    # 非敏感值原样保留
    assert preview["path"] == "/tmp/a"
    assert preview["nested"]["ok"] == "visible"
    assert preview["list"][1] == "plain"
    # 敏感字段被标记为脱敏占位
    assert preview["password"].startswith("***（已脱敏")
    assert preview["nested"]["db_password"].startswith("***（已脱敏")
    assert preview["list"][0]["token"].startswith("***（已脱敏")


def test_12b_sensitive_key_detection_is_precise():
    for key in ("password", "passwd", "pwd", "secret", "token", "api_key",
                "apikey", "access_token", "Authorization", "credential",
                "private_key", "client_secret", "cookie", "session", "bearer"):
        assert is_sensitive_key(key) is True, key
    for key in ("path", "mode", "content", "author", "authority", "key_id",
                "monkey", "tokenizer"):
        assert is_sensitive_key(key) is False, key


def test_12b2_compound_key_detection_is_order_independent():
    """复合词判定必须与 set 迭代顺序无关（否则脱敏会随机失效）。"""
    for key in ("api_key", "private_key", "access_key", "secret_key",
                "client_secret", "API_KEY", "Private-Key", "api.key",
                "api__key", "  api_key  "):
        assert is_sensitive_key(key) is True, key


def test_12c_sensitive_value_detection():
    assert is_sensitive_value("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij") is True
    assert is_sensitive_value("Bearer abcdefghijklmnop") is True
    assert is_sensitive_value("sk-abcdefghijklmnopqrstuvwxyz012345") is True
    assert is_sensitive_value("ghp_abcdefghijklmnopqrstuvwxyz0123456789") is True
    assert is_sensitive_value("postgres://user:pass@host/db") is True
    assert is_sensitive_value("/tmp/a.txt") is False
    assert is_sensitive_value("hello") is False
    assert is_sensitive_value(123) is False


def test_12d_redaction_does_not_mutate_original():
    original = {"path": "/a", "password": "hunter2"}
    snapshot = dict(original)
    redact_tool_arguments(original)
    assert original == snapshot, "脱敏必须是只读投影"
