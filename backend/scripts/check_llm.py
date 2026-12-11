"""
Day 4 / Task 7 验证脚本：ChatOpenAI + 三种消息类型。

运行：
    cd backend
    ..\.venv\Scripts\python.exe -m scripts.check_llm
"""

import asyncio

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.core.llm import get_llm


def part1_basic_invoke() -> None:
    """知识点 1：最简 invoke + 返回 AIMessage。"""

    # 获取模型客户端
    llm = get_llm()

    # 同步调用大模型
    msg = llm.invoke("用一句话解释什么是 RAG")

    print("【1】最简调用")
    print("    类型 :", type(msg).__name__)
    print("    内容 :", msg.content)
    print("    token:", msg.usage_metadata)
    print()


def part2_messages() -> None:
    """知识点 2：三种消息类型 —— System / Human / AI。"""

    llm = get_llm()

    messages = [
        SystemMessage(
            content="你是一个只回答古文的助手，所有回答必须用文言文。"
        ),
        HumanMessage(
            content="今天天气怎么样？"
        ),
    ]

    msg = llm.invoke(messages)

    print("【2】三种消息（System 约束生效）")
    print("    回复 :", msg.content)
    print()


def part3_history() -> None:
    """知识点 3：多轮对话 —— 手动拼接历史消息。"""

    llm = get_llm()

    messages = [
        SystemMessage(
            content="你是一个简洁的助手，回答不超过 20 字。"
        ),
        HumanMessage(
            content="我叫小明。"
        ),
        AIMessage(
            content="你好，小明。"
        ),
        HumanMessage(
            content="我叫什么？"
        ),
    ]

    msg = llm.invoke(messages)

    print("【3】多轮对话（手动拼接历史）")
    print("    回复 :", msg.content)
    print()


async def part4_async() -> None:
    """知识点 4：异步调用 ainvoke。"""

    llm = get_llm()

    # 异步等待模型响应
    msg = await llm.ainvoke("用一个词形容 FastAPI")

    print("【4】异步 ainvoke")
    print("    回复 :", msg.content)
    print()


def part5_stream() -> None:
    """知识点 5：流式调用 stream —— SSE 的基础。"""

    llm = get_llm()

    print("【5】流式输出")
    print("    ", end="", flush=True)

    for chunk in llm.stream("数三个数，只输出数字，用逗号分隔"):
        print(chunk.content, end="", flush=True)

    print("\n")


def main() -> None:
    """按顺序执行五项测试。"""

    part1_basic_invoke()

    part2_messages()

    part3_history()

    # 只在需要运行异步测试时创建事件循环。
    asyncio.run(part4_async())

    part5_stream()


if __name__ == "__main__":
    main()