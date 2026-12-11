"""文本规范化与清洗。

定位：
    处在「文档加载」与「文本切块」之间。接收 loader 产出的原始文本，
    输出干净但**结构完好**的文本。

设计原则：清洗是不可逆的，所以只删「确定是垃圾」的东西。

必须做：
    - 统一 CRLF / CR 为 LF
    - 移除 NUL 与无用的控制字符（保留 \\n 与 \\t）
    - 压缩 3 个以上连续换行为 2 个
    - 去除整个文本的首尾空白
    - 移除不可见格式字符（BOM / 零宽）
    - Unicode NFKC 归一化。

禁止做：
    - 删除所有换行 / 空格 / 中文标点
    - 删除 Markdown 标题、代码缩进、表格结构
    - 用全局字符串替换粗暴去页眉页脚
    - 删除行尾空格（Markdown 里「行尾两个空格」是硬换行，有语义）

本模块是纯函数，不读文件、不读配置、不打印。
"""

import re
import unicodedata
from langchain_core.documents import Document

# 需要移除的控制字符。
# 保留 \t(\x09) 与 \n(\x0a)：前者是代码缩进/列表嵌套，后者是段落边界。
# 移除范围：
#   \x00-\x08  NUL 及各类控制符
#   \x0b \x0c  垂直制表 / 换页（PDF 抽出的文本里常见）
#   \x0e-\x1f  其余 C0 控制符（含 \x1b 转义符）
#   \x7f-\x9f  DEL 与 C1 控制符
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

# 3 个及以上连续换行 → 压缩成 2 个。
# 2 个换行 = 一个空行 = Markdown 的段落分隔，必须保留；
# 3 个以上纯属排版噪声。
_MANY_NEWLINES = re.compile(r"\n{3,}")

# 不可见的格式字符：BOM 与零宽字符。
# 🔴 它们既不被 NFKC 去掉，也不被 str.strip() 去掉
#    （"\ufeffabc".strip() 仍是 "\ufeffabc"，因为 "\ufeff".isspace() 是 False）。
#    留在正文里会污染第一个 chunk，而且肉眼完全看不见。
_INVISIBLE_FORMAT_CHARS = re.compile(r"[\ufeff\u200b\u200c\u200d\u2060]")


def normalize_text(text: str) -> str:
    """对单段文本做保守清洗，返回清洗后的文本（可能为空串）。

    执行顺序不可颠倒：
        先统一换行，正则里的 \\n 才代表真正的换行；
        先删控制字符，连续换行的统计才准确。
    """
    if not text:
        return ""

    # 1. 统一换行：CRLF 与单独 CR 都归一成 LF
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # 2. 移除无用的控制字符（保留 \t 与 \n）
    text = _CONTROL_CHARS.sub("", text)

    # 3. 移除不可见的格式字符（BOM / 零宽）
    text = _INVISIBLE_FORMAT_CHARS.sub("", text)

    # 4. Unicode NFKC 归一化。

    #   为什么必须做：
    #    PDF 的字体内嵌 ToUnicode 映射经常把汉字输出成 CJK 兼容字符 ——
    #    实测从 Chrome 生成的 PDF 里抽出的是 U+2F00（康熙部首「一」）
    #    而不是 U+4E00（正常「一」）。两者肉眼几乎一样，但
    #        "一级标题" != "⼀级标题"
    #    关键词检索直接失配，embedding 也会偏。
    #
    #    副作用（已知、可接受，但必须让下游知道）：
    #    全角标点 ，！？；： 会变成半角 ,!?;:，
    #    因此 splitters.py 的 DEFAULT_SEPARATORS 必须同时包含两种形式。
    #    「。」(U+3002) 与「、」(U+3001) 不是兼容字符，不受影响。
    text = unicodedata.normalize("NFKC", text)

    # 5. 压缩过多空行（保留一个空行作为段落分隔）
    text = _MANY_NEWLINES.sub("\n\n", text)

    # 6. 去除整个文本的首尾空白
    return text.strip()


def normalize_documents(docs: list[Document]) -> list[Document]:
    """对一批 Document 逐条清洗。

    行为：
        - 只清洗 page_content；metadata **原样保留**（source / page 是溯源依据）
        - 清洗后正文为空的文档**被丢弃**，不抛异常 ——
          批量加载时不该因为一个空文件让整批失败
        - 返回**新列表 + 新 Document 对象**，不修改传入的对象
    """
    normalized: list[Document] = []

    for doc in docs:
        cleaned = normalize_text(doc.page_content)
        if not cleaned:
            continue
        normalized.append(
            Document(
                page_content=cleaned,
                # dict(...) 浅拷贝：避免新文档与原文档共享同一个 metadata 字典
                metadata=dict(doc.metadata),
            )
        )

    return normalized
