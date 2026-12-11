"""文档加载 —— 把磁盘文件读成 LangChain 的 Document 列表。

职责边界：
    本模块只负责「把文件变成 Document 列表」。
    不清洗文本（见 normalizers.py），不切块（见 splitters.py）。

🔴 load_file 返回 list[Document]，不是单个 Document。
   原因：一个 PDF 按页产生多个 Document，合并会丢掉页码。
"""

from pathlib import Path

from langchain_community.document_loaders import (
    BSHTMLLoader,
    Docx2txtLoader,
    PyPDFLoader,
)
from langchain_core.documents import Document

# 扩展名 -> 规范化后的类型。
# 同一种类型可以有多个扩展名（.md / .markdown，.html / .htm）。
_EXTENSION_TO_TYPE = {
    ".txt": "text",
    ".md": "markdown",
    ".markdown": "markdown",
    ".pdf": "pdf",
    ".docx": "docx",
    ".html": "html",
    ".htm": "html",
}

# 供调用方判断用（load_directory 用它跳过不支持的文件，而不是抛异常）
SUPPORTED_TYPES = frozenset(_EXTENSION_TO_TYPE.values())

# 供上传接口做「扩展名前置校验」用。
# 为什么需要：load_file() 也会校验类型，但那是**落盘之后** ——
# 上传一个 .exe 会先写进磁盘再报错，留下垃圾文件。
# 有了这个集合，可以在写盘前就返回 415。
SUPPORTED_EXTENSIONS = frozenset(_EXTENSION_TO_TYPE)

# 单文件大小上限（MiB）。
# pypdf 会把整个文件读进内存，不设上限时一个大文件就能把进程拖垮。
MAX_FILE_SIZE_MIB = 20


class UnsupportedFileTypeError(ValueError):
    """文件类型不受支持。"""


class FileTooLargeError(ValueError):
    """文件超过大小上限。"""


# ---------------------------------------------------------------- 私有辅助

def _detect_type(path: Path) -> str:
    """由扩展名推断规范化类型；不支持则抛异常（不静默返回空文档）。"""
    ext = path.suffix.lower()
    file_type = _EXTENSION_TO_TYPE.get(ext)
    if file_type is None:
        raise UnsupportedFileTypeError(
            f"不支持的文件类型：{ext or '(无扩展名)'}；"
            f"支持：{sorted(_EXTENSION_TO_TYPE)}"
        )
    return file_type


def _check_size(path: Path) -> None:
    size_mib = path.stat().st_size / 1024 / 1024
    if size_mib > MAX_FILE_SIZE_MIB:
        raise FileTooLargeError(
            f"文件过大：{size_mib:.1f} MiB，上限 {MAX_FILE_SIZE_MIB} MiB"
        )


def _build_metadata(path: Path, file_type: str) -> dict:
    """加载阶段的元数据契约。

        source    来源路径
        filename  文件名（含扩展名）
        file_type 规范化后的类型：text / markdown / pdf / docx / html
    """
    return {
        "source": str(path),
        "filename": path.name,
        "file_type": file_type,
    }


def _load_text(path: Path) -> list[Document]:
    """纯文本 / Markdown：用标准库直接读。

    不用 TextLoader 的原因：它解码失败时抛 RuntimeError("Error loading <path>")，
    把原始的 UnicodeDecodeError 包掉了，报错无法诊断。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(
            f"无法按 UTF-8 解码 {path.name}（第 {e.start} 字节处失败）。"
            f"若文件是 GBK / GB18030 编码，请先转换后再上传。"
        ) from e
    return [Document(page_content=text)]


def _load_pdf(path: Path) -> list[Document]:
    """PDF：一页一个 Document，metadata 带 page（**0-based**）。"""
    try:
        return PyPDFLoader(str(path)).load()
    except Exception as e:
        raise ValueError(f"PDF 解析失败：{path.name} —— {type(e).__name__}: {e}") from e


def _load_docx(path: Path) -> list[Document]:
    """DOCX：整篇一个 Document。"""
    try:
        return Docx2txtLoader(str(path)).load()
    except Exception as e:
        raise ValueError(f"DOCX 解析失败：{path.name} —— {type(e).__name__}: {e}") from e


def _load_html(path: Path) -> list[Document]:
    """HTML：整篇一个 Document。

    🔴 get_text_separator="\\n" 不是可选的。
       BSHTMLLoader 默认是 ""，会把所有元素粘成一整行：
           '探针网页标题HTML 一级标题HTML 正文段落。第二段。'
       这样下游切块拿不到任何 '\\n\\n'，只能按字符硬切。

    🔴 open_encoding="utf-8" 也不能省。
       源码是 open(path, "r", encoding=self.open_encoding)，
       None 时用 locale.getpreferredencoding()，是**环境依赖**的。
    """
    try:
        return BSHTMLLoader(
            str(path),
            get_text_separator="\n",
            open_encoding="utf-8",
        ).load()
    except Exception as e:
        raise ValueError(f"HTML 解析失败：{path.name} —— {type(e).__name__}: {e}") from e


# ---------------------------------------------------------------- 公开接口

def load_file(file_path: str | Path) -> list[Document]:
    """读取单个文件，返回 Document 列表。

    失败时抛异常，不返回空列表 —— 「读不出来」和「文件本来就是空的」
    必须能区分开。
    """
    path = Path(file_path).resolve()

    # 1. 存在性与类型
    if not path.exists():
        raise FileNotFoundError(f"文件不存在：{path}")
    if path.is_dir():
        raise IsADirectoryError(f"这是目录而不是文件：{path}")

    file_type = _detect_type(path)
    _check_size(path)

    # 2. 按类型分派
    if file_type in ("text", "markdown"):
        docs = _load_text(path)
    elif file_type == "pdf":
        docs = _load_pdf(path)
    elif file_type == "docx":
        docs = _load_docx(path)
    elif file_type == "html":
        docs = _load_html(path)
    else:  # pragma: no cover - _detect_type 已挡住
        raise UnsupportedFileTypeError(file_type)

    # 3. 统一补齐元数据契约。
    #    放在出口处做，保证四个分支的 metadata 结构永远一致；
    #    用 {**doc.metadata, **base} 保留 Loader 自带的 page / title。
    base = _build_metadata(path, file_type)
    for doc in docs:
        doc.metadata = {**doc.metadata, **base}

    # 4. 正文为空的检查（PDF 有 3 页其中 1 页空是正常的，所以用 any）
    if not any(d.page_content.strip() for d in docs):
        raise ValueError(f"解析后正文为空：{path.name}")

    return docs


def load_directory(dir_path: str | Path) -> tuple[list[Document], list[dict]]:
    """递归加载目录下的所有受支持文件。

    返回 (docs, failures)：
        docs     —— 成功加载的全部 Document
        failures —— [{"path": str, "error": str}, ...]

    🔴 单个文件失败不中断整批，但也**不静默吞掉** ——
       失败信息必须返回给调用方（打印不是接口）。
    """
    # 校验目录存在性与类型,绝对路径
    root = Path(dir_path).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"不是有效目录：{root}")
    # 成功加载的全部 Document
    docs: list[Document] = []
    # 失败的文件列表
    failures: list[dict] = []

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        # 不支持的扩展名直接跳过，不算失败（目录里可能有 .DS_Store 之类）
        if p.suffix.lower() not in _EXTENSION_TO_TYPE:
            continue
        try:
            docs.extend(load_file(p))
        except Exception as e:
            failures.append({"path": str(p), "error": f"{type(e).__name__}: {e}"})

    return docs, failures
