"""RAG 运行时证据快照（阶段16E-2）。

职责：
    记录一次 RAG 请求**最终交给 LLM 的证据**（docs 而非召回候选），
    以及 question / query / answer / request_id / status。

边界：
    - 只观察，不改变业务：不修改 docs、context、answer、sources、异常处理；
    - 采集失败绝不影响 RAG 回答，但必须记 ERROR 日志（不静默吞掉）；
    - 不写 Shadow 日志，不写 Gold Dataset；
    - 只记录筛选后的 metadata，不整包落库。

存储：JSONL 追加写（每行一个快照）。
为什么不用 MySQL：
    RagService.answer 是同步函数（运行在线程池），写异步 MySQL 需要在
    sync 上下文里桥接事件循环（项目既有教训：跨 asyncio.run 复用 engine 会报错）；
    快照是审计/评测数据，与业务表无事务关联。JSONL 同步追加 <1ms、无迁移风险、
    天然故障隔离。若未来需要查询能力，再评估独立表 + Alembic 迁移。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from langchain_core.documents import Document

from app.core.storage import resolve_evidence_dir
from app.rag.untrusted_context import format_doc_segment
from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError

SNAPSHOT_VERSION = "v1"
SNAPSHOT_DIR_ENV = "EVIDENCE_SNAPSHOT_DIR"
SNAPSHOT_FILENAME = "rag_evidence_snapshots.jsonl"
LOCK_FILENAME = "rag_evidence_snapshots.lock"

# 只保留判定/追溯必需的来源元数据；不整包写入 metadata。
METADATA_WHITELIST = ("filename", "source", "file_type", "page", "h1", "h2", "h3")

logger = logging.getLogger(__name__)

_WRITE_LOCK = threading.Lock()


@contextmanager
def _cross_process_lock(lock_path: Path) -> Iterator[None]:
    """JSONL 的跨进程排他锁（与进程内 _WRITE_LOCK 叠加）。

    单 Worker 是当前受支持部署，进程内锁已足够；文件锁用于防止
    运维误启第二个进程时两个写入者互相截断 / 覆盖。Windows 用
    msvcrt 字节锁，POSIX 用 fcntl.flock，均为阻塞获取。
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _default_dir() -> Path:
    """默认目录：DATA_ROOT/evidence_snapshots（可用环境变量覆盖）。"""
    override = os.getenv(SNAPSHOT_DIR_ENV)
    if override and override.strip():
        return Path(override.strip())
    return resolve_evidence_dir()


def now_iso() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat()


def new_snapshot_id() -> str:
    return uuid.uuid4().hex


