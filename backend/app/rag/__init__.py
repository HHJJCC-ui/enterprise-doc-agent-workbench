"""RAG 预处理子包：加载 → 清洗 → 切块。

刻意不做 re-export：
    本包下各模块的依赖不同（loaders 依赖 langchain_community，
    normalizers 只依赖 langchain_core）。一旦在 __init__ 里集中导入，
    任何 `import app.rag.xxx` 都会连带加载全部依赖 ——
    既拖慢启动，也会把 langchain_community 的 DeprecationWarning
    带到不相关的调用点。

调用方请显式导入具体模块：
    from app.rag.loaders import load_file
    from app.rag.normalizers import normalize_documents
    from app.rag.splitters import split_documents
"""

