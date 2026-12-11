"""MCP 运行时的异常类型。

为什么单独一个文件：
    传输层（stdio / http）和客户端都会抛这些异常，放在一起才能被统一捕获。
    如果每个模块各定义一套，调用方要 import 三四个模块才知道该 catch 什么。

为什么都继承 RuntimeError：
    这些全是"运行期外部依赖出问题"，不是参数不合法。
    项目里 ValueError 留给"调用方传错了"（见 app/utils/idempotency.py 的约定）。
"""

from __future__ import annotations


class McpError(RuntimeError):
    """MCP 运行时错误的基类。"""


class McpConnectionError(McpError):
    """连接建立失败，或连接中途断开（子进程退出 / HTTP 连不上）。"""


class McpTimeoutError(McpError):
    """等待 MCP 响应超时。"""


class McpCredentialError(McpError):
    """认证凭据**取不到**（引用的环境变量未设置 / 为空）。

    与 `McpAuthError`（服务端拒收）分开：前者是部署/配置问题，
    后者是凭据本身无效，排查方向完全不同。
    """


class McpAuthError(McpError):
    """MCP Server 拒绝认证（HTTP 401 / 403）。

    单独一类是为了让管理页能提示"检查凭据"，而不是笼统的"连不上"。
    🔴 不携带任何响应正文：某些服务端会在错误体里回显 token 片段。
    """


class McpSessionExpiredError(McpError):
    """MCP 会话已失效（服务端对携带 Mcp-Session-Id 的请求返回 404）。

    🔴 与普通 404 区分：只有「已经建立过会话」之后的 404 才判定为会话失效，
       初始化阶段的 404 说明端点不存在，那是连接错误。
    🔴 单独一类是为了让调用链**不做自动重放**：tools/call 可能已经在服务端
       执行过，重发会造成副作用执行两次。调用方必须转成明确错误，
       由管理员在管理页重新连接。
    """


class McpProtocolError(McpError):
    """协议层错误：非法 JSON、缺字段、响应 id 不匹配。"""


class McpServerBusyError(McpError):
    """Server 上还有未完成的请求，拒绝断开/删除。

    🔴 这不是"删除失败了随便报个错"：粗暴 close 会把正在执行的
       tools/call 变成半截响应，调用方拿到的是"连接断开"而不是真实结果。
       所以宁可让管理员稍后重试，也不制造状态不一致。
    """


class McpRemoteError(McpError):
    """服务端返回了 JSON-RPC error 对象。

    JSON-RPC 2.0 规定 error 是 {code, message, data?}。
    code 是数字（-32601 method not found 之类），message 是给人看的。
    """

    def __init__(self, code: int | None, message: str, data: object = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"MCP 服务端错误 [{code}] {message}")
