"""删除中文档的检索可见性隔离（RAG-01）。

为什么需要它
---------------------------------------
    Milvus 不知道 MySQL 里文档是什么状态。把 documents.status 标成
    'deleting' 并不会让已经写进去的向量自动不可见 —— 只要不显式过滤，
    Dense / Sparse / MMR 仍然会把这些块当成正常证据返回给模型。

    而 Milvus 与 MySQL 之间**不存在原子事务**，不能指望「标状态」和
    「删向量」一起生效。因此本模块提供一层**独立于数据库的即时隔离**：

      - 删除流程在拿到删除所有权（数据库已可靠记录 deleting）之后，
        立即 block(document_id)；
      - 所有检索入口在查询 Milvus 时带上 `document_id not in [...]`，
        并在最终结果上再做一次后置过滤（双保险）；
      - 恢复流程在启动时从数据库重建全部 deleting 文档的隔离。

边界（必须如实知晓）
---------------------------------------
    - 这是**进程内**注册表。项目的单实例约束由
      `app/services/instance_guard.py` 在启动时 fail closed 保证
      （拿不到 MySQL 命名锁直接拒绝启动），因此进程内注册表覆盖完整；
    - 数据库是唯一权威来源：进程内集合只是它的派生视图，
      启动恢复 + 每次删除前都会从数据库重新同步；
    - 🔴 已完成删除的 document_id **不会**被解除隔离：主键不会复用，
      保留隔离可以兜住「重新索引在删除之后迟到写入的孤儿向量」。
"""
from __future__ import annotations

import threading

from langchain_core.documents import Document

_lock = threading.Lock()
_blocked: set[int] = set()


def block(document_id: int) -> None:
    """把 document_id 标记为不可检索。幂等。"""
    with _lock:
        _blocked.add(int(document_id))


def is_blocked(document_id: int) -> bool:
    with _lock:
        return int(document_id) in _blocked


def blocked_ids() -> frozenset[int]:
    """当前所有不可检索的 document_id 快照。"""
    with _lock:
        return frozenset(_blocked)


def milvus_exclusion_clause() -> str | None:
    """构造 Milvus 过滤表达式片段；没有隔离对象时返回 None。

    🔴 返回值必须与调用方自己的 user_id 条件用 `and` 连接，
       绝不能单独作为完整表达式使用。
    """
    ids = sorted(_blocked)
    if not ids:
        return None
    return "document_id not in [" + ",".join(str(int(i)) for i in ids) + "]"


def _doc_id_of(doc: Document) -> int | None:
    meta = getattr(doc, "metadata", None) or {}
    value = meta.get("document_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def filter_documents(docs: list[Document]) -> list[Document]:
    """后置过滤：剔除删除中文档的块。

    🔴 这是最终结果的兜底：即使 Milvus 侧过滤被绕过、或文档在
       「查询已发出 → 结果返回」之间才进入删除流程，这里仍然拦得住。
       缺少 document_id 的块一律保留（无法判定归属时不做破坏性丢弃）。
    """
    blocked = blocked_ids()
    if not blocked:
        return list(docs)
    kept: list[Document] = []
    for doc in docs:
        doc_id = _doc_id_of(doc)
        if doc_id is not None and doc_id in blocked:
            continue
        kept.append(doc)
    return kept


def filter_scored(
    hits: list[tuple[Document, float]],
) -> list[tuple[Document, float]]:
    """filter_documents 的 (Document, score) 版本。"""
    blocked = blocked_ids()
    if not blocked:
        return list(hits)
    return [
        (doc, score)
        for doc, score in hits
        if (_doc_id_of(doc) is None or _doc_id_of(doc) not in blocked)
    ]


def reset_for_test() -> None:
    """仅供测试清理进程内状态。"""
    with _lock:
        _blocked.clear()
