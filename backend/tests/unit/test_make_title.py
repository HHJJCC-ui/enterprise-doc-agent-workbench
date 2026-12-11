"""upload_service._make_title 单元测试。

覆盖：正常文件名、空值兜底、路径提取、长度截断。
不依赖数据库与文件系统（纯字符串处理）。
"""
import pytest

from app.services.upload_service import _TITLE_MAX, _make_title


# ---------- 正常路径 ----------

def test_normal_filename_kept() -> None:
    assert _make_title("notes.txt") == "notes.txt"


def test_filename_with_extension_preserved() -> None:
    # 标题含扩展名，前端据此显示格式图标
    assert _make_title("rag-architecture.pdf") == "rag-architecture.pdf"


def test_path_only_basename_kept() -> None:
    assert _make_title("/a/b/c.txt") == "c.txt"


def test_windows_path_basename_kept() -> None:
    assert _make_title(r"D:/docs/report.docx") == "report.docx"


def test_surrounding_whitespace_stripped() -> None:
    assert _make_title("  notes.txt  ") == "notes.txt"


def test_trailing_slash_name_is_last_segment() -> None:
    # Path("/path/to/").name == "to" —— 不是空值，不该兜底
    assert _make_title("/path/to/") == "to"


# ---------- 空值兜底 ----------

@pytest.mark.parametrize("empty", [None, "", "   ", "/", "."])
def test_empty_filename_falls_back(empty) -> None:
    assert _make_title(empty) == "未命名文档"


def test_fallback_is_not_empty_string() -> None:
    # 回归保护：修复前返回 ""，前端列表会出现一行空白
    assert _make_title(None) != ""


# ---------- 长度契约 ----------

def test_long_filename_truncated() -> None:
    long_name = "x" * (_TITLE_MAX + 50)
    assert len(_make_title(long_name)) == _TITLE_MAX


def test_fallback_respects_length_contract() -> None:
    # 兜底值本身也要走截断，保证"标题长度 <= _TITLE_MAX"这个契约对所有输入成立
    assert len(_make_title(None)) <= _TITLE_MAX
