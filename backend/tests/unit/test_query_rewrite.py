"""query_rewrite 解析层单元测试。

被测：app/rag/query_rewrite.py 的 _normalize / _parse
只测纯解析函数，**不调用真实 LLM**（rewrite_query 内部依赖 get_llm，不在本文件测试）。

实现要点（据此写断言）：
  seen 初始含 _normalize(question)  -> 原问题会被过滤
  行首编号/项目符号由 _LEADING_MARK 去掉
  strip('"') / strip("'") 去掉首尾引号
  按 _normalize 判重，达到 max_queries 即停
"""
import pytest

from app.rag.query_rewrite import _normalize, _parse


# ---------- _normalize ----------

def test_normalize_strips_all_whitespace_and_lowercases() -> None:
    assert _normalize("  Hello  World ") == "helloworld"


def test_normalize_handles_chinese() -> None:
    assert _normalize("向量 数据库") == "向量数据库"


# ---------- 正常解析 ----------

def test_parse_plain_lines() -> None:
    raw = "查询一\n查询二"
    assert _parse(raw, "原问题", 2) == ["查询一", "查询二"]


def test_parse_strips_numbering() -> None:
    raw = "1. 查询一\n2、查询二\n3) 查询三"
    assert _parse(raw, "原问题", 3) == ["查询一", "查询二", "查询三"]


def test_parse_strips_bullets() -> None:
    raw = "- 查询一\n* 查询二\n• 查询三"
    assert _parse(raw, "原问题", 3) == ["查询一", "查询二", "查询三"]


def test_parse_strips_quotes() -> None:
    raw = '"查询一"\n\'查询二\''
    assert _parse(raw, "原问题", 2) == ["查询一", "查询二"]


def test_parse_skips_blank_lines() -> None:
    raw = "\n\n查询一\n\n\n查询二\n\n"
    assert _parse(raw, "原问题", 5) == ["查询一", "查询二"]


# ---------- 空 / 异常输入 ----------

def test_parse_empty_string() -> None:
    assert _parse("", "原问题", 2) == []


def test_parse_none_like_raw() -> None:
    # 实现里写的是 (raw or "").splitlines()，None 走空分支
    assert _parse(None, "原问题", 2) == []          # type: ignore[arg-type]


def test_parse_whitespace_only() -> None:
    assert _parse("   \n\t\n  ", "原问题", 2) == []


def test_parse_garbage_lines_all_filtered() -> None:
    # 只有编号/符号、没有实际文本的行
    assert _parse("1.\n2.\n-\n*\n", "原问题", 3) == []


# ---------- 去重 ----------

def test_parse_deduplicates_identical_lines() -> None:
    raw = "查询一\n查询一\n查询一"
    assert _parse(raw, "原问题", 3) == ["查询一"]


def test_parse_deduplicates_ignoring_whitespace_and_case() -> None:
    raw = "Query One\nquery one\nquery  one"
    assert _parse(raw, "原问题", 3) == ["Query One"]


def test_parse_filters_out_original_question() -> None:
    # 模型有时会把原问题也写一遍 —— 必须过滤
    raw = "原问题\n查询一"
    assert _parse(raw, "原问题", 2) == ["查询一"]


def test_parse_filters_original_question_with_different_spacing() -> None:
    raw = "原 问题\n查询一"
    assert _parse(raw, "原问题", 2) == ["查询一"]


# ---------- max_queries 限制 ----------

def test_parse_respects_max_queries() -> None:
    raw = "一\n二\n三\n四"
    assert _parse(raw, "原问题", 2) == ["一", "二"]


def test_parse_max_queries_one() -> None:
    raw = "一\n二\n三"
    assert _parse(raw, "原问题", 1) == ["一"]


def test_parse_max_queries_zero_is_known_edge() -> None:
    """已知边界：max_queries=0 时 _parse 会先 append 一条再 break。

    这是实现瑕疵（判断在 append 之后），但**正常调用路径不可达**：
    rewrite_query() 开头有 `if max_queries <= 0: return []` 前置拦截
    （12.3 验收记录 V3 已记录该分支为死代码）。

    本测试如实记录当前行为，不为了让测试变绿去改实现 ——
    改 _parse 的语义超出 Task 14 范围。
    """
    assert _parse("一\n二", "原问题", 0) == ["一"]


# ---------- 组合场景 ----------

def test_parse_mixed_formatting() -> None:
    raw = '1. "查询一"\n\n- 查询二\n原问题\n2) 查询三\n查询一'
    assert _parse(raw, "原问题", 3) == ["查询一", "查询二", "查询三"]
