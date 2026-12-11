"""normalizers 单元测试。

被测：app/rag/normalizers.py 的 normalize_text / normalize_documents
依据：函数实现（6 步清洗）与 docs 里记录的已知副作用（NFKC 折全角标点）。
不依赖任何外部服务。
"""
from langchain_core.documents import Document

from app.rag.normalizers import normalize_documents, normalize_text


# ---------- 正常路径：不该改的内容必须原样保留 ----------

def test_plain_chinese_unchanged() -> None:
    text = "切块是 RAG 里最容易做错的一步。"
    assert normalize_text(text) == text


def test_numbers_and_ascii_unchanged() -> None:
    text = "chunk_size=500, chunk_overlap=150"
    assert normalize_text(text) == text


def test_single_newline_preserved() -> None:
    # 单个换行是行分隔，必须保留
    assert normalize_text("第一行\n第二行") == "第一行\n第二行"


def test_one_blank_line_preserved() -> None:
    # 两个换行 = 一个空行 = Markdown 段落分隔，必须保留
    assert normalize_text("第一段\n\n第二段") == "第一段\n\n第二段"


def test_tab_preserved() -> None:
    # 控制字符清洗明确保留 \t（代码缩进要用）
    assert normalize_text("a\tb") == "a\tb"


# ---------- 空输入 ----------

def test_empty_string_returns_empty() -> None:
    assert normalize_text("") == ""


def test_whitespace_only_becomes_empty() -> None:
    assert normalize_text("   \n\t  ") == ""


# ---------- 换行统一 ----------

def test_crlf_normalized_to_lf() -> None:
    assert normalize_text("a\r\nb") == "a\nb"


def test_lone_cr_normalized_to_lf() -> None:
    assert normalize_text("a\rb") == "a\nb"


def test_many_newlines_collapsed_to_one_blank_line() -> None:
    # \n{3,} -> \n\n（保留一个空行）
    assert normalize_text("a\n\n\n\n\nb") == "a\n\nb"


# ---------- 不可见字符 ----------

def test_bom_removed() -> None:
    # "\ufeff".strip() 不会去掉它，必须靠显式清洗
    assert normalize_text("\ufeff正文") == "正文"


def test_zero_width_chars_removed() -> None:
    assert normalize_text("正\u200b文\u200d") == "正文"


# ---------- NFKC 及其已知副作用 ----------

def test_nfkc_fixes_cjk_compat_ideograph() -> None:
    # PDF 抽取常见：U+2F00（康熙部首「一」）-> U+4E00（正常「一」）
    assert normalize_text("\u2f00级标题") == "一级标题"


def test_nfkc_folds_fullwidth_comma_to_halfwidth() -> None:
    # 已知副作用：全角逗号被折成半角 —— 所以 splitters 的分隔符表要含两种形式
    assert normalize_text("a，b") == "a,b"


def test_ideographic_full_stop_not_folded() -> None:
    # 「。」U+3002 不是兼容字符，NFKC 不动它
    assert normalize_text("a。b") == "a。b"


def test_ideographic_comma_not_folded() -> None:
    # 「、」U+3001 同理
    assert normalize_text("a、b") == "a、b"


# ---------- 首尾空白 ----------

def test_leading_trailing_whitespace_stripped() -> None:
    assert normalize_text("  \n  正文  \n  ") == "正文"


# ---------- normalize_documents ----------

def test_documents_metadata_preserved() -> None:
    docs = [Document(page_content=" 正文 ", metadata={"source": "a.md", "page": 1})]
    out = normalize_documents(docs)
    assert len(out) == 1
    assert out[0].page_content == "正文"
    assert out[0].metadata == {"source": "a.md", "page": 1}


def test_documents_empty_content_dropped() -> None:
    docs = [
        Document(page_content="有效", metadata={"source": "a.md"}),
        Document(page_content="   ", metadata={"source": "b.md"}),
    ]
    out = normalize_documents(docs)
    assert len(out) == 1
    assert out[0].metadata["source"] == "a.md"


def test_documents_returns_new_objects() -> None:
    original = Document(page_content=" 正文 ", metadata={"source": "a.md"})
    out = normalize_documents([original])
    assert out[0] is not original
    # metadata 是浅拷贝：不是同一个 dict 对象
    assert out[0].metadata is not original.metadata
    # 原对象未被就地修改
    assert original.page_content == " 正文 "


def test_empty_document_list_returns_empty() -> None:
    assert normalize_documents([]) == []
