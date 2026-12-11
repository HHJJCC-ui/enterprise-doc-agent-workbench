"""从 LangGraph checkpoint 里读取"等待确认"的挂起信息。

为什么单独一个文件
------------------
    SSE 路由（暂停时要知道暂停了什么）和确认路由（恢复前要验证参数摘要）
    都要读同一份东西。写两处必然漂移。

🔴 为什么从 checkpoint 读，而不是新加数据库列
    挂起信息（工具名、参数摘要）本来就存在图的 checkpoint 里（interrupt 的载荷）。
    再往 `agent_requests` 加三列会造成两份真相，还得处理"两边不一致"。
    checkpoint 是 LangGraph 的权威，DB 只记"这个请求处于等待确认"这一个事实。
"""

from __future__ import annotations

from typing import Any

# interrupt 载荷里的 kind，用来区分"这是工具确认"还是别的暂停原因
CONFIRMATION_KIND = "mcp_tool_confirmation"


async def read_pending_confirmation(graph, thread_id: str) -> dict[str, Any] | None:
    """读出该 thread 上挂起的工具确认请求；没有则返回 None。

    `graph` 必须是**编译后带 checkpointer** 的图。
    LangGraph 把中断放在 `snapshot.tasks[*].interrupts[*].value` 里。
    """
    config = {"configurable": {"thread_id": thread_id}}

    snapshot = None
    try:
        # 异步 checkpointer（本项目的 AIOMySQLSaver）走 aget_state
        snapshot = await graph.aget_state(config)
    except AttributeError:
        # 同步 checkpointer（例如测试里的 MemorySaver）
        snapshot = graph.get_state(config)

    for task in getattr(snapshot, "tasks", ()) or ():
        for item in getattr(task, "interrupts", ()) or ():
            value = getattr(item, "value", None)
            if isinstance(value, dict) and value.get("kind") == CONFIRMATION_KIND:
                return value
    return None


def pending_public_payload(
    pending: dict[str, Any],
    *,
    thread_id: str,
    request_id: str,
    expires_at: str,
) -> dict[str, Any]:
    """把挂起信息投影成 SSE `confirm` 事件的安全载荷。

    🔴 MCP-02：现在**会**下发参数，但只下发 `mcp_tools` 里已经脱敏过的
       `arguments_preview`（敏感值已被替换成占位），因此：
         * 用户能看清自己批准的是哪个工具、哪些参数、参数值是什么；
         * 密钥不会因为展示而泄露；
         * 一致性仍由 `arguments_hash` 保证 —— 摘要对**原始参数**计算，
           确认接口校验的也是它；恢复执行用的是 checkpoint 里同一个闭包的
           原始参数，前端改不了"要执行什么"。
       旧实现只给摘要不给参数，用户是在看不到参数的情况下批准的。
    """
    preview = pending.get("arguments_preview")
    return {
        "request_id": request_id,
        "thread_id": thread_id,
        "tool_name": str(pending.get("qualified_name") or pending.get("tool") or ""),
        "server": str(pending.get("server") or ""),
        "arguments_hash": str(pending.get("arguments_hash") or ""),
        # 脱敏后的参数预览；缺失时给空对象，前端据此决定是否展示参数区
        "arguments": preview if isinstance(preview, dict) else {},
        "reason": str(pending.get("reason") or ""),
        "expires_at": expires_at,
        "confirmation_required": True,
    }
