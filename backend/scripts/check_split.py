"""Task 10 验证脚本：文档加载、清洗与切块。

运行方式（在 backend/ 目录下执行，<venv> 为你的虚拟环境路径）：

    cd backend
    <venv>/Scripts/python.exe -m scripts.check_split

可选参数：

    --pdf <路径>   显式指定第 7 项（PDF 页码传递）使用的多页 PDF，
                   需自行提供拥有合法使用权的文件。

外部测试资源（第 7 项）：

    默认从环境变量 AI_PROJECT_AUDIT_DATA 指定的**外部目录**读取
    `<AI_PROJECT_AUDIT_DATA>/rag-architecture.pdf`（或其 `sample/` 子目录）。
    公开仓库**不包含** backend/data/sample/rag-architecture.pdf（版权来源未确认），
    本脚本也**不会**把仓库内被 Git 忽略的本地 PDF 当作公开测试资源，因此：

      · 未设置 AI_PROJECT_AUDIT_DATA → 第 7 项 SKIP（不计入通过数量，
        跳过不代表验证成功）；
      · 已设置但目标文件不存在 / 不是合法 PDF → 第 7 项 FAIL；
      · 已设置且文件有效 → 执行原有验证逻辑。

说明：

    1. 本脚本不连接数据库、不调用模型、不访问网络。
    2. 正常样本取自 backend/data/sample/。
    3. 异常样本在临时目录动态构造，跑完自动清理，
       不写入 data/sample/（否则会被 load_directory 扫到）。
    4. 第 3 项按要求打印真实 metadata 与正文，不只打印 PASS。
"""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

from app.rag import loaders
from app.rag.loaders import (
    FileTooLargeError,
    UnsupportedFileTypeError,
    load_directory,
    load_file,
)
from app.rag.normalizers import normalize_documents, normalize_text
from app.rag.splitters import DEFAULT_SEPARATORS, split_documents

LINE = "=" * 72

# 用 __file__ 推算样本目录，不依赖当前工作目录。
SAMPLE_DIR = Path(__file__).resolve().parents[1] / "data" / "sample"

# LangChain 的默认分隔符表，作为对照组。
DEFAULT_EN_SEPARATORS = ["\n\n", "\n", " ", ""]

# Markdown 标题层级，与 app/rag/splitters.py 的 _MARKDOWN_HEADERS 保持一致。
MARKDOWN_HEADERS = [("#", "h1"), ("##", "h2"), ("###", "h3")]


def section(number: int, name: str) -> None:
    """打印测试分节标题。"""
    print()
    print(LINE)
    print(f"【{number}】{name}")
    print(LINE)


def _sample_files() -> list[Path]:
    """返回样本目录下的全部文件，按名称排序。"""
    return sorted(p for p in SAMPLE_DIR.iterdir() if p.is_file())


def _expect(exc_type: type, label: str, func, keyword: str = "") -> None:
    """断言 func() 抛出指定类型的异常，且消息包含关键字。

    这里刻意不使用 try/except 把失败吞掉：
    如果异常类型不对或没有抛出，直接抛 AssertionError。
    """
    try:
        func()
    except exc_type as e:
        if keyword and keyword not in str(e):
            raise AssertionError(
                f"{label}：异常消息不含 {keyword!r}，实际为 {e}"
            ) from e
        print(f"PASS：{label} -> {type(e).__name__}：{str(e)[:80]}")
        return
    except Exception as e:
        raise AssertionError(
            f"{label}：期望 {exc_type.__name__}，实际 {type(e).__name__}：{e}"
        ) from e
    raise AssertionError(f"{label}：未抛出任何异常")


def _split_with(separators: list[str], text: str, chunk_size: int, chunk_overlap: int = 80):
    """用指定的分隔符表切分文本，返回块内容列表。"""
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        keep_separator="end",
        separators=separators,
        length_function=len,
    )
    return splitter.split_text(text)


# ============================================================
# 1. 依赖与导入
# ============================================================

