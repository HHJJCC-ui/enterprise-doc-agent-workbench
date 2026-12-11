"""Agent 图：建图、条件边、compile。

拓扑：
    START → retrieve ─┬─(route=generate)→ generate → END
                      └─(route=refuse)  → refuse   → END
"""
from langgraph.graph import START, END, StateGraph
from langgraph.prebuilt import ToolNode
from app.db.checkpointer import checkpointer_ctx as _checkpointer_ctx, get_db_url

from app.agent.state import AgentState
from app.agent.nodes import (
    after_tools,
    generate_node,
    knowledge_refuse_node,
    make_agent_node,
    refuse_node,
    retrieve_node,
    service_error_node,
    should_continue,
)
from app.agent.messages import build_initial_messages
from app.agent.tools import TOOL_ERROR_MESSAGE, build_readonly_tools

# 条件边的「分支名 -> 目标节点名」映射。
# 名字相同是刻意的：分支名表达语义，节点名表达动作，两者一致时最易读。
_ROUTES = {
    "generate": "generate",
    "refuse": "refuse",
}


# 读取路由结果
def _route(state: AgentState) -> str:
    """
    条件边：只读 state["route"]，不做任何判断、不产生副作用。
    缺字段时兜底 "refuse" —— 宁可拒答，也不要拿空上下文去调 LLM。
    """
    return state.get("route", "refuse")


# 构建并编译图
def build_graph():
    """
    构建并编译图。
    每次调用都返回新图。本 Task 不接 checkpointer，共享实例其实安全，
    但保持「按需 build」的习惯，将来接 checkpointer 时不会踩到状态串味的坑。
    """
    # 创建工作图
    graph = StateGraph(AgentState)
    # 添加节点
    graph.add_node("retrieve", retrieve_node)
    graph.add_node("generate", generate_node)
    graph.add_node("refuse", refuse_node)

    # 添加普通边
    graph.add_edge(START, "retrieve")
    # 添加条件边
    graph.add_conditional_edges("retrieve", _route, _ROUTES)
    # 添加结束边
    graph.add_edge("generate", END)
    graph.add_edge("refuse", END)

    # 编译图
    return graph.compile()


# ==================== Task 17：ReAct 循环图 ====================

# 硬兜底。软上限 4 轮工具 → 最多 1 + 4*2 + 1 = 10 步，12 留余量。
RECURSION_LIMIT = 12

# 构建ReAct循环图
def build_react_graph(user_id: int, checkpointer=None, extra_tools=()):
    """构建 ReAct 循环图。
        user_id 从参数进，不从 state 读 —— state 由调用方填，不可信。
        与 build_graph() 并存：旧图是确定性链路，12.6 基线和 Task 13 测试都绑在它身上。

        extra_tools：内置只读工具之外的额外工具（当前是 MCP 工具）。
        默认空元组 —— 不传时行为与改造前**逐字节相同**。
        """
    # 获取工具：内置只读工具 + 外部注册的工具（MCP）
    tools = [*build_readonly_tools(user_id), *extra_tools]

    # 创建工作图
    graph = StateGraph(AgentState)
    # 添加agent节点
    graph.add_node("agent", make_agent_node(tools))
    # 添加工具节点
    graph.add_node("tools", ToolNode(tools, handle_tool_errors=TOOL_ERROR_MESSAGE))
    # 工具返回系统异常时的终止节点：不调 LLM，直接返回服务不可用话术
    graph.add_node("service_error", service_error_node)
    # 🔴 RAG-02：知识库检索完成但没有可用证据时的确定性拒答节点（不调 LLM）
    graph.add_node("knowledge_refuse", knowledge_refuse_node)
    # 添加普通边
    graph.add_edge(START, "agent")
    # 添加条件边
    graph.add_conditional_edges("agent", should_continue, {"tools": "tools", END: END})
    # tools 之后先判定系统异常 / 知识库无证据，再决定回 agent 还是终止
    graph.add_conditional_edges(
        "tools", after_tools,
        {
            "agent": "agent",
            "service_error": "service_error",
            "knowledge_refuse": "knowledge_refuse",
        },
    )
    graph.add_edge("service_error", END)
    graph.add_edge("knowledge_refuse", END)
    # 编译图
    return graph.compile(checkpointer=checkpointer).with_config({"recursion_limit": RECURSION_LIMIT})


# 便捷函数：直接返回编译好的图
async def run_react_agent(
    question: str,
    user_id: int,
    thread_id: str,
    request_id: str | None = None,
    skill_name: str | None = None,
) -> dict:
    """
    带记忆的入口。
    thread_id 必须由认证层按 "u{user_id}:{会话id}" 生成并校验前缀，
    否则 A 用户传 B 的 thread_id 就能读到别人的历史。
    request_id 由 T5 路由层从 Idempotency-Key 传入；为 None 时退化为
    随机 id，保持 T4 之前的行为（本 Task 不改变线上行为）。
    """
    #thread_id 的前缀
    prefix = f"u{user_id}:"
    #校验 thread_id 前缀
    if not thread_id.startswith(prefix):
        raise ValueError(f"thread_id 必须以 {prefix} 开头")

    # 本轮上下文：选中的 Skill + MCP 工具（任何失败都降级为空，不影响主流程）
    from app.agent.turn_context import prepare_turn

    skill_block, mcp_tools = await prepare_turn(skill_name, user_id=user_id)

    #开启数据库连接上下文
    async with _checkpointer_ctx() as checkpointer:
        #构建ReAct循环图
        graph = build_react_graph(user_id, checkpointer=checkpointer, extra_tools=mcp_tools)
        #异步调用图
        return await graph.ainvoke(
            {
                "messages": build_initial_messages(question,request_id),
                # 每轮重置，否则第 5 轮起不再绑工具（实测）
                "tool_rounds": 0,
                # 每轮重置，避免上一轮的服务异常污染本轮状态
                "service_error": False,
                # 本轮选中的 Skill 上下文（不写回 checkpoint）
                "skill_block": skill_block,
            },
            {"configurable": {"thread_id": thread_id}}
        )