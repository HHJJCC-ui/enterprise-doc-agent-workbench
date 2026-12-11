"""受控 Gold 快照采集工具（阶段17A）。

目标：为尚未关联快照的 Gold 样本，逐条调用真实 `/api/v1/chat/rag`，
用响应头 `X-Request-ID` 回读 EvidenceSnapshot，校验后建立显式映射。

安全护栏（本阶段只建设工具，不发起真实请求）：
    - 真实 HTTP 需要同时给 `--execute` **和** `--allow-real-http`；
    - `--dry-run` 只输出计划，不发起任何 HTTP、不调用任何模型；
    - `--status` 只读统计；
    - 单次运行受 `--limit` / `--max-requests` 双重限制；
    - `--delay-seconds` 速率限制；`--retries` 有上限；
    - 采集日志与映射文件追加写，支持断点续跑与去重；
    - 绝不修改 Gold Dataset，绝不覆盖已有快照，绝不调用 Judge。

关联纪律：
    只使用真实响应头里的 `X-Request-ID`；禁止数组顺序 / Shadow 顺序 /
    时间接近 / 问题相似度关联。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.judge.gold_loader import load_gold  # noqa: E402
from app.judge.snapshot_linker import (  # noqa: E402
    LINK_MATCHED,
    link_gold_to_snapshots,
    load_mapping,
    load_snapshots,
)

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
AUDIT_DIR = PROJECT_DIR.parent / "ai-project-audit-2026-11-30"

DEFAULT_GOLD = AUDIT_DIR / "implement-evidence-gate-stage14" / "01_GoldDataset_v2_final.jsonl"
DEFAULT_SNAPSHOT = BACKEND_DIR / "data" / "evidence_snapshots" / "rag_evidence_snapshots.jsonl"
DEFAULT_OUT = AUDIT_DIR / "implement-evidence-gate-stage17A" / "collection"

MAX_REQUESTS_LIMIT = 54
DEFAULT_MAX_REQUESTS = 20

# 采集状态
CS_COLLECTED = "collected"
CS_SKIPPED_EXISTING = "skipped_existing"
CS_SKIPPED_LIMIT = "skipped_limit"
CS_API_ERROR = "api_error"
CS_TIMEOUT = "timeout"
CS_MISSING_REQUEST_ID = "missing_request_id"
CS_SNAPSHOT_MISSING = "snapshot_missing"
CS_REQUEST_ID_MISMATCH = "request_id_mismatch"
CS_QUESTION_MISMATCH = "question_mismatch"
CS_GENERATION_ERROR = "generation_error"
CS_ANSWER_MISMATCH = "answer_mismatch"
CS_NO_EVIDENCE_FIELD = "snapshot_no_evidence_field"

SUCCESS_STATES = {CS_COLLECTED}


@dataclass
class ApiResult:
    """一次 RAG 调用的结果（由注入的 client 返回）。"""

    http_status: int | None
    request_id: str | None
    answer: str | None
    error_code: str | None = None
    error_type: str | None = None
    timed_out: bool = False
    detail: str = ""


@dataclass
class CollectionConfig:
    gold_path: str
    snapshot_path: str
    mapping_path: str | None
    log_path: str
    mapping_out: str
    limit: int | None = None
    max_requests: int = DEFAULT_MAX_REQUESTS
    delay_seconds: float = 1.0
    retries: int = 1
    snapshot_wait_seconds: float = 2.0
    k: int = 3
    dry_run: bool = True


@dataclass
class CollectionSummary:
    dry_run: bool
    gold_total: int = 0
    already_linked: int = 0
    pending: int = 0
    planned: int = 0
    collected: int = 0
    failed: int = 0
    skipped_limit: int = 0
    http_requests: int = 0
    judge_calls: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    error_counts: dict[str, int] = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "gold_total": self.gold_total,
            "already_linked": self.already_linked,
            "pending": self.pending,
            "planned": self.planned,
            "collected": self.collected,
            "failed": self.failed,
            "skipped_limit": self.skipped_limit,
            "http_requests": self.http_requests,
            "judge_calls": self.judge_calls,
            "status_counts": self.status_counts,
            "error_counts": self.error_counts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat()


def _append_jsonl(path: str | Path, record: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def read_log(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


def _already_collected_ids(log_path: str | Path) -> set[str]:
    return {r["gold_id"] for r in read_log(log_path) if r.get("collection_status") in SUCCESS_STATES}


def _find_snapshot(
        snapshot_path: str | Path,
        request_id: str,
        *,
        wait_seconds: float = 0.0,
        poll_interval: float = 0.2,
) -> dict[str, Any] | None:
    """按 request_id 精确查找快照（可选短轮询等待落盘）。"""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        snapshots = load_snapshots([snapshot_path])
        for snap in snapshots:
            if snap.get("request_id") == request_id:
                return snap
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def verify_snapshot(
        *,
        gold_question: str,
        header_request_id: str | None,
        api_answer: str | None,
        snapshot: dict[str, Any] | None,
) -> tuple[str, str]:
    """八项完整性校验，返回 (collection_status, error_reason)。"""
    if not header_request_id:
        return CS_MISSING_REQUEST_ID, "响应头缺少 X-Request-ID"
    if snapshot is None:
        return CS_SNAPSHOT_MISSING, "按 request_id 未找到 EvidenceSnapshot"
    if snapshot.get("request_id") != header_request_id:
        return CS_REQUEST_ID_MISMATCH, "快照 request_id 与响应头不一致"
    if (snapshot.get("question") or "").strip() != (gold_question or "").strip():
        return CS_QUESTION_MISMATCH, "快照 question 与 Gold 原始问题不一致"
    if "evidences" not in snapshot:
        return CS_NO_EVIDENCE_FIELD, "快照缺少 evidences 字段"
    if snapshot.get("status") != "success" or snapshot.get("generation_status") != "success":
        return CS_GENERATION_ERROR, (
            f"快照执行状态异常: status={snapshot.get('status')!r} "
            f"generation_status={snapshot.get('generation_status')!r}"
        )
    if api_answer is not None and snapshot.get("answer") != api_answer:
        return CS_ANSWER_MISMATCH, "快照 answer 与 API 返回答案不一致"
    return CS_COLLECTED, ""


def collect_one(
        *,
        gold: Any,
        api_client: Callable[[str, int], ApiResult],
        snapshot_path: str | Path,
        config: CollectionConfig,
        http_counter: dict[str, int],
) -> dict[str, Any]:
    """采集单条；不抛异常（失败写入记录）。"""
    record: dict[str, Any] = {
        "gold_id": gold.question_id,
        "question": gold.question,
        "gold_label": gold.gold_label,
        "request_id": None,
        "snapshot_id": None,
        "collection_status": None,
        "error_reason": "",
        "collected_at": _now(),
        "http_status": None,
        "attempts": 0,
        "evidence_count": None,
    }

    last_error = ""
    for attempt in range(config.retries + 1):
        record["attempts"] = attempt + 1
        http_counter["n"] += 1
        try:
            result = api_client(gold.question, config.k)
        except TimeoutError:
            record["collection_status"] = CS_TIMEOUT
            last_error = "请求超时"
            continue
        except Exception as exc:  # noqa: BLE001 - 采集失败不能中断整批
            record["collection_status"] = CS_API_ERROR
            last_error = f"请求异常: {type(exc).__name__}"
            continue

        record["http_status"] = result.http_status
        record["request_id"] = result.request_id

        if result.timed_out:
            record["collection_status"] = CS_TIMEOUT
            last_error = "请求超时"
            continue

        if result.http_status != 200:
            record["collection_status"] = CS_API_ERROR
            last_error = f"HTTP {result.http_status} error_code={result.error_code}"
            # 4xx 不重试（客户端/配置问题，重试无意义）
            if result.http_status is not None and 400 <= result.http_status < 500:
                break
            continue

        snapshot = _find_snapshot(
            snapshot_path, result.request_id or "",
            wait_seconds=config.snapshot_wait_seconds,
        )
        status, reason = verify_snapshot(
            gold_question=gold.question,
            header_request_id=result.request_id,
            api_answer=result.answer,
            snapshot=snapshot,
        )
        record["collection_status"] = status
        record["error_reason"] = reason
        if snapshot is not None:
            record["snapshot_id"] = snapshot.get("snapshot_id")
            record["evidence_count"] = len(snapshot.get("evidences") or [])
        if status == CS_COLLECTED:
            return record
        last_error = reason
        # 只有"快照尚未落盘"值得重试；其余（ID/问题不匹配等）重试无意义
        if status != CS_SNAPSHOT_MISSING:
            break

    record["error_reason"] = record["error_reason"] or last_error
    return record


def plan_collection(
        *,
        config: CollectionConfig,
) -> tuple[list[Any], CollectionSummary]:
    """只读：算出待采集列表与统计（不发起 HTTP）。"""
    summary = CollectionSummary(dry_run=config.dry_run, started_at=_now())

    gold_records, report = load_gold(config.gold_path)
    if not report.ok:
        raise ValueError(f"Gold 校验失败: {report.errors[:3]}")
    summary.gold_total = len(gold_records)

    snapshot_paths = [config.snapshot_path] if Path(config.snapshot_path).is_file() else []
    snapshots = load_snapshots(snapshot_paths) if snapshot_paths else []
    mapping = load_mapping(config.mapping_path) if config.mapping_path else {}
    links = link_gold_to_snapshots(gold_records, snapshots, mapping)
    linked_ids = {l.gold_id for l in links if l.status == LINK_MATCHED}
    summary.already_linked = len(linked_ids)

    collected_ids = _already_collected_ids(config.log_path)
    pending = [g for g in gold_records
               if g.question_id not in linked_ids and g.question_id not in collected_ids]
    summary.pending = len(pending)

    effective_max = min(config.max_requests, MAX_REQUESTS_LIMIT)
    planned = pending
    if config.limit is not None:
        planned = planned[: config.limit]
    if len(planned) > effective_max:
        summary.skipped_limit = len(planned) - effective_max
        planned = planned[:effective_max]
    summary.planned = len(planned)
    summary.finished_at = _now()
    return planned, summary


def run_collection(
        *,
        config: CollectionConfig,
        api_client: Callable[[str, int], ApiResult] | None = None,
) -> CollectionSummary:
    """执行（dry-run 只出计划）。"""
    if config.retries < 0:
        raise ValueError("retries 不能为负")
    if config.delay_seconds < 0:
        raise ValueError("delay_seconds 不能为负")
    if config.max_requests < 1:
        raise ValueError("max_requests 必须 >= 1")

    planned, summary = plan_collection(config=config)
    summary.dry_run = config.dry_run
    if config.dry_run:
        return summary

    if api_client is None:
        raise ValueError("非 dry-run 必须提供 api_client")

    http_counter = {"n": 0}
    for index, gold in enumerate(planned):
        record = collect_one(
            gold=gold, api_client=api_client, snapshot_path=config.snapshot_path,
            config=config, http_counter=http_counter,
        )
        _append_jsonl(config.log_path, record)

        if record["collection_status"] == CS_COLLECTED:
            summary.collected += 1
            _append_jsonl(config.mapping_out, {
                "gold_id": record["gold_id"],
                "request_id": record["request_id"],
                "snapshot_id": record["snapshot_id"],
                "basis": "collected_via_api_header",
                "confidence": "high",
                "collected_at": record["collected_at"],
            })
        else:
            summary.failed += 1
            summary.error_counts[record["collection_status"]] = (
                summary.error_counts.get(record["collection_status"], 0) + 1
            )

        if config.delay_seconds and index < len(planned) - 1:
            time.sleep(config.delay_seconds)

    summary.http_requests = http_counter["n"]
    summary.judge_calls = 0
    summary.status_counts = _count(read_log(config.log_path), lambda r: r.get("collection_status"))
    summary.finished_at = _now()
    return summary


def _count(items: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        k = key(item)
        if k is None:
            continue
        out[str(k)] = out.get(str(k), 0) + 1
    return out


# ----------------------------- 真实 HTTP client -----------------------------

class HttpRagClient:
    """真实 `/api/v1/chat/rag` 调用（仅在双开关下构造）。"""

    def __init__(self, *, base_url: str, token: str, timeout: float = 180.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def __call__(self, question: str, k: int) -> ApiResult:
        import httpx

        url = f"{self.base_url}/api/v1/chat/rag"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    url,
                    json={"question": question, "k": k},
                    headers={"Authorization": f"Bearer {self.token}"},
                )
        except httpx.TimeoutException:
            return ApiResult(http_status=None, request_id=None, answer=None, timed_out=True)
        except httpx.HTTPError as exc:
            return ApiResult(http_status=None, request_id=None, answer=None,
                             error_type=type(exc).__name__, detail=str(exc)[:200])

        body: dict[str, Any] = {}
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return ApiResult(
            http_status=resp.status_code,
            request_id=resp.headers.get("X-Request-ID"),
            answer=body.get("answer"),
            error_code=resp.headers.get("X-Error-Code"),
            error_type=resp.headers.get("X-Retrieval-Status"),
            detail=resp.text[:200] if resp.status_code != 200 else "",
        )


# ----------------------------- CLI -----------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="受控 Gold 快照采集工具（阶段17A：默认 dry-run，不发起真实请求）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只出计划，不发起 HTTP（默认）")
    parser.add_argument("--status", action="store_true", help="只读统计：已关联/待采集/历史采集")
    parser.add_argument("--execute", action="store_true", help="执行采集（需配合 --allow-real-http）")
    parser.add_argument("--allow-real-http", action="store_true",
                        help="显式确认允许真实 HTTP 调用（阶段17A 不得使用）")

    parser.add_argument("--gold", default=str(DEFAULT_GOLD), help="Gold Dataset 路径")
    parser.add_argument("--snapshot", default=str(DEFAULT_SNAPSHOT), help="快照 JSONL 路径")
    parser.add_argument("--mapping", default=None, help="已有显式映射（只读）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    parser.add_argument("--limit", type=int, default=None, help="本次最多采集多少条")
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS,
                        help=f"单次运行请求上限（硬上限 {MAX_REQUESTS_LIMIT}）")
    parser.add_argument("--delay-seconds", type=float, default=1.0, help="请求间隔秒数")
    parser.add_argument("--retries", type=int, default=1, help="失败重试次数")
    parser.add_argument("--snapshot-wait-seconds", type=float, default=2.0,
                        help="等待快照落盘的最长秒数")
    parser.add_argument("--k", type=int, default=3, help="检索条数")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="RAG 服务地址")
    parser.add_argument("--user-id", type=int, default=52, help="JWT 对应的本地用户 ID")
    parser.add_argument("--timeout", type=float, default=180.0, help="HTTP 超时秒数")
    return parser


def _paths(args) -> tuple[str, str]:
    out = Path(args.out)
    return str(out / "collection_log.jsonl"), str(out / "gold_snapshot_mapping.jsonl")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log_path, mapping_out = _paths(args)

    config = CollectionConfig(
        gold_path=args.gold,
        snapshot_path=args.snapshot,
        mapping_path=args.mapping,
        log_path=log_path,
        mapping_out=mapping_out,
        limit=args.limit,
        max_requests=args.max_requests,
        delay_seconds=args.delay_seconds,
        retries=args.retries,
        snapshot_wait_seconds=args.snapshot_wait_seconds,
        k=args.k,
        dry_run=not args.execute,
    )

    if args.status:
        _, summary = plan_collection(config=config)
        payload = summary.as_dict()
        payload["log_path"] = log_path
        payload["mapping_out"] = mapping_out
        payload["history"] = _count(read_log(log_path), lambda r: r.get("collection_status"))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.execute and not args.allow_real_http:
        print(
            "拒绝执行：--execute 需同时提供 --allow-real-http（会真实调用业务模型并产生费用）。"
            "阶段17A 仅建设工具，不发起真实请求。",
            file=sys.stderr,
        )
        return 2

    api_client = None
    if args.execute:
        # 双开关齐备才构造真实客户端（本阶段不会走到这里）
        from app.core.security import create_access_token
        api_client = HttpRagClient(
            base_url=args.base_url,
            token=create_access_token(args.user_id),
            timeout=args.timeout,
        )

    try:
        summary = run_collection(config=config, api_client=api_client)
    except (ValueError, FileNotFoundError) as exc:
        print(f"执行失败: {exc}", file=sys.stderr)
        return 1

    payload = summary.as_dict()
    payload["log_path"] = log_path
    payload["mapping_out"] = mapping_out
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = "dry_run_plan.json" if summary.dry_run else "collection_summary.json"
    (out_dir / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