def check_1_imports() -> None:
    """1. 依赖与导入。"""
    section(1, "依赖与导入")

    from langchain_community.document_loaders import (
        BSHTMLLoader,
        Docx2txtLoader,
        PyPDFLoader,
    )

    assert PyPDFLoader and Docx2txtLoader and BSHTMLLoader
    print("PASS：PyPDFLoader / Docx2txtLoader / BSHTMLLoader 均可导入")

    assert MarkdownHeaderTextSplitter is not None
    print("PASS：MarkdownHeaderTextSplitter 可导入")

    # app/rag/__init__.py 必须零副作用：
    # 只 import app.rag 不应连带加载 langchain_community。
    #
    # 必须用独立进程验证 —— 本脚本自身已经 import 了 app.rag.loaders，
    # 而 loaders 依赖 langchain_community，在当前进程里查 sys.modules 永远为真。
    code = (
        "import sys, app.rag; "
        "print('LOADED' if 'langchain_community' in sys.modules else 'CLEAN')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(SAMPLE_DIR.parents[1]),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    assert lines and lines[-1] == "CLEAN", (
        f"import app.rag 连带加载了 langchain_community；"
        f"stdout={proc.stdout!r} stderr={proc.stderr[-300:]!r}"
    )
    print("PASS：import app.rag 不会连带加载 langchain_community（__init__ 零副作用）")


# ============================================================
# 2. 多格式真实加载
# ============================================================

def check_2_multi_format_load() -> None:
    """2. 多格式真实加载。"""
    section(2, "多格式真实加载")

    files = _sample_files()
    assert files, f"样本目录为空：{SAMPLE_DIR}"

    for path in files:
        docs = load_file(path)
        assert docs, f"{path.name} 未加载出任何 Document"
        types = sorted({d.metadata.get("file_type") for d in docs})
        print(f"    {path.name:<28} 条数={len(docs):<3} file_type={types}")

    print(f"PASS：{len(files)} 个样本文件全部加载成功")


# ============================================================
# 3. 元数据检查
# ============================================================

def check_3_metadata() -> None:
    """3. 元数据检查（打印真实内容，不只打印 PASS）。"""
    section(3, "元数据检查")

    saw_pdf = False
    for path in _sample_files():
        docs = load_file(path)
        doc = docs[0]
        meta = doc.metadata

        print(f"\n  ── {path.name} ──")
        print(f"    条数         : {len(docs)}")
        print(f"    metadata     : {meta}")
        print(f"    正文前 80 字  : {doc.page_content[:80]!r}")

        for key in ("source", "filename", "file_type"):
            assert key in meta, f"{path.name} 缺少元数据 {key}"
        assert Path(meta["source"]).is_absolute(), f"{path.name} 的 source 不是绝对路径"
        assert meta["filename"] == path.name, f"{path.name} 的 filename 与文件名不一致"
        if meta["file_type"] == "pdf":
            saw_pdf = True
            assert "page" in meta, f"{path.name} 是 PDF 但缺少 page"

    if saw_pdf:
        print("\nPASS：全部文件含 source / filename / file_type；PDF 额外含 page")
    else:
        print("\nPASS：全部文件含 source / filename / file_type"
              "（本次样本未包含 PDF，page 元数据未在本项验证）")


# ============================================================
# 4. 文本规范化
# ============================================================

