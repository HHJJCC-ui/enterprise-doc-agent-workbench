"""
Day 4 / Task 9 验证脚本：LangChain Output Parser。

验证内容：
    1. StrOutputParser：AIMessage -> str
    2. JsonOutputParser：不提供 Pydantic Schema
    3. JsonOutputParser：提供 DocAnalysis Schema
    4. PydanticOutputParser：返回 DocAnalysis 对象
    5. with_structured_output：DeepSeek JSON 模式
    6. Pydantic 数据校验失败演示

运行：
    cd backend
    <venv>/Scripts/python.exe -m scripts.check_parser

说明：
    前五项会调用真实模型。
    第六项只执行本地 Pydantic 校验。
"""

import json
import traceback
from typing import Callable

from pydantic import ValidationError

from langchain_core.output_parsers import (
    JsonOutputParser,
    PydanticOutputParser,
    StrOutputParser,
)
from langchain_core.prompts import ChatPromptTemplate

from app.core.llm import get_llm
from app.schemas.analysis import DocAnalysis

# ============================================================
# 公共测试数据
# ============================================================

TEXT = """
文档标题：FastAPI 项目开发规范

本项目使用 Python 开发后端服务，并使用 FastAPI 提供 HTTP API。

接口采用异步方式处理请求，以提高服务的并发处理能力。

项目将应用配置集中管理，避免在不同业务模块中重复读取环境变量。

开发过程中需要执行语法检查、接口验证和必要的自动化测试。
"""


# 知识点 1：StrOutputParser

def part1_str_parser() -> None:
    """
    验证 StrOutputParser。

    目标：
        将模型返回的 AIMessage 转换为字符串。
    """

    print("=" * 70)
    print("【1】StrOutputParser：提取文本")
    print("=" * 70)

    llm = get_llm()

    parser = StrOutputParser()  # 创建 StrOutputParser 实例

    # 将模型和字符串解析器组合起来。
    chain = llm | parser

    # 调用链，直接得到文本。
    result = chain.invoke(
        "用一句话介绍 FastAPI。"
    )

    print("返回类型：", type(result).__name__)
    print("是否为 str：", isinstance(result, str))
    print("模型回答：", result)

    assert isinstance(result, str), (
        "StrOutputParser 的输出不是字符串"
    )

    print("测试结果：PASS")
    print()


# 知识点 2：JsonOutputParser，不提供 Schema

def part2_json_parser_without_schema() -> None:
    """
    验证不带 Pydantic Schema 的 JsonOutputParser。

    目标：
        观察模型能否返回 JSON，以及没有固定 Schema 时
        输出字段可能由模型自行决定。
    """

    print("=" * 70)
    print("【2】JsonOutputParser：不提供 Schema")
    print("=" * 70)

    llm = get_llm()

    parser = JsonOutputParser()  # 创建 JsonOutputParser 实例

    # 创建提示词
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个文档分析助手。"
                "请分析文档并返回合法的 JSON 对象。"
                "必须使用 JSON 格式，不要输出 Markdown 代码块。"
                "字段可以根据文档内容自行决定。"
                "JSON 格式示例：{{\"field\": \"value\"}}。"
                "\n格式说明：\n{format_instructions}",
            ),
            (
                "human",
                "请分析以下文档：\n{text}",
            ),
        ]
    )

    # 先生成提示词再调用LLM
    chain = prompt | llm | parser

    # 一次调用即可完成模板填充和模型调用。
    result = chain.invoke(
        {
            "text": TEXT,
            "format_instructions": parser.get_format_instructions(),
        }
    )

    print("返回类型：", type(result).__name__)
    print("是否为 dict：", isinstance(result, dict))
    print("解析结果：")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    # 校验 JSON 格式
    assert isinstance(result, dict), (
        "JsonOutputParser 的输出不是字典"
    )
    print("实际字段：", list(result.keys()))
    print("测试结果：PASS")
    print()


# 知识点 3：JsonOutputParser，提供 Schema

