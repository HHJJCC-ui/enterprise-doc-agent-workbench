"""Judge 批量评测执行器（阶段17）。

设计要点：
    - 只读 Gold 与 EvidenceSnapshot；结果写独立文件，绝不回写 Gold；
    - 关联必须经 snapshot_linker（禁止顺序/时间/相似度硬关联）；
    - 断点续跑：同 run_id 下已出现的 gold_id 直接跳过（去重）；
    - dry-run 不调用任何 LLM，只产出计划；
    - 真实执行需显式 --execute，且必须带 --limit（除非 --allow-full）；
    - 系统异常 / Judge 失败 / 无法判断 分别归类，不进正常评分分母；
    - 业务模型调用与 Judge 调用分别计数（本阶段只关联既有快照，不调用 RAG API）。

状态机：
    pending → matched → evaluated | needs_human_review | system_error | judge_error | unjudgeable
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from app.judge.evaluator import evaluate
from app.judge.gold_loader import load_gold
from app.judge.prompt import PROMPT_VERSION
from app.judge.schemas import (
    GoldRecord,
    JudgeConfig,
    JudgeInput,
    JudgeOutput,
    RuntimeRecord,
)
from app.judge.snapshot_linker import (
    LINK_MATCHED,
    LinkResult,
    link_gold_to_snapshots,
    load_mapping,
    load_snapshots,
)

# 状态
ST_PENDING = "pending"
ST_MATCHED = "matched"
ST_EVALUATED = "evaluated"
ST_NEEDS_REVIEW = "needs_human_review"
ST_SYSTEM_ERROR = "system_error"
ST_JUDGE_ERROR = "judge_error"
ST_UNJUDGEABLE = "unjudgeable"

TERMINAL_STATES = {ST_EVALUATED, ST_NEEDS_REVIEW, ST_SYSTEM_ERROR, ST_JUDGE_ERROR, ST_UNJUDGEABLE}

MAX_CONCURRENCY = 4


@dataclass
class BatchConfig:
    gold_path: str
    snapshot_paths: list[str]
    mapping_path: str | None = None
    out_dir: str = ""
    run_id: str = ""
    limit: int | None = None
    concurrency: int = 1
    retries: int = 1
    dry_run: bool = True
    model_name: str = "mock-judge"
    model_version: str = ""
    judge_prompt_version: str = PROMPT_VERSION


@dataclass
class BatchSummary:
    run_id: str
    dry_run: bool
    gold_total: int = 0
    matched: int = 0
    pending: int = 0
    planned: int = 0
    evaluated: int = 0
    needs_human_review: int = 0
    system_error: int = 0
    judge_error: int = 0
    unjudgeable: int = 0
    skipped_existing: int = 0
    skipped_limit: int = 0
    judge_llm_calls: int = 0
    rag_api_calls: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    link_reason_counts: dict[str, int] = field(default_factory=dict)
    link_confidence_counts: dict[str, int] = field(default_factory=dict)
    label_counts: dict[str, int] = field(default_factory=dict)
    error_type_counts: dict[str, int] = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "gold_total": self.gold_total,
            "matched": self.matched,
            "pending": self.pending,
            "planned": self.planned,
            "evaluated": self.evaluated,
            "needs_human_review": self.needs_human_review,
            "system_error": self.system_error,
            "judge_error": self.judge_error,
            "unjudgeable": self.unjudgeable,
            "skipped_existing": self.skipped_existing,
            "skipped_limit": self.skipped_limit,
            "judge_llm_calls": self.judge_llm_calls,
            "rag_api_calls": self.rag_api_calls,
            "status_counts": self.status_counts,
            "link_reason_counts": self.link_reason_counts,
            "link_confidence_counts": self.link_confidence_counts,
            "label_counts": self.label_counts,
            "error_type_counts": self.error_type_counts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat()


def _default_run_id() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")


def results_path(out_dir: str | Path, run_id: str) -> Path:
    return Path(out_dir) / run_id / "results.jsonl"


def read_results(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


class _ResultWriter:
    """线程安全的 JSONL 追加写。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