def check_4_normalize() -> None:
    """4. 文本规范化（CRLF / NUL / 重复空行 / NFKC / BOM）。"""
    section(4, "文本规范化")

    assert normalize_text("a\r\nb") == "a\nb"
    assert normalize_text("a\rb") == "a\nb"
    print("PASS：CRLF 与单独 CR 均归一为 LF")

    out = normalize_text("a\x00b\x0bc\x1bd\te\nf")
    assert out == "abcd\te\nf", repr(out)
    print("PASS：控制字符被删除，\\t 与 \\n 保留")

    assert normalize_text("a\n\n\n\n\nb") == "a\n\nb"
    assert normalize_text("a\n\nb") == "a\n\nb"
    print("PASS：3 个以上连续换行压缩为 2 个；2 个换行保持不动")

    assert normalize_text("  \n\n  hello  \n\n  ") == "hello"
    assert normalize_text("   ") == ""
    print("PASS：首尾空白去除；纯空白变成空串")

    assert normalize_text("\ufeff正文\u200b内容\u2060") == "正文内容"
    print("PASS：BOM 与零宽字符被移除")

    assert normalize_text("\u2f00级标题") == "一级标题"
    print("PASS：康熙部首 U+2F00 归一化为「一」（NFKC 生效）")

    # NFKC 的已知副作用：全角标点折叠为半角。
    # 这是记录而非断言 —— 分隔符表已同时包含两种形式。
    print(f"    记录：全角标点经 NFKC 后为 {normalize_text('，！？；：')!r}")

    md = "# 标题\n\n正文。\n\n```python\ndef f():\n    return 1\n```\n\n| a | b |\n| --- | --- |\n"
    out = normalize_text(md)
    for token in ("# 标题", "```python", "    return 1", "| a | b |", "| --- | --- |"):
        assert token in out, f"Markdown 结构被破坏：{token!r}"
    print("PASS：Markdown 标题 / 代码围栏 / 4 空格缩进 / 表格结构全部保留")

    assert normalize_text("a  \nb") == "a  \nb"
    print("PASS：行尾两个空格未被删除（Markdown 硬换行语义）")


# ============================================================
# 5. 中文切块对比
# ============================================================

def check_5_chinese_split() -> None:
    """5. 中文切块对比（默认分隔符 vs 中文分隔符）。"""
    section(5, "中文切块对比")

    # 🔴 用例必须能区分两种分隔符表。
    #    「周期性重复的规则文本」的长度会与 chunk_size 对齐，掩盖差异
    #    （实测：分号重复文本在两张表下结果完全相同）。
    #    这里用句号密集的正常中文段落，先做规范化 —— 真实链路是 normalize → split。
    raw = "这是第一段的内容。这是第二段的内容。这是第三段的内容。" * 40
    text = normalize_text(raw)

    chunk_size = 400
    default_chunks = _split_with(DEFAULT_EN_SEPARATORS, text, chunk_size)
    chinese_chunks = _split_with(DEFAULT_SEPARATORS, text, chunk_size)

    for tag, chunks in (("默认（英文）", default_chunks), ("中文分隔符", chinese_chunks)):
        lens = [len(c) for c in chunks]
        hard = sum(1 for n in lens if n == chunk_size)
        tails = sorted({c[-1] for c in chunks})
        print(f"    {tag:10} 块数={len(chunks):<3} 块长={lens} 末字符={tails} 硬切块={hard}")

    # 判据用「正好等于 chunk_size 的块数」（硬切信号），不要用「末字符」。
    hard_default = sum(1 for c in default_chunks if len(c) == chunk_size)
    hard_chinese = sum(1 for c in chinese_chunks if len(c) == chunk_size)
    assert hard_default > hard_chinese, (
        f"中文分隔符未体现出优势：默认表硬切 {hard_default} 块，中文表硬切 {hard_chinese} 块"
    )
    print(f"PASS：中文分隔符显著减少硬切（默认 {hard_default} 块 -> 中文 {hard_chinese} 块）")


# ============================================================
# 6. Markdown 标题元数据传递
# ============================================================

