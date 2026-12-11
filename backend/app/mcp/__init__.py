"""MCP 运行时（客户端侧）。

与 `app/extensions/` 的分工：
    extensions  纯逻辑：词表、数据契约、配置校验、安全策略（不联网、不起进程）
    app.mcp     运行时：JSON-RPC 编解码、stdio/http 传输、连接生命周期、工具调用

依赖方向严格单向：`app.mcp → app.extensions`，反过来禁止。

本包刻意不做 re-export（同 `app/rag/__init__.py` 的理由）：
    client 依赖 httpx、stdio 依赖 asyncio 子进程，一旦在 __init__ 里集中导入，
    任何 `import app.mcp.protocol` 都会连带把 httpx 拖进来。
    调用方请显式导入具体模块：
        from app.mcp.client import McpClient
        from app.mcp.protocol import build_request
"""