def _safe_number(value: Any) -> float | None:
    if isinstance(value, bool):  # bool 是 int 子类，必须先排除
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _safe_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def build_evidence(
        docs: list[Document],
        context: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把最终 docs 转成证据列表，并验证 prompt_content 与真实 context 一致。

    返回 (evidences, prompt_consistency)。
    `content` 是 page_content 原文；`prompt_content` 是该条证据在最终 Prompt
    中对应的片段（format_docs 逐条包装后以空行拼接）。
    """
    evidences: list[dict[str, Any]] = []
    segments: list[str] = []

    for rank, doc in enumerate(docs, start=1):
        meta = doc.metadata or {}
        content = doc.page_content or ""
        # 🔴 RAG-03：必须用**同一个**逐条序列化函数（untrusted_context.format_doc_segment），
        #    不能在这里另写一份表达式 —— 否则「重建文本 == 真实 context」的
        #    一致性校验会失效，prompt_content 会被撤回。
        segment = format_doc_segment(doc)
        segments.append(segment)

        evidence = {
            "rank": rank,
            "chunk_id": _safe_str(str(meta["pk"])) if meta.get("pk") is not None else None,
            "content": content,
            "prompt_content": segment,
            "filename": _safe_str(meta.get("filename")),
            "source": _safe_str(meta.get("source")),
            "file_type": _safe_str(meta.get("file_type")),
            "page": _safe_int(meta.get("page")),
            "h1": _safe_str(meta.get("h1")),
            "h2": _safe_str(meta.get("h2")),
            "h3": _safe_str(meta.get("h3")),
            "score": _safe_number(meta.get("vector_score")),
            "bm25_score": _safe_number(meta.get("bm25_score")),
            "rerank_score": _safe_number(meta.get("rerank_score")),
            "metadata": {k: meta.get(k) for k in METADATA_WHITELIST if meta.get(k) is not None},
        }
        evidences.append(evidence)

    reconstructed = "\n\n".join(segments)
    equal = reconstructed == context
    consistency = {
        "reconstructed_equals_actual": equal,
        "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "context_chars": len(context),
        "doc_count": len(docs),
    }
    if not equal:
        # 无法可靠分离时明确标注，并撤回 prompt_content，避免宣称不准确的"最终 Prompt 文本"。
        for evidence in evidences:
            evidence["prompt_content"] = None
        consistency["note"] = "重建文本与真实 context 不一致，prompt_content 已置空（不伪造）"
        logger.warning(
            "EvidenceSnapshot prompt 重建不一致 | docs=%d reconstructed=%d actual=%d",
            len(docs), len(reconstructed), len(context),
        )
    return evidences, consistency


def build_base_snapshot(
        *,
        request_id: str,
        user_id: int,
        question: str,
        query: str,
        path: str = "rag",
) -> dict[str, Any]:
    """构建请求级快照骨架（证据/答案后续填充）。

    🔴 user_id 必须来自已认证的调用上下文（RagService.answer 的入参），
       绝不允许从请求正文读取；没有归属的快照不写入（safe_write 拒绝）。
    """
    return {
        "snapshot_id": new_snapshot_id(),
        "snapshot_version": SNAPSHOT_VERSION,
        "request_id": request_id,
        "user_id": int(user_id),
        "path": path,
        "question": question,
        "query": query,
        "rewritten_queries": [],
        "executed_queries": [question],
        "status": None,
        "error_code": None,
        "generation_status": "not_attempted",
        "answer": None,
        "model": None,
        "evidence_count": 0,
        "evidences": [],
        "prompt_consistency": None,
        "created_at": now_iso(),
    }


class EvidenceSnapshotStore:
    """JSONL 追加写存储（进程内锁 + 跨进程文件锁）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else (_default_dir() / SNAPSHOT_FILENAME)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def append(self, snapshot: dict[str, Any]) -> None:
        line = json.dumps(snapshot, ensure_ascii=False, default=str)
        with _WRITE_LOCK, _cross_process_lock(self.lock_path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    out.append(json.loads(line))
        return out

    def read_by_request_id(self, request_id: str) -> list[dict[str, Any]]:
        return [s for s in self.read_all() if s.get("request_id") == request_id]

    def delete_for_user(self, user_id: int) -> dict[str, int]:
        """删除该用户的快照；其他用户与 UNKNOWN/损坏行原样保留。

        返回 {"removed","kept","unknown","corrupt"}。
        - unknown：JSON 可解析但缺 user_id 的历史记录（无法归属）；
        - corrupt：无法解析的行（同样无法归属）。
        调用方必须把 unknown/corrupt > 0 视为“不能声称清理完成”。
        """
        return delete_user_snapshots(user_id, path=self.path)


def delete_user_snapshots(user_id: int, *, path: str | Path | None = None) -> dict[str, int]:
    """按 user_id 精确过滤 JSONL（原子替换，不截断他人数据）。

    🔴 不按问题/正文猜归属；缺 user_id 的历史行一律计入 unknown 并保留。
       写入临时文件后 os.replace，避免并发追加时直接覆盖原文件。
    """
    target = Path(path) if path is not None else (_default_dir() / SNAPSHOT_FILENAME)
    lock_path = target.with_name(target.name + ".lock")
    result = {"removed": 0, "kept": 0, "unknown": 0, "corrupt": 0}
    with _WRITE_LOCK, _cross_process_lock(lock_path):
        if not target.exists():
            return result
        kept_lines: list[str] = []
        with target.open("r", encoding="utf-8") as f:
            for raw in f:
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except Exception:  # noqa: BLE001 - 损坏行保留并计数，绝不静默丢弃
                    result["corrupt"] += 1
                    kept_lines.append(raw if raw.endswith("\n") else raw + "\n")
                    continue
                if not isinstance(record, dict):
                    result["corrupt"] += 1
                    kept_lines.append(raw if raw.endswith("\n") else raw + "\n")
                    continue
                owner = record.get("user_id")
                if owner is None:
                    result["unknown"] += 1
                    kept_lines.append(raw if raw.endswith("\n") else raw + "\n")
                    continue
                try:
                    owner_id = int(owner)
                except (TypeError, ValueError):
                    result["unknown"] += 1
                    kept_lines.append(raw if raw.endswith("\n") else raw + "\n")
                    continue
                if owner_id == int(user_id):
                    result["removed"] += 1
                    continue
                result["kept"] += 1
                kept_lines.append(raw if raw.endswith("\n") else raw + "\n")

        if result["unknown"] or result["corrupt"]:
            # 🔴 存在无法归属的历史行：一条都不删，原文件保持不变。
            #    这样人工排查时还能看到完整证据；删除任务会 fail closed。
            attributable = result["kept"] + result["removed"]
            result["removed"] = 0
            result["kept"] = attributable
            return result

        if result["removed"] == 0:
            # 没有本用户记录需要删除：不改写文件，直接返回计数。
            return result

        tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                f.writelines(kept_lines)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return result


_DEFAULT_STORE: EvidenceSnapshotStore | None = None


def get_default_store() -> EvidenceSnapshotStore:
    """进程内复用同一 store（路径由环境变量决定，仅首次解析）。"""
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = EvidenceSnapshotStore()
    return _DEFAULT_STORE


def reset_default_store() -> None:
    """测试用：清空缓存的默认 store。"""
    global _DEFAULT_STORE
    _DEFAULT_STORE = None


def safe_write(store: EvidenceSnapshotStore, snapshot: dict[str, Any]) -> bool:
    """写入快照；失败只记日志，绝不影响 RAG 业务。

    🔴 第四阶段审计 HIGH-1：快照含用户问题/回答/文档正文，属于用户数据。
       - 必须带 user_id（来自认证上下文），否则拒绝写入；
       - 写入必须持有该用户的 write_gate 许可并检查 fence：
         删除开始后不再追加，避免 purge 之后产生残留；
       - 许可只覆盖真正的 append（短临界区），不覆盖 LLM 生成。
    返回是否写入成功（供测试断言，不参与业务判断）。
    """
    user_id = snapshot.get("user_id")
    if user_id is None:
        logger.error(
            "EvidenceSnapshot 拒绝写入：缺少 user_id | request_id=%s",
            snapshot.get("request_id"),
        )
        return False
    try:
        with write_gate.acquire(int(user_id)):
            deletion_fence.ensure_writable(int(user_id))
            store.append(snapshot)
        return True
    except DeletionFencedError:
        # 账号正在被永久删除：不写入、不影响本次回答（用户已被停用，后续请求 401）。
        logger.warning(
            "EvidenceSnapshot 写入被删除隔离拒绝 | user_id=%s request_id=%s",
            user_id, snapshot.get("request_id"),
        )
        return False
    except Exception as exc:  # noqa: BLE001 - 快照失败不能影响业务
        # 只记异常类型与 request_id，不打印快照正文/连接信息。
        logger.error(
            "EvidenceSnapshot 写入失败 | request_id=%s type=%s",
            snapshot.get("request_id"), type(exc).__name__,
        )
        return False