def check_6_markdown_headers() -> None:
    """6. Markdown 标题元数据传递（检查二次切分后的最终结果）。"""
    section(6, "Markdown 标题元数据传递")

    md = (
        "# 第一章 概述\n\n"
        "## 1.1 小节\n\n"
        "### 1.1.1 细目\n\n"
        + "这是正文内容，需要足够长以触发二次切分。" * 30
    )
    doc = Document(
        page_content=md,
        metadata={"source": "/abs/m.md", "filename": "m.md", "file_type": "markdown"},
    )

    # 单独跑一次第一段切分，用于对比块数。
    first = MarkdownHeaderTextSplitter(
        headers_to_split_on=MARKDOWN_HEADERS
    ).split_text(md)
    final = split_documents([doc], chunk_size=150, chunk_overlap=30)

    print(f"    第一次切分段数 : {len(first)}")
    print(f"    最终 chunk 数   : {len(final)}")

    # 必须证明二次切分真的发生了，
    # 否则无法排除「直接返回第一次结果」这种实现。
    assert len(final) > len(first), (
        f"最终块数（{len(final)}）未超过第一次段数（{len(first)}），二次切分未生效"
    )
    print("PASS：最终块数大于第一次段数，二次切分确实发生")

    for i, chunk in enumerate(final):
        assert chunk.metadata.get("h1") == "第一章 概述", f"块{i} 缺 h1"
        assert chunk.metadata.get("h2") == "1.1 小节", f"块{i} 缺 h2"
        assert chunk.metadata.get("h3") == "1.1.1 细目", f"块{i} 缺 h3"
    print(f"PASS：{len(final)} 个最终 chunk 全部带 h1 / h2 / h3")

    # 第一次切分会丢掉 source / filename，必须由 split_documents 补回。
    assert all("source" in c.metadata and "filename" in c.metadata for c in final)
    print("PASS：source / filename 在切块后未丢失")


# ============================================================
# 7. PDF 页码传递
# ============================================================

# 第 7 项使用的外部 PDF 样本文件名。
# 该文件版权来源未确认，**不随公开仓库发布**；必须由外部测试资源目录提供。
DEFAULT_PDF_NAME = "rag-architecture.pdf"

# 外部测试资源目录的环境变量（与 tests/unit 中真实数据集用例共用同一机制）。
EXTERNAL_DATA_ENV = "AI_PROJECT_AUDIT_DATA"


def _resolve_pdf(explicit: str | None) -> tuple[Path | None, str]:
    """解析第 7 项要使用的 PDF，返回 ``(路径, 来源)``。

    优先级：命令行 ``--pdf`` > 环境变量 ``AI_PROJECT_AUDIT_DATA``。

    - 返回 ``(None, "unconfigured")``：未配置外部测试资源 → 调用方必须标记 SKIP；
    - 返回 ``(path, "cli" | "env")``：调用方必须校验文件存在与格式，
      **缺失或非法一律 FAIL**，不得静默跳过。

    🔴 刻意**不**回退到仓库内 ``data/sample/`` 下的同名文件：那是本地遗留文件，
    已被 Git 忽略，不能当作公开测试资源。
    """
    if explicit:
        return Path(explicit).expanduser(), "cli"

    root = os.environ.get(EXTERNAL_DATA_ENV, "").strip()
    if not root:
        return None, "unconfigured"

    base = Path(root).expanduser()
    for candidate in (base / DEFAULT_PDF_NAME, base / "sample" / DEFAULT_PDF_NAME):
        if candidate.exists():
            return candidate, "env"
    # 未找到也返回确定路径，由调用方断言存在性 → FAIL（而不是静默 SKIP）
    return base / DEFAULT_PDF_NAME, "env"