def _build_runtime(link: LinkResult) -> RuntimeRecord:
    """把快照转成 Judge 的运行时输入。

    证据用快照的 content（真实运行时正文）——不是 Gold 证据，也不是来源元数据。
    """
    snap = link.snapshot or {}
    sources: list[dict[str, Any]] = []
    for evidence in snap.get("evidences") or []:
        sources.append({
            "filename": evidence.get("filename"),
            "content": evidence.get("content"),          # 真实正文（供证据支持判断）
            "preview": evidence.get("content"),
            "chunk_id": evidence.get("chunk_id"),
            "rank": evidence.get("rank"),
            "rerank_score": evidence.get("rerank_score"),
            "score": evidence.get("score"),
        })
    return RuntimeRecord(
        actual_answer=snap.get("answer"),
        actual_sources=sources,
        actual_status=snap.get("status") or "success",
        actual_error_code=snap.get("error_code"),
        execution_status="success" if _snapshot_success(snap) else "system_error",
        request_id=link.request_id,
        actual_model=snap.get("model"),
        snapshot_id=link.snapshot_id,
    )


def _snapshot_success(snap: dict[str, Any]) -> bool:
    return (
        snap.get("status") == "success"
        and snap.get("generation_status") == "success"
        and isinstance(snap.get("answer"), str)
        and bool(snap.get("answer", "").strip())
    )


def _classify(out: JudgeOutput) -> str:
    if out.result_type == "system_error":
        return ST_SYSTEM_ERROR
    if out.result_type == "judge_error":
        return ST_JUDGE_ERROR
    if out.correctness == "unjudgeable":
        return ST_UNJUDGEABLE
    if out.needs_human_review:
        return ST_NEEDS_REVIEW
    return ST_EVALUATED


def _record(
        *,
        run_id: str,
        gold: GoldRecord,
        link: LinkResult,
        out: JudgeOutput | None,
        status: str,
        model: str,
        prompt_version: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": run_id,
        "gold_id": gold.question_id,
        "question": gold.question,
        "gold_label": gold.gold_label,
        "status": status,
        "link_basis": link.link_basis,
        "link_confidence": link.link_confidence,
        "link_reason": link.reason,
        "request_id": link.request_id,
        "snapshot_id": link.snapshot_id,
        "evaluated_at": _now(),
    }
    if out is not None:
        record.update({
            "result_type": out.result_type,
            "predicted_result": out.predicted_result,
            "correctness": out.correctness,
            "error_type": out.error_type,
            "score": out.score,
            "score_source": out.score_source,
            "reason": out.reason,
            "evidence_assessment": out.evidence_assessment,
            "refusal_assessment": out.refusal_assessment,
            "hallucination_detected": out.hallucination_detected,
            "unsupported_claims": out.unsupported_claims,
            "needs_human_review": out.needs_human_review,
            "judge_model": out.judge_model,
            "judge_prompt_version": out.judge_prompt_version,
        })
    else:
        record.update({
            "judge_model": model,
            "judge_prompt_version": prompt_version,
        })
    return record


