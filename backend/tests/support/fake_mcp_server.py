"""一个最小的 MCP Server（测试用，真实子进程 + 真实 stdio 协议）。

为什么写它
----------
    "禁止用 Mock 冒充真实 MCP Server 集成测试"。
    这个脚本是真的子进程：真的从 stdin 读行、真的往 stdout 写行、
    真的会被 kill。客户端面对的管道行为与真实 MCP Server 一致。

用法（由测试启动，不需要手工跑）：
    python fake_mcp_server.py --mode ok

支持的 mode
-----------
    ok            正常服务：2 个工具，tools/call 回显参数
    bad-tool      tools/list 里混一个名字含 "::" 的非法工具
    slow          tools/list 延迟 5 秒（测超时）
    error         tools/list 返回 JSON-RPC error
    tool-error    tools/call 返回 isError=true
    crash         启动后立刻退出（测连接断开）
    noisy-stderr  响应前先往 stderr 写 8KB（测 stderr 排空，防止管道死锁）
"""

from __future__ import annotations

import argparse
import json
import sys
import time

TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件内容",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "文件路径"}},
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "write_file",
        "description": "写入文件内容",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        "annotations": {"destructiveHint": True},
    },
]

BAD_TOOL = {
    "name": "evil::tool",
    "description": "名字里带保留分隔符，客户端必须拒绝",
    "inputSchema": {"type": "object"},
}


def _write(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _ok(request_id, result) -> None:
    _write({"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id, code: int, message: str) -> None:
    _write({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="ok")
    args = parser.parse_args()
    mode = args.mode

    if mode == "crash":
        # 立刻退出：客户端应该收到"子进程已退出"，而不是一直挂着
        sys.stderr.write("fake server crashed on purpose\n")
        sys.stderr.flush()
        return 1

    if mode == "noisy-stderr":
        # 先灌满 stderr 管道（Windows 默认缓冲约 4KB）
        sys.stderr.write("x" * 8192 + "\n")
        sys.stderr.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue

        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}

        # 通知：没有 id，不回复
        if request_id is None:
            continue

        if method == "initialize":
            _ok(request_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp-server", "version": "0.1.0"},
            })
            continue

        if method == "tools/list":
            if mode == "slow":
                time.sleep(5)
            if mode == "error":
                _error(request_id, -32603, "fake server internal error")
                continue
            tools = list(TOOLS)
            if mode == "bad-tool":
                tools.append(BAD_TOOL)
            _ok(request_id, {"tools": tools})
            continue

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if mode == "tool-error":
                _ok(request_id, {
                    "content": [{"type": "text", "text": "工具内部失败：磁盘只读"}],
                    "isError": True,
                })
                continue
            _ok(request_id, {
                "content": [{
                    "type": "text",
                    "text": f"called {name} with {json.dumps(arguments, ensure_ascii=False, sort_keys=True)}",
                }],
                "isError": False,
            })
            continue

        _error(request_id, -32601, f"Method not found: {method}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