def check_7_pdf_page(pdf_path: Path | None, source: str = "unknown") -> str:
    """7. PDF 页码传递。

    返回 ``"PASS"`` 或 ``"SKIP"``；检查失败以异常抛出，由 main() 统一记为 FAIL。
    """
    section(7, "PDF 页码传递")

    if pdf_path is None:
        print("SKIP：未配置外部测试资源，本项已跳过。")
        print(f"      原因：公开仓库不包含 {DEFAULT_PDF_NAME}（版权来源未确认）。")
        print(f"      如需执行本项，请设置环境变量 {EXTERNAL_DATA_ENV}=<外部数据目录>，")
        print(f"      或用 --pdf 指定一个你拥有合法使用权的多页（≥2 页）PDF。")
        print("      ⚠️ 跳过不代表验证成功，本项不计入通过数量。")
        return "SKIP"

    print(f"    PDF 来源 = {source}：{pdf_path}")
    assert pdf_path.exists(), f"外部测试资源缺失（已配置 {EXTERNAL_DATA_ENV}）：{pdf_path}"
    assert pdf_path.read_bytes()[:5].startswith(b"%PDF"), f"不是合法的 PDF 文件：{pdf_path}"

    docs = load_file(pdf_path)
    assert len(docs) > 1, f"PDF 应拆成多页，实际只有 {len(docs)} 条"
    print(f"    加载条数 = {len(docs)}（每页一条）")

    pages = [d.metadata.get("page") for d in docs]
    assert pages == list(range(len(docs))), f"page 不是 0-based 连续递增：{pages}"
    print(f"PASS：page = {pages}（0-based 连续递增）")

    chunks = split_documents(normalize_documents(docs), chunk_size=300, chunk_overlap=60)
    assert all("page" in c.metadata for c in chunks), "切块后 page 丢失"

    dist: dict[int, int] = {}
    for c in chunks:
        dist[c.metadata["page"]] = dist.get(c.metadata["page"], 0) + 1
    print(f"    切块后页码分布 = {dict(sorted(dist.items()))}")
    print("PASS：每个 chunk 都保留了自己所属的 page")
    return "PASS"


# ============================================================
# 8. start_index 与 chunk_index 含义
# ============================================================

def check_8_index_semantics() -> None:
    """8. start_index 与 chunk_index 含义验证。"""
    section(8, "start_index 与 chunk_index 含义")

    # ── 单段式：start_index 相对该文档正文 ──
    text = "这是第一句内容。这是第二句内容。这是第三句内容。" * 25
    single = split_documents(
        [Document(page_content=text, metadata={"file_type": "text", "source": "s.txt"})],
        chunk_size=200,
        chunk_overlap=50,
    )
    for i, c in enumerate(single):
        start = c.metadata["start_index"]
        assert text[start:start + len(c.page_content)] == c.page_content, (
            f"块{i} 切片不一致：start={start}"
        )
    print(f"PASS：单段式 text[start:start+len] == chunk 逐块成立（{len(single)} 块）")

    # ── 两段式：start_index 相对该小节正文（语义降级，不是 bug）──
    md = "# 章\n\n## 超长小节\n\n" + "这是一句话。" * 60
    multi = split_documents(
        [Document(page_content=md, metadata={"file_type": "markdown", "source": "m.md"})],
        chunk_size=100,
        chunk_overlap=20,
    )
    section_len = len("这是一句话。" * 60)
    starts = [c.metadata["start_index"] for c in multi]
    print(f"    两段式 start_index = {starts}")
    print(f"    该小节正文长度      = {section_len}")
    assert starts[0] == 0 and all(s < section_len for s in starts), (
        f"两段式 start_index 超出小节范围：{starts}（小节长度 {section_len}）"
    )
    print("    记录：两段式的 start_index 相对【该小节正文】，不是原始文档 —— 固有语义降级")

    # ── chunk_index：每篇文档内从 0 开始 ──
    doc_a = Document(
        page_content="# A\n\n" + "内容甲。" * 80,
        metadata={"file_type": "markdown", "source": "a.md"},
    )
    doc_b = Document(
        page_content="# B\n\n" + "内容乙。" * 80,
        metadata={"file_type": "markdown", "source": "b.md"},
    )
    both = split_documents([doc_a, doc_b], chunk_size=100, chunk_overlap=20)
    idx_a = [c.metadata["chunk_index"] for c in both if c.metadata["source"] == "a.md"]
    idx_b = [c.metadata["chunk_index"] for c in both if c.metadata["source"] == "b.md"]
    assert idx_a == list(range(len(idx_a))), f"文档 A 的 chunk_index 不是从 0 连续：{idx_a}"
    assert idx_b == list(range(len(idx_b))), f"文档 B 的 chunk_index 不是从 0 连续：{idx_b}"
    print(f"PASS：chunk_index 每篇文档内从 0 开始（A={idx_a} B={idx_b}）")


