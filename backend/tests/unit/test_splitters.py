"""splitters 单元测试。

被测：app/rag/splitters.py 的 build_splitter / split_documents
依据：函数实现（按 file_type 分派、Markdown 两段式、补 chunk_index）。
用可预测的短文本构造，不调用 Embedding。
"""
from langchain_core.documents import Document

from app.rag.splitters import build_splitter, split_documents


def _doc(text: str, *, file_type: str = "text", **meta) -> Document:
    return Document(
        page_content=text,
        metadata={"source": "t.txt", "filename": "t.txt", "file_type": file_type, **meta},
    )


# ---------- build_splitter ----------

def test_build_splitter_uses_defaults() -> None:
    s = build_splitter()
    assert s._chunk_size == 500
    assert s._chunk_overlap == 150
    assert s._add_start_index is True


def test_build_splitter_accepts_custom_sizes() -> None:
    s = build_splitter(120, 30)
    assert s._chunk_size == 120
    assert s._chunk_overlap == 30


# ---------- 短文本 ----------

def test_short_text_single_chunk() -> None:
    chunks = split_documents([_doc("很短的一句话。")], chunk_size=500, chunk_overlap=150)
    assert len(chunks) == 1
    assert chunks[0].page_content == "很短的一句话。"
    assert chunks[0].metadata["chunk_index"] == 0


def test_empty_text_produces_no_chunk() -> None:
    # 空正文：LangChain 返回空列表
    assert split_documents([_doc("")], chunk_size=500, chunk_overlap=150) == []


# ---------- 长文本与块边界 ----------

def test_long_text_splits_into_multiple_chunks() -> None:
    text = "这是一个用于测试切块的句子。" * 40        # 14 字 × 40 = 560 字
    chunks = split_documents([_doc(text)], chunk_size=100, chunk_overlap=20)
    assert len(chunks) > 1
    # 每个块都不应超过 chunk_size（递归切分最终会硬切）
    assert all(len(c.page_content) <= 100 for c in chunks)


def test_overlap_is_applied_between_adjacent_chunks() -> None:
    # 无任何分隔符的纯字符：切点可预测，重叠可直接比对
    text = "a" * 300
    chunks = split_documents([_doc(text)], chunk_size=100, chunk_overlap=20)
    assert len(chunks) >= 3
    # 相邻块：下一块的开头 = 上一块的结尾 overlap 个字符
    assert chunks[0].page_content[-20:] == chunks[1].page_content[:20]


def test_chunk_index_is_sequential_within_document() -> None:
    text = "这是一个用于测试切块的句子。" * 40
    chunks = split_documents([_doc(text)], chunk_size=100, chunk_overlap=20)
    assert [c.metadata["chunk_index"] for c in chunks] == list(range(len(chunks)))


def test_chunk_index_restarts_per_document() -> None:
    text = "这是一个用于测试切块的句子。" * 40
    docs = [_doc(text), _doc(text)]
    docs[1].metadata["source"] = "t2.txt"
    chunks = split_documents(docs, chunk_size=100, chunk_overlap=20)
    first = [c for c in chunks if c.metadata["source"] == "t.txt"]
    second = [c for c in chunks if c.metadata["source"] == "t2.txt"]
    assert first[0].metadata["chunk_index"] == 0
    assert second[0].metadata["chunk_index"] == 0


# ---------- metadata 保真 ----------

def test_metadata_survives_plain_split() -> None:
    chunks = split_documents([_doc("正文内容", page=3)], chunk_size=500, chunk_overlap=150)
    assert chunks[0].metadata["source"] == "t.txt"
    assert chunks[0].metadata["filename"] == "t.txt"
    assert chunks[0].metadata["page"] == 3


# ---------- Markdown 两段式 ----------

def test_markdown_headers_written_into_metadata() -> None:
    md = "# 第一章\n\n第一节的内容。\n\n## 1.1 小节\n\n小节内容。"
    chunks = split_documents([_doc(md, file_type="markdown")], chunk_size=500, chunk_overlap=150)
    assert any(c.metadata.get("h1") == "第一章" for c in chunks)
    assert any(c.metadata.get("h2") == "1.1 小节" for c in chunks)


def test_markdown_keeps_source_and_filename() -> None:
    # 回归保护：MarkdownHeaderTextSplitter 首切后会丢 source/page/filename，
    # 实现里用 {**doc.metadata, **s.metadata} 补回来
    md = "# 标题\n\n正文。"
    chunks = split_documents([_doc(md, file_type="markdown", page=2)], chunk_size=500, chunk_overlap=150)
    assert chunks[0].metadata["source"] == "t.txt"
    assert chunks[0].metadata["filename"] == "t.txt"
    assert chunks[0].metadata["page"] == 2


def test_markdown_without_headers_still_splits() -> None:
    md = "没有任何标题的纯文本。" * 30
    chunks = split_documents([_doc(md, file_type="markdown")], chunk_size=100, chunk_overlap=20)
    assert len(chunks) > 1
    assert chunks[0].metadata["source"] == "t.txt"


def test_markdown_h3_recorded() -> None:
    md = "# 一级\n\n## 二级\n\n### 三级\n\n内容。"
    chunks = split_documents([_doc(md, file_type="markdown")], chunk_size=500, chunk_overlap=150)
    assert any(c.metadata.get("h3") == "三级" for c in chunks)