def part3_json_parser_with_schema() -> None:
    """
    验证带 DocAnalysis Schema 的 JsonOutputParser。

    目标：
        通过 Pydantic 模型生成格式说明，
        让模型尽量按照指定字段返回 JSON。
    """

    print("=" * 70)
    print("【3】JsonOutputParser：提供 DocAnalysis Schema")
    print("=" * 70)

    llm = get_llm()

    parser = JsonOutputParser(pydantic_object=DocAnalysis)  # 创建 JsonOutputParser 实例

    # 创建提示词
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个专业的文档分析助手。"
                "请根据指定格式分析文档，并返回合法 JSON。"
                "不要输出 Markdown 代码块或额外解释。"
                "\n格式说明：\n{format_instructions}",
            ),
            (
                "human",
                "请分析以下文档：\n{text}",
            ),
        ]
    )

    # 先生成提示词再调用LLM
    chain = prompt | llm | parser

    result = chain.invoke(
        {
            "text": TEXT,
            "format_instructions": parser.get_format_instructions(),
        }
    )

    print("返回类型：", type(result).__name__)
    print("是否为 dict：", isinstance(result, dict))
    print("解析结果：")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    assert isinstance(result, dict), (
        "JsonOutputParser 的输出不是字典"
    )

    # 检查模型实际返回了哪些字段。
    required_keys = {
        "title",
        "keywords",
        "category",
        "summary",
        "score",
    }

    missing_keys = required_keys - result.keys()

    if missing_keys:
        print("缺失字段：", sorted(missing_keys))
        print("字段检查：需要进一步检查模型输出")
    else:
        print("字段检查：全部必需字段均已返回")

    # 这里不直接把结果称为已经过 Pydantic 校验。
    # JsonOutputParser 返回的是字典。
    print("实际字段：", list(result.keys()))
    print("测试结果：PASS（JSON 解析成功）")
    print()


# 知识点 4：PydanticOutputParser

def part4_pydantic_parser() -> None:
    """
    验证 PydanticOutputParser。

    目标：
        将模型返回的 JSON 转换为 DocAnalysis 对象，
        并执行 Pydantic 字段校验。
    """

    print("=" * 70)
    print("【4】PydanticOutputParser：解析并校验")
    print("=" * 70)

    llm = get_llm()

    parser = PydanticOutputParser(pydantic_object=DocAnalysis)  # 创建 PydanticOutputParser 实例

    # 创建提示词
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个专业的文档分析助手。"
                "请根据指定结构分析文档，并返回合法 JSON。"
                "不要输出 Markdown 代码块或额外解释。"
                "\n格式说明：\n{format_instructions}",
            ),
            (
                "human",
                "请分析以下文档：\n{text}",
            ),
        ]
    )

    chain = prompt | llm | parser

    result = chain.invoke(
        {
            "text": TEXT,
            "format_instructions": parser.get_format_instructions(),
        }
    )

    print("返回类型：", type(result).__name__)

    assert isinstance(result, DocAnalysis), (
        f"预期得到 DocAnalysis，实际得到 {type(result).__name__}"
    )

    print("title    :", result.title)
    print("keywords :", result.keywords)
    print("category :", result.category)
    print("summary  :", result.summary)
    print("score    :", result.score)

    # 展示 Pydantic 对象转换为字典的方式。
    result_dict = result.model_dump()

    print("\nmodel_dump()：")
    print(json.dumps(result_dict, ensure_ascii=False, indent=2))

    print("测试结果：PASS")
    print()


# 知识点 5：with_structured_output(method="json_mode")