# ============================================================
# 9. 异常输入
# ============================================================

def check_9_exceptions() -> None:
    """9. 异常输入（样本在临时目录构造，跑完自动清理）。"""
    section(9, "异常输入")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # 1 文件不存在
        _expect(FileNotFoundError, "文件不存在", lambda: load_file(root / "nope.txt"))

        # 2 路径是目录
        _expect(IsADirectoryError, "路径是目录", lambda: load_file(root))

        # 3 格式不支持
        #   必须先创建真实文件，否则会先命中「文件不存在」。
        #   检查顺序是：存在性 -> 目录 -> 类型 -> 大小 -> 解析 -> 正文为空。
        (root / "x.doc").write_bytes(b"not supported")
        _expect(
            UnsupportedFileTypeError, "格式不支持", lambda: load_file(root / "x.doc")
        )

        # 4 文件过大（临时调小上限，不改源码）
        (root / "big.txt").write_text("x" * 200, encoding="utf-8")
        with patch.object(loaders, "MAX_FILE_SIZE_MIB", 0.00001):
            _expect(FileTooLargeError, "文件过大", lambda: load_file(root / "big.txt"))

        # 5 编码错误（GBK 内容按 UTF-8 读）
        (root / "gbk.txt").write_bytes("GBK 编码的中文".encode("gbk"))
        _expect(ValueError, "编码错误", lambda: load_file(root / "gbk.txt"), "UTF-8")

        # 6 PDF 解析失败
        (root / "bad.pdf").write_bytes(b"%PDF-1.4 this is not a real pdf")
        _expect(
            ValueError, "PDF 解析失败", lambda: load_file(root / "bad.pdf"), "PdfStreamError"
        )

        # 7 DOCX 解析失败（内容不是 zip）
        (root / "bad.docx").write_bytes(b"this is not a zip archive")
        _expect(
            ValueError, "DOCX 解析失败", lambda: load_file(root / "bad.docx"), "BadZipFile"
        )

        # 8 HTML 解析失败 —— 实测无法触发，如实说明，不伪造。
        print("    说明：HTML 解析失败【无法真实触发】—— BeautifulSoup 是容错解析器，")
        print("          对任意字节流都能解析出文本；空 HTML 只会走「正文为空」这条分支。")

        # 9 正文为空
        (root / "blank.txt").write_text("   \n\n\t  ", encoding="utf-8")
        _expect(
            ValueError, "正文为空", lambda: load_file(root / "blank.txt"), "正文为空"
        )

        # 目录批量加载：单个文件失败不中断整批，且必须返回失败报告。
        batch = root / "batch"
        batch.mkdir()
        (batch / "good1.txt").write_text("正常内容一", encoding="utf-8")
        (batch / "good2.txt").write_text("正常内容二", encoding="utf-8")
        (batch / "broken.pdf").write_bytes(b"%PDF-1.4 broken")
        (batch / "ignored.xyz").write_text("不支持的扩展名", encoding="utf-8")

        docs, failures = load_directory(batch)
        assert len(docs) == 2, f"应加载 2 个正常文件，实际 {len(docs)}"
        assert len(failures) == 1, f"应记录 1 个失败，实际 {len(failures)}"
        assert "broken.pdf" in failures[0]["path"], failures
        print(f"PASS：目录批量加载继续处理（成功 {len(docs)} 个，失败 {len(failures)} 个）")
        print(f"          失败报告 = {failures[0]['error'][:70]}")
        print("          （.xyz 不支持的扩展名被跳过，不计入失败）")


# ============================================================
# 10. 块长分布与结果统计
# ============================================================

