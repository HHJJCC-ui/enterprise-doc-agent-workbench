"""文本切块 —— 把长文档切成适合向量化的块。

两种策略：
    Markdown  → 标题感知两段式（先按标题切语义单元，再控长度）
    其他格式  → 单段式（只按长度与分隔符切）
"""

from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

# 中文 RAG 推荐配置。
# 默认 separators 是 ['\n\n', '\n', ' ', '']，专为英文设计；
# 中文不用空格，会导致按字符硬切、句子被从中间截断。
#
# 🔴 为什么全角与半角标点都要列：
#    normalizers.normalize_text() 会做 Unicode NFKC 归一化，
#    它会把全角标点 ，！？；： 变成半角 ,!?;:（实测）。
#    如果只列全角，NFKC 之后的文本里那 4 个分隔符永远匹配不到，
#    七级优先会退化成三级。
#    两种形式放在**同一优先级位置**：归一化后的文本里全角不会出现，
#    所以实际生效的总是半角版本，优先级顺序不变。
#    「。」(U+3002) 与「、」(U+3001) 不是兼容字符，NFKC 不动它们，无需半角版本。
DEFAULT_SEPARATORS = [
    "\n\n",           # 段落
    "\n",             # 换行
    "。",             # 句号
    "！", "!",        # 感叹号：全角 / NFKC 之后的半角
    "？", "?",        # 问号
    "；", ";",        # 分号
    "，", ",",        # 逗号
    " ",              # 空格（中英混排时）
    "",               # 兜底：逐字符
]

# Markdown 标题层级 -> metadata 键名。
# 实测：MarkdownHeaderTextSplitter 会把标题文本写入 metadata（如 {"h1": "第一章"}），
# 且**子级会带上所有父级**（{"h1": "第一章", "h2": "1.1 背景"}）。
_MARKDOWN_HEADERS = [
    ("#", "h1"),
    ("##", "h2"),
    ("###", "h3"),
]


def build_splitter(
    chunk_size: int = 500,
    chunk_overlap: int = 150,
) -> RecursiveCharacterTextSplitter:
    """构建切块器。

    chunk_size    —— 每块的目标字符数
    chunk_overlap —— 相邻块的重叠字符数（一般为 chunk_size 的 10%~20%）
    keep_separator="end" —— 让句末标点留在上一块结尾，而不是跑到下一块开头
    """
    return RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        keep_separator="end",
        separators=DEFAULT_SEPARATORS,
        length_function=len,      # 按字符数计，而不是 token 数
        add_start_index=True,     # 记录每个 chunk 的起始位置
    )


def _split_markdown_document(
    doc: Document,
    *,
    chunk_size: int,
    chunk_overlap: int,
) -> list[Document]:
    """单篇 Markdown：标题感知两段式。

    第一段：MarkdownHeaderTextSplitter 按标题切成语义单元，标题层级写入 metadata。
    第二段：递归切块器只对超长的小节再切，控制字符数。

    🔴 为什么必须手工补 metadata：
       MarkdownHeaderTextSplitter.split_text() 返回的 Document **只带标题 metadata**，
       source / page / filename 全部丢失（实测）。
       不补的话切完就无法溯源 —— 而溯源正是 metadata 存在的唯一理由。
       合并方向 {**doc.metadata, **split.metadata}：原 metadata 在前、标题在后，
       标题键覆盖同名的，其余原样保留。

    🔴 为什么不能用 split_documents()：
       MarkdownHeaderTextSplitter **不是 TextSplitter 的子类**（MRO 里只有 object），
       它没有 split_documents 方法，只有 split_text(text) -> list[Document]（实测）。
       所以这里必须自己逐篇调用。

    注意：Markdown 没有任何标题时，第一次切分会返回 1 段且 metadata 为空字典，
    补 metadata 后就是「整篇一个语义单元」，交给第二段正常切即可，无需特判。
    """
    header_splits = MarkdownHeaderTextSplitter(
        headers_to_split_on=_MARKDOWN_HEADERS
    ).split_text(doc.page_content)

    restored = [
        Document(
            page_content=s.page_content,
            metadata={**doc.metadata, **s.metadata},
        )
        for s in header_splits
    ]

    return build_splitter(chunk_size, chunk_overlap).split_documents(restored)


def split_documents(
    docs: list[Document],
    *,
    chunk_size: int = 500,
    chunk_overlap: int = 150,
) -> list[Document]:
    """把文档列表切成块。

    按 metadata["file_type"] 自动选择策略：
        "markdown" → 标题感知两段式（保留 h1/h2/h3 到每个 chunk）
        其他       → 单段式

    并为每个 chunk 补上 chunk_index（**该文档内**从 0 开始的顺序编号）。
    LangChain 不提供这个字段，必须手工加。

    注意 start_index 的语义：
        单段式下它是相对该文档正文的偏移；
        两段式下它是**相对该小节正文**的偏移（因为第二段是对每个小节独立切分的）。
        两者都**不是**原始文件的绝对字节偏移。
    """
    splitter = build_splitter(chunk_size, chunk_overlap)
    result: list[Document] = []

    for doc in docs:
        if doc.metadata.get("file_type") == "markdown":
            chunks = _split_markdown_document(
                doc, chunk_size=chunk_size, chunk_overlap=chunk_overlap
            )
        else:
            chunks = splitter.split_documents([doc])

        # chunk_index 是「该文档内」的顺序编号，从 0 开始
        for i, chunk in enumerate(chunks):
            chunk.metadata["chunk_index"] = i

        result.extend(chunks)

    return result