def run_batch(
        config: BatchConfig,
        judge: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
        progress: Callable[[str], None] | None = None,
) -> BatchSummary:
    """执行（或 dry-run）一次批量评测。"""
    if config.concurrency < 1:
        raise ValueError("concurrency 必须 >= 1")
    if config.concurrency > MAX_CONCURRENCY:
        raise ValueError(f"concurrency 不得超过 {MAX_CONCURRENCY}")
    if config.retries < 0:
        raise ValueError("retries 不能为负")
    if config.limit is not None and config.limit < 0:
        raise ValueError("limit 不能为负")

    run_id = config.run_id or _default_run_id()
    summary = BatchSummary(run_id=run_id, dry_run=config.dry_run, started_at=_now())

    gold_records, report = load_gold(config.gold_path)
    if not report.ok:
        raise ValueError(f"Gold 校验失败: {report.errors[:3]}")

    snapshots = load_snapshots(config.snapshot_paths)
    mapping = load_mapping(config.mapping_path)
    links = link_gold_to_snapshots(gold_records, snapshots, mapping)

    summary.gold_total = len(gold_records)
    for link in links:
        summary.link_reason_counts[link.reason] = summary.link_reason_counts.get(link.reason, 0) + 1
        summary.link_confidence_counts[link.link_confidence] = (
            summary.link_confidence_counts.get(link.link_confidence, 0) + 1
        )
        if link.status == LINK_MATCHED:
            summary.matched += 1
        else:
            summary.pending += 1
    summary.label_counts = _count(gold_records, lambda g: g.gold_label)

    gold_map = {g.question_id: g for g in gold_records}
    path = results_path(config.out_dir, run_id)
    existing = read_results(path) if config.out_dir else []
    done_ids = {r.get("gold_id") for r in existing if r.get("status") in TERMINAL_STATES}

    # 只对 matched 且未完成的样本安排评测
    queue: list[LinkResult] = []
    for link in links:
        if link.status != LINK_MATCHED:
            continue
        if link.gold_id in done_ids:
            summary.skipped_existing += 1
            continue
        queue.append(link)

    if config.limit is not None and len(queue) > config.limit:
        summary.skipped_limit = len(queue) - config.limit
        queue = queue[: config.limit]

    summary.planned = len(queue)

    if config.dry_run:
        summary.finished_at = _now()
        return summary

    if judge is None:
        raise ValueError("非 dry-run 必须提供 judge 调用器")

    writer = _ResultWriter(path)
    counter_lock = threading.Lock()
    judge_calls = {"n": 0}

    def _one(link: LinkResult) -> dict[str, Any]:
        gold = gold_map[link.gold_id]
        snap = link.snapshot or {}

        # 快照本身执行失败 → system_error，不调用 Judge
        if not _snapshot_success(snap):
            status = ST_SYSTEM_ERROR
            record = _record(
                run_id=run_id, gold=gold, link=link, out=None, status=status,
                model=config.model_name, prompt_version=config.judge_prompt_version,
            )
            record["system_error_detail"] = {
                "status": snap.get("status"),
                "generation_status": snap.get("generation_status"),
                "error_code": snap.get("error_code"),
            }
            writer.append(record)
            return record

        case = JudgeInput(
            gold=gold,
            runtime=_build_runtime(link),
            config=JudgeConfig(
                model_name=config.model_name,
                model_version=config.model_version,
                judge_prompt_version=config.judge_prompt_version,
                dataset_version="GoldDataset_v2_final",
                evaluation_time=datetime.now(timezone(timedelta(hours=8))),
            ),
        )

        last: JudgeOutput | None = None
        for attempt in range(config.retries + 1):
            with counter_lock:
                judge_calls["n"] += 1
            last = evaluate(case, judge)
            if last.result_type != "judge_error":
                break

        assert last is not None
        status = _classify(last)
        record = _record(
            run_id=run_id, gold=gold, link=link, out=last, status=status,
            model=config.model_name, prompt_version=config.judge_prompt_version,
        )
        writer.append(record)
        return record

    if config.concurrency == 1:
        for link in queue:
            rec = _one(link)
            if progress:
                progress(f"{rec['gold_id']}:{rec['status']}")
    else:
        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            for rec in pool.map(_one, queue):
                if progress:
                    progress(f"{rec['gold_id']}:{rec['status']}")

    summary.judge_llm_calls = judge_calls["n"]
    summary.rag_api_calls = 0  # 本阶段只关联既有快照，不调用 RAG API

    final_rows = read_results(path)
    summary.status_counts = _count(final_rows, lambda r: r.get("status"))
    summary.error_type_counts = _count(
        [r for r in final_rows if r.get("error_type")], lambda r: r["error_type"],
    )
    summary.evaluated = summary.status_counts.get(ST_EVALUATED, 0)
    summary.needs_human_review = summary.status_counts.get(ST_NEEDS_REVIEW, 0)
    summary.system_error = summary.status_counts.get(ST_SYSTEM_ERROR, 0)
    summary.judge_error = summary.status_counts.get(ST_JUDGE_ERROR, 0)
    summary.unjudgeable = summary.status_counts.get(ST_UNJUDGEABLE, 0)
    summary.finished_at = _now()
    return summary


def _count(items: list[Any], key: Callable[[Any], Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        k = key(item)
        if k is None:
            continue
        out[str(k)] = out.get(str(k), 0) + 1
    return out
