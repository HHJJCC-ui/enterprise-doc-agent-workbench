"""Agent 图的状态定义。

职责边界：
    只描述「图上流动什么数据」，不含任何逻辑。
    节点负责写；条件边只读 route。
"""
from typing import Annotated, TypedDict
from langgraph.graph.message import add_messages
from app.schemas.rag import SourceItem

class AgentState(TypedDict, total=False):
    """单轮 Agent 问答的状态。

    total=False 的意义：
        每个节点只返回「自己要更新的字段」，其余字段由 LangGraph 沿用上一轮的值。
        若为 total=True，retrieve_node 就必须连 answer/model 一起返回（那时还没有），
        类型检查会直接报错。

    字段按「谁写」分组，避免读代码时猜来猜去。
    """

    # ---- 输入：由调用方 invoke 时注入 ----
    question: str  # 用户问题
    user_id: int  # 检索过滤用；来自认证层，绝不来自请求体
    k: int  # 返回条数；缺省由节点兜底为 5

    # ---- retrieve_node 写 ----
    context: str  # format_docs() 拼好的上下文
    sources: list[SourceItem]  # 结构化来源，供接口返回
    route: str  # "generate" | "refuse"；条件边只读这个
    error: str  # 失败摘要；只进日志，不进响应

    # ---- generate_node / refuse_node 写 ----
    answer: str  # 最终答案；拒答时是固定话术
    model: str  # 实际模型名；拒答时为空串

    # ---- 全局状态 ----
    messages: Annotated[list, add_messages]  # 完整对话；节点只追加，不覆盖
    tool_rounds: int  # 已发起的工具轮次；软上限用
    service_error: bool  # 本轮工具是否发生系统异常；service_error 节点写

    # ---- 调用方注入：本轮选中的 Skill 上下文 ----
    # 🔴 只用于**构造本次 LLM 调用的消息列表**，不会被写回 checkpoint。
    #    写成 SystemMessage 会把它抬成"系统指令"（Skill 文件是用户内容，不可信）；
    #    写进 HumanMessage 会被 /conversations/{id}/messages 回放出来。
    skill_block: str
