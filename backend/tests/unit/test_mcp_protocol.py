"""MCP 协议层（纯函数）测试。

不涉及任何 IO：只验证消息构造、解码、error 转换、字段映射。
"""

from __future__ import annotations

import pytest

from app.mcp.errors import McpProtocolError, McpRemoteError
from app.mcp.http_transport import parse_sse_messages
from app.mcp.protocol import (
    build_notification,
    build_request,
    decode,
    extract_text,
    raise_for_error,
    tool_payload,
)


def test_build_request_shape():
    msg = build_request(1, "tools/list", {})
    assert msg == {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def test_build_request_without_params_omits_key():
    msg = build_request(2, "tools/list")
    assert "params" not in msg


def test_build_notification_has_no_id():
    msg = build_notification("notifications/initialized")
    assert msg == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert "id" not in msg


def test_decode_valid_object():
    assert decode('{"a": 1}') == {"a": 1}


@pytest.mark.parametrize("raw", ["not-json", "", "[1,2]", "123", "null"])
def test_decode_rejects_non_object(raw):
    with pytest.raises(McpProtocolError):
        decode(raw)


def test_raise_for_error_passes_success():
    raise_for_error({"jsonrpc": "2.0", "id": 1, "result": {}})


def test_raise_for_error_raises_remote_error():
    with pytest.raises(McpRemoteError) as excinfo:
        raise_for_error({
            "jsonrpc": "2.0", "id": 1,
            "error": {"code": -32601, "message": "Method not found"},
        })
    assert excinfo.value.code == -32601
    assert "Method not found" in str(excinfo.value)


def test_raise_for_error_handles_non_dict_error():
    with pytest.raises(McpRemoteError):
        raise_for_error({"jsonrpc": "2.0", "id": 1, "error": "boom"})


def test_tool_payload_maps_input_schema():
    """MCP 的 inputSchema(camel) 必须映射成 input_schema(snake)。"""
    payload = tool_payload({
        "name": "read_file",
        "description": "读文件",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
        "title": "Read File",          # 未使用字段，忽略
        "outputSchema": {"type": "object"},
    })
    assert payload == {
        "name": "read_file",
        "description": "读文件",
        "input_schema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
    }


def test_tool_payload_tolerates_non_dict():
    payload = tool_payload("not-a-dict")
    assert payload["name"] is None
    assert payload["input_schema"] is None


def test_extract_text_joins_text_items():
    result = {
        "content": [
            {"type": "text", "text": "第一行"},
            {"type": "text", "text": "第二行"},
        ]
    }
    assert extract_text(result) == "第一行\n第二行"


def test_extract_text_marks_non_text_items():
    result = {"content": [{"type": "image", "data": "..."}]}
    assert "image" in extract_text(result)


def test_extract_text_handles_missing_content():
    assert extract_text({}) == ""
    assert extract_text({"content": "not-a-list"}) == ""


def test_parse_sse_picks_all_messages():
    text = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","method":"notifications/message"}\n'
        "\n"
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n'
        "\n"
    )
    messages = parse_sse_messages(text)
    assert len(messages) == 2
    assert messages[1]["id"] == 7


def test_parse_sse_ignores_bad_json_and_comments():
    text = (
        ": keep-alive\n"
        "event: message\n"
        "data: {broken json\n"
        "\n"
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":1,"result":{}}\n'
        "\n"
    )
    messages = parse_sse_messages(text)
    assert len(messages) == 1
    assert messages[0]["id"] == 1