def check_10_stats() -> None:
    """10. 块长分布与结果统计。"""
    section(10, "块长分布与结果统计")

    chunk_size, chunk_overlap = 300, 60
    rows = []

    for path in _sample_files():
        docs = normalize_documents(load_file(path))
        chunks = split_documents(docs, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        lens = [len(c.page_content) for c in chunks]

        # 相邻重叠用 start_index 近似推算：
        #     prev.start + len(prev) - cur.start
        # ⚠️ strip_whitespace 会去掉块尾空白，所以这是近似值，不是精确重叠数。
        # 只统计同一文档内的相邻块 —— 跨文档时 start_index 会重置，算出来是负数。
        overlaps = []
        for i in range(len(chunks) - 1):
            cur, nxt = chunks[i], chunks[i + 1]
            if nxt.metadata.get("chunk_index") != cur.metadata.get("chunk_index", 0) + 1:
                continue
            if any(cur.metadata.get(k) != nxt.metadata.get(k) for k in ("h1", "h2", "h3")):
                continue
            overlaps.append(
                cur.metadata["start_index"]
                + len(cur.page_content)
                - nxt.metadata["start_index"]
            )

        rows.append(
            (
                path.name,
                len(chunks),
                min(lens),
                max(lens),
                round(sum(lens) / len(lens), 1),
                round(sum(overlaps) / len(overlaps), 1) if overlaps else 0,
            )
        )

    print(f"    {'文件':<28}{'块数':>5}{'最短':>7}{'最长':>7}{'平均':>8}{'重叠':>7}")
    print("    " + "-" * 62)
    for name, count, lo, hi, avg, ov in rows:
        print(f"    {name:<28}{count:>5}{lo:>7}{hi:>7}{avg:>8}{ov:>7}")
    print("    " + "-" * 62)

    total = sum(r[1] for r in rows)
    print(f"    {'合计':<28}{total:>5}")
    print(
        f"\nPASS：{len(rows)} 个文件共切出 {total} 块"
        f"（chunk_size={chunk_size}，chunk_overlap={chunk_overlap}）"
    )


def main() -> None:
    """按顺序执行十项检查。"""
    parser = argparse.ArgumentParser(
        description="Task 10 验证脚本：文档加载、清洗与切块",
    )
    parser.add_argument(
        "--pdf",
        dest="pdf",
        default=None,
        help="第 7 项使用的多页 PDF（需拥有合法使用权）；"
             f"不指定时从环境变量 {EXTERNAL_DATA_ENV} 指定的外部目录读取，"
             "未配置则该项 SKIP",
    )
    args = parser.parse_args()

    assert SAMPLE_DIR.is_dir(), f"样本目录不存在：{SAMPLE_DIR}"

    check_1_imports()
    check_2_multi_format_load()
    check_3_metadata()
    check_4_normalize()
    check_5_chinese_split()
    check_6_markdown_headers()

    # 第 7 项单独捕获失败：其余检查继续执行，汇总时如实区分 PASS / FAIL / SKIP。
    pdf_path, pdf_source = _resolve_pdf(args.pdf)
    pdf_status = "FAIL"
    try:
        pdf_status = check_7_pdf_page(pdf_path, pdf_source)
    except Exception as exc:  # noqa: BLE001 - 失败必须显示为 FAIL，而不是直接中断
        print(f"FAIL：第 7 项 PDF 专项检查失败 -> {type(exc).__name__}：{exc}")

    check_8_index_semantics()
    check_9_exceptions()
    check_10_stats()

    passed = 9 + (1 if pdf_status == "PASS" else 0)
    skipped = 1 if pdf_status == "SKIP" else 0
    failed = 1 if pdf_status == "FAIL" else 0

    print()
    print(LINE)
    print(f"检查汇总：通过 {passed} 项 / 跳过 {skipped} 项 / 失败 {failed} 项（共 10 项）")
    if pdf_status == "PASS":
        print("Task 10 全部 10 项检查均已通过。")
    elif pdf_status == "SKIP":
        print("Task 10 的 9 项检查通过；第 7 项 PDF 专项检查已跳过（未验证，不计入通过数量）。")
    else:
        print("Task 10 的 9 项检查通过；第 7 项 PDF 专项检查失败。")
    print(LINE)

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
