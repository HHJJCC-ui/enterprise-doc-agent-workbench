"""从 ReAct 图的 state / SSE 节点事件里提取对外回答契约（。

SSE 与非流式接口共用这里，避免两边各写一套解析后逐渐漂移。
"""

import json
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


# 解析检索工具调用结果
def parse_tool_payload(raw: str) -> dict:
    """解析 search_documents 的返回 JSON；坏数据不能打断整条流。"""
    try:
        # 尝试解析 JSON 字符串
        body = json.loads(raw)
    except (TypeError, ValueError):
        return {
            "count": 0, "filenames": [], "sources": []
        }
    # 提取result字段
    results = body.get("results") or []
    # 返回解析后的结果
    return {
        # 工具在异常路径可能返回 count=None；`or 0` 比默认值参数更稳
        "count": int(body.get("count") or 0),
        "filenames": [result.get("filename", "") for result in results if result.get("filename")],
        "sources": results,
    }


def parse_tool_status(raw: str) -> dict:
    """解析工具状态：ok / status / error_kind / error_code / message。

    与 parse_tool_payload 分开，保持原有 count/filenames/sources 契约不变。
    坏数据不能当成「正常空结果」—— 返回 status=error + malformed_tool_payload。
    """
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "status": "error",
            "error_kind": "malformed_tool_payload",
            "error_code": "malformed_tool_payload",
            "message": "工具返回格式异常",
        }
    if not isinstance(body, dict):
        return {
            "ok": False,
            "status": "error",
            "error_kind": "malformed_tool_payload",
            "error_code": "malformed_tool_payload",
            "message": "工具返回格式异常",
        }

    ok = body.get("ok") is not False
    status = str(body.get("status") or ("success" if ok else "error"))
    error_kind = body.get("error_kind")
    if error_kind is None and not ok:
        # 兼容旧版错误载荷（只有 ok=false + error），按系统异常处理，
        # 避免「旧格式错误」被当成 no_docs 或让模型自行解释。
        error_kind = "system_error"
    message = body.get("error") or body.get("message") or ""
    return {
        "ok": ok,
        "status": status,
        "error_kind": error_kind,
        "error_code": body.get("error_code"),
        "message": str(message)[:300],
    }


# 从一条文档来源数据中提取 4 个关键字段，组合成一个元组（tuple），作为这条来源的判重标识 key
def _source_key(item: dict) -> tuple:
    # 工具没有返回 source / start_index，只能用这四项组合判重
    return (
        item.get("filename"),
        item.get("page"),
        item.get("section"),
        item.get("preview"),
    )


# 只负责对来源数据去重，不负责解析消息
def dedupe_sources(item: list[dict]) -> list[dict]:
    """去除重复的文档来源数据，保留第一个出现的。"""
    # 初始化输出列表和已见集合
    out, seen = [], set()
    # 遍历输入列表
    for it in item:
        # 如果it不为字典，跳过
        if not isinstance(it, dict):
            continue
        # 提取 key 并判断是否已见
        key = _source_key(it)
        if key in seen:
            continue
        # 如果key不在seen中，添加到seen中
        seen.add(key)
        # 将it添加到输出列表
        out.append(it)

    # 返回去重后的列表
    return out


# 从消息列表中筛选本轮 ToolMessage，解析其中的文档来源，再统一去重
def collect_sources(messages: list) -> list[dict]:
    """
    只取本轮来源：最后一条 HumanMessage 之后的 ToolMessage，并去重。
    多轮记忆下 state.messages 含全部历史，遍历全部会把上一轮来源算进来。
    SystemMessage(id="system") 每轮被替换，不能当边界。
    """
    # 定义一个初始化索引
    last_human = -1
    # 提取出当前轮对话中，最后一条 HumanMessage 消息的索引
    for i, msg in enumerate(messages):
        # 如果是 HumanMessage，更新 last_human 索引
        if isinstance(msg, HumanMessage):
            last_human = i

    # 取出本轮来源：最后一条 HumanMessage 之后的 ToolMessage和AIMessage
    current = messages[last_human + 1:] if last_human >= 0 else messages

    # 定义一个空列表，用于存储本轮来源的文档检索数据
    raw: list[dict] = []
    # 遍历本轮来源的消息
    for msg in current:
        if isinstance(msg, ToolMessage):
            raw.extend(parse_tool_payload(msg.content or "")["sources"])
    # 对本轮来源的文档检索数据进行去重
    return dedupe_sources(raw)


# 返回大模型回答
def extract_answer(messages: list) -> str:
    """最后一条无 tool_calls 的 AIMessage 即本轮答案。"""

    # 将列表反过来遍历
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            if msg.content:
                return str(msg.content)
    return ""


# 返会大模型名称
def extract_model(messages: list) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            name = (getattr(msg, "response_metadata", None) or {}).get("model_name")
            if name:
                return str(name)
    return ""