def part5_structured_output() -> None:
    """
    验证 DeepSeek JSON 模式的结构化输出。

    重要：
        当前项目的实测结果表明，使用 method="json_mode"。
        默认方式和 function_calling 在当前环境中失败，
        因此这里不使用它们。
    """

    print("=" * 70)
    print("【5】with_structured_output：DeepSeek JSON 模式")
    print("=" * 70)

    llm = get_llm()

    # 将 Pydantic Schema 转为 JSON 文本，
    # 显式放入提示词，告诉模型应该返回什么结构。

    schema_json = json.dumps(
        DocAnalysis.model_json_schema(),
        ensure_ascii=False,
        indent=2,
    )

    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "你是一个专业的文档分析助手。"
                "请分析用户提供的文档，并返回一个合法 JSON 对象。"
                "输出必须使用 JSON 格式，不要输出 Markdown 代码块。"
                "所有必需字段都必须提供，字段类型和取值必须符合给定结构。"
                "\n目标 JSON Schema：\n{schema}"
                "\n输出结构示例："
                "{{"
                "\"title\": \"FastAPI 项目开发规范\","
                "\"keywords\": [\"Python\", \"FastAPI\", \"异步\"],"
                "\"category\": \"技术\","
                "\"summary\": \"介绍 FastAPI 后端开发规范。\","
                "\"score\": 8"
                "}}",
            ),
            (
                "human",
                "请分析以下文档：\n{text}",
            ),
        ]
    )

    # 当前 DeepSeek 环境使用 json_mode。
    schema_llm = llm.with_structured_output(
        DocAnalysis,
        method="json_mode")

    chain = prompt | schema_llm

    result = chain.invoke(
        {
            "text": TEXT,
            "schema": schema_json,
        }
    )
    print("返回类型：", type(result).__name__)

    assert isinstance(result, DocAnalysis), (
        f"预期得到 DocAnalysis，实际得到 {type(result).__name__}"
    )

    print("title    :", result.title)
    print("keywords :", result.keywords)
    print("category :", result.category)
    print("summary  :", result.summary)
    print("score    :", result.score)

    print("\nmodel_dump()：")
    print(
        json.dumps(
            result.model_dump(),
            ensure_ascii=False,
            indent=2,
        )
    )

    print("测试结果：PASS")
    print()


# 知识点 6：Pydantic 校验失败演示
def part6_validation_error() -> None:
    """
    验证 Pydantic 是否会拒绝 score 超出 1-10 的数据。

    本测试直接在本地构造非法数据，不调用大模型。

    这样可以确定测试的是 Pydantic 校验机制，
    而不是模型是否听从提示词。
    """

    print("=" * 70)
    print("【6】Pydantic 校验失败演示")
    print("=" * 70)

    invalid_data = {
        "title": "测试文档",
        "keywords": [
            "Python",
            "FastAPI",
            "后端",
        ],
        "category": "技术",
        "summary": "这是一个用于测试数据校验的文档。",
        "score": 99,
    }

    print("待校验的 score：", invalid_data["score"])
    print("合法范围：1-10")
    print()

    try:
        DocAnalysis.model_validate(invalid_data)

    except ValidationError as exc:
        print("Pydantic 已成功拦截非法数据。")
        print("异常类型：", type(exc).__name__)
        print("错误详情：")
        print(exc)

        print("\n测试结果：PASS")

    else:
        # 如果没有触发校验错误，测试就应该失败。
        raise AssertionError(
            "预期 score=99 触发 ValidationError，"
            "但 Pydantic 没有拒绝这份数据。"
        )

    print()


# ============================================================
# 单项测试执行器
# ============================================================

def run_test(
        name: str,
        test_func: Callable[[], None],
) -> bool:
    """
    执行一项测试。

    某项测试失败时，打印异常并继续测试剩余项目，
    最后统一给出总结果。
    """

    try:
        test_func()
        return True

    except Exception as exc:
        print("=" * 70)
        print(f"【失败】{name}")
        print("异常类型：", type(exc).__name__)
        print("异常详情：", exc)
        print("=" * 70)

        traceback.print_exc()

        return False


# ============================================================
# 主入口
# ============================================================

def main() -> None:
    """按顺序执行六项验证。"""

    tests = [
        ("StrOutputParser", part1_str_parser),
        ("JsonOutputParser（无 Schema）", part2_json_parser_without_schema),
        ("JsonOutputParser（带 Schema）", part3_json_parser_with_schema),
        ("PydanticOutputParser", part4_pydantic_parser),
        ("with_structured_output（json_mode）", part5_structured_output),
        ("Pydantic 校验失败", part6_validation_error),
    ]

    results: list[tuple[str, bool]] = []

    for name, test_func in tests:
        passed = run_test(name, test_func)
        results.append((name, passed))

    print("\n" + "=" * 70)
    print("Task 9 测试汇总")
    print("=" * 70)

    for name, passed in results:
        status = "PASS" if passed else "FAIL"
        print(f"{status:4} | {name}")

    failed_count = sum(
        1 for _, passed in results if not passed
    )

    print("-" * 70)
    print(f"总计：{len(results)} 项")
    print(f"通过：{len(results) - failed_count} 项")
    print(f"失败：{failed_count} 项")

    if failed_count:
        raise SystemExit(1)

    print("\nTask 9 全部测试通过。")


if __name__ == "__main__":
    main()
