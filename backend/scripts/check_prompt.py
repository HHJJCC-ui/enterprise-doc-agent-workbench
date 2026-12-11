"""
Day 4 / Task 8 验证脚本：LangChain Prompt 层。

验证内容：
    1. ChatPromptTemplate 和变量填充
    2. 花括号转义
    3. Prompt | LLM 管道链
    4. MessagesPlaceholder 历史消息
    5. QA_PROMPT 基于参考资料的问答

运行：
    cd backend
    <venv>/Scripts/python.exe -m scripts.check_prompt
"""

from langchain_core.messages import HumanMessage, AIMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from app.core.llm import get_llm

from app.prompts.document_prompts import SUMMARY_PROMPT, QA_PROMPT


# 知识点 1：ChatPromptTemplate + 变量填充
def part1_prompt_template():
    """验证模板创建、变量填充，以及 ChatPromptValue 转换为消息列表。"""
    print("=" * 60)
    print("【1】ChatPromptTemplate + 变量填充")
    print("=" * 60)

    # 创建带有三个变量的提示词模板
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个{role},回答风格:{style}"
            ),
            (
                "human",
                "问题：{question}"
            ),
        ]
    )

    # 将具体的值填入模板。
    filled = prompt.invoke(
        {
            "role": "技术文档助手",
            "style": "简明扼要",
            "question": "解释一下什么是向量数据库"
        }
    )

    # invoke() 返回 ChatPromptValue，而不是普通消息列表。
    print("返回对象类型:", type(filled).__name__)

    # 使用to_messages()方法将 ChatPromptValue 转换为消息列表。
    messages = filled.to_messages()

    for message in messages:
        print(
            f"{type(message).__name__} | {message.content}"
        )

    # 顺便验证项目中的文档摘要模板。
    print("\n【1.1】文档摘要模板")

    summary_filled = SUMMARY_PROMPT.invoke(
        {
            "max_points": 3,
            "title": "项目开发规范",
            "content": (
                "项目使用 Python 开发后端。"
                "后端通过 FastAPI 提供 HTTP 接口。"
                "配置统一存放在环境配置模块中。"
            ),
        }
    )
    for message in summary_filled.to_messages():
        print(
            f"{type(message).__name__} | {message.content}"
        )
    print()


# 知识点 2：花括号转义
def part2_escape_braces() -> None:
    """验证 {{ 和 }} 可以表示真正的花括号。"""

    print("=" * 60)
    print("【2】花括号转义")
    print("=" * 60)
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "human",
                '请查看这个 JSON 示例：{{"name": "小明", "age": 18}}',
            ),
        ]
    )

    # 这个模板没有需要填充的变量，因此传入空字典。
    filled = prompt.invoke({})

    for message in filled.to_messages():
        print(message.content)

    print()


# 知识点 3：Prompt | LLM

def part3_pipe_chain() -> None:
    """验证 Prompt 与 LLM 通过管道符组成 Runnable 链，并进行真实调用。"""

    print("=" * 60)
    print("【3】Prompt | LLM 管道链")
    print("=" * 60)

    # 获取 Task 7 中已经建立的统一 LLM 客户端入口。
    llm = get_llm()

    # 创建提示词
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个{role}，回答风格：{style}。",
            ),
            (
                "human",
                "{question}",
            ),
        ]
    )

    # 先生成提示词再调用LLM
    chain = prompt | llm

    # 一次调用即可完成模板填充和模型调用。
    msg = chain.invoke(
        {
            "role": "翻译官",
            "style": "信达雅",
            "question": "把 hello world 翻译成中文",
        }
    )

    print("返回对象类型：", type(msg).__name__)
    print("模型回答：", msg.content)

    print()


# 知识点 4：MessagesPlaceholder

def part4_messages_placeholder() -> None:
    """验证历史消息插入模板，并让模型结合历史回答。"""

    print("=" * 60)
    print("【4】MessagesPlaceholder 历史消息")
    print("=" * 60)

    llm = get_llm()

    # 历史消息占位符
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个简洁的助手。请结合当前对话历史回答问题。",
            ),
            MessagesPlaceholder(variable_name="history"),
            (
                "human",
                "{question}",
            ),
        ]
    )
    # 模拟已经发生的两条历史消息。
    history = [
        HumanMessage(content="我叫小明"),
        AIMessage(content="你好，小明。"),
    ]

    inputs = {
        "history": history,
        "question": "我叫什么？",
    }

    # 先只验证消息的展开结果，不调用模型。
    filled = prompt.invoke(inputs)

    messages = filled.to_messages()

    print("展开后的消息数量：", len(messages))

    for message in messages:
        print(
            f"{type(message).__name__} | {message.content}"
        )

    # 再验证真实模型调用。
    chain = prompt | llm

    msg = chain.invoke(inputs)

    print("\n模型回答：", msg.content)

    print()


# 知识点 5：QA_PROMPT

def part5_qa_prompt() -> None:
    """验证 QA_PROMPT 是否能将参考资料和问题交给模型。"""

    print("=" * 60)
    print("【5】QA_PROMPT：基于参考资料的问答")
    print("=" * 60)

    llm = get_llm()

    # 示例资料中故意不包含公司创始人的信息。
    context = (
        "示例资料：本项目使用 Python 开发后端，"
        "通过 FastAPI 提供 HTTP 接口，"
        "使用 LangChain 组织大模型调用。"
        "开发环境的后端服务默认监听本地 8000 端口。"
    )

    question = "这家公司的创始人是谁？"

    #将QA_PROMPT模板和LLM管道化
    chain = QA_PROMPT | llm

    msg = chain.invoke(
        {
            "context": context,
            "question": question,
        }
    )

    answer = str(msg.content)

    print("参考资料：", context)
    print("用户问题：", question)
    print("模型回答：", answer)

    # 这是启发式检查，不是对模型行为的严格证明。
    refusal_phrases = (
        "根据现有资料无法回答",
        "无法回答",
        "没有提供",
        "未提供",
        "资料中没有",
        "无法确定",
        "无法从",
    )

    if any(phrase in answer for phrase in refusal_phrases):
        print("拒答行为检查：符合预期")
    else:
        print(
            "拒答行为检查：需要人工检查回答，"
            "模型可能没有严格遵循提示词。"
        )

    print()

# 主入口
def main() -> None:
    part1_prompt_template()

    part2_escape_braces()

    part3_pipe_chain()

    part4_messages_placeholder()

    part5_qa_prompt()

    print("=" * 60)
    print("Task 8 验证脚本执行结束")
    print("=" * 60)


if __name__ == "__main__":
    main()
