"""Judge 离线 CLI。

子命令（互斥，按优先级）：
    --validate-gold PATH   只校验 Gold Schema，不调用 LLM、不评分
    --show-config          显示评测配置，不执行评测
    --dry-run              生成批量评测计划（关联 Gold↔快照），不调用任何 LLM
    --execute              真实批量评测（必须配合 --limit，或显式 --allow-full）

安全边界：
    - 导入本模块不触发任何评测或模型调用；
    - --execute 未给 --limit 且未给 --allow-full 时直接拒绝；
    - 结果写入独立目录，绝不回写 Gold。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.judge.gold_loader import load_gold  # noqa: E402
from app.judge.prompt import PROMPT_VERSION  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
AUDIT_DIR = PROJECT_DIR.parent / "ai-project-audit-2026-11-30"

DEFAULT_GOLD = AUDIT_DIR / "implement-evidence-gate-stage14" / "01_GoldDataset_v2_final.jsonl"
DEFAULT_SNAPSHOT_DIR = BACKEND_DIR / "data" / "evidence_snapshots"
DEFAULT_OUT_DIR = AUDIT_DIR / "implement-evidence-gate-stage17" / "eval_results"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Judge 离线评测（阶段17：批量评测能力）")
    parser.add_argument("--validate-gold", metavar="PATH", help="只校验 Gold Schema，不调用 LLM")
    parser.add_argument("--show-config", action="store_true", help="显示评测配置，不执行评测")

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="生成批量评测计划（Gold↔快照关联），不调用任何 LLM")
    mode.add_argument("--execute", action="store_true",
                      help="真实批量评测（需 --limit 或 --allow-full）")

    parser.add_argument("--gold", metavar="PATH", default=str(DEFAULT_GOLD), help="Gold Dataset 路径")
    parser.add_argument("--snapshots", metavar="PATH", action="append", default=None,
                        help="EvidenceSnapshot JSONL 路径（可重复）")
    parser.add_argument("--mapping", metavar="PATH", default=None,
                        help="显式关联映射 JSONL（gold_id/request_id[/snapshot_id]）")
    parser.add_argument("--out", metavar="DIR", default=str(DEFAULT_OUT_DIR), help="结果输出根目录")
    parser.add_argument("--run-id", default=None, help="运行 ID（用于断点续跑/去重）")
    parser.add_argument("--limit", type=int, default=None, help="本次最多评测多少条（新样本）")
    parser.add_argument("--concurrency", type=int, default=1, help="并发数（1-4）")
    parser.add_argument("--retries", type=int, default=1, help="Judge 失败重试次数")
    parser.add_argument("--allow-full", action="store_true",
                        help="允许不带 --limit 的全量执行（危险，需明确授权）")
    return parser


def _snapshot_paths(args) -> list[str]:
    if args.snapshots:
        return list(args.snapshots)
    default_file = DEFAULT_SNAPSHOT_DIR / "rag_evidence_snapshots.jsonl"
    return [str(default_file)]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.show_config:
        print(json.dumps({
            "prompt_version": PROMPT_VERSION,
            "supported_gold_labels": ["answerable", "partial", "unanswerable"],
            "unsupported_gold_labels": ["conflict", "needs_review"],
            "gold_path": args.gold,
            "snapshot_paths": _snapshot_paths(args),
            "mapping": args.mapping,
            "out_dir": args.out,
            "evaluation_enabled": True,
            "safety": "--execute 必须带 --limit（除非 --allow-full）",
        }, ensure_ascii=False, indent=2))
        if not (args.validate_gold or args.dry_run or args.execute):
            return 0

    if args.validate_gold:
        path = Path(args.validate_gold)
        records, report = load_gold(path)
        print(json.dumps({
            "path": str(path),
            "total_lines": report.total_lines,
            "loaded_for_scoring": report.loaded,
            "unsupported_labels": report.unsupported_labels,
            "errors": report.errors,
            "ok": report.ok,
            "checked_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        }, ensure_ascii=False, indent=2))
        return 0 if report.ok else 1

    if args.dry_run or args.execute:
        return _run_batch(args)

    print(
        "安全边界：请指定 --validate-gold / --show-config / --dry-run / --execute 之一。",
        file=sys.stderr,
    )
    return 2


def _run_batch(args) -> int:
    from app.judge.batch_runner import BatchConfig, run_batch

    if args.execute and args.limit is None and not args.allow_full:
        print(
            "拒绝执行：--execute 未指定 --limit。批量评测会产生真实模型调用成本；"
            "请先用 --limit 小规模验证，或显式加 --allow-full。",
            file=sys.stderr,
        )
        return 2

    snapshot_paths = _snapshot_paths(args)
    missing = [p for p in snapshot_paths if not Path(p).is_file()]
    if missing:
        if args.snapshots:
            # 用户显式指定的路径缺失 → 直接报错，不静默降级
            print(f"快照文件不存在: {missing}", file=sys.stderr)
            return 1
        # 默认路径缺失属正常情况（尚无真实快照）→ 以 0 条快照继续，全部 pending
        print(f"提示：默认快照文件不存在（{missing[0]}），按 0 条快照处理。", file=sys.stderr)
        snapshot_paths = []

    judge = None
    model_name = "mock-judge"
    model_version = ""
    if args.execute:
        from app.judge.client import JudgeClient, JudgeModelConfig, extract_json_object

        cfg = JudgeModelConfig.from_env()
        client = JudgeClient(cfg)
        model_name = cfg.model
        model_version = cfg.model
        judge = lambda messages: extract_json_object(client.complete(messages))  # noqa: E731

    config = BatchConfig(
        gold_path=args.gold,
        snapshot_paths=snapshot_paths,
        mapping_path=args.mapping,
        out_dir=args.out,
        run_id=args.run_id or "",
        limit=args.limit,
        concurrency=args.concurrency,
        retries=args.retries,
        dry_run=not args.execute,
        model_name=model_name,
        model_version=model_version,
    )

    try:
        summary = run_batch(config, judge=judge)
    except (ValueError, FileNotFoundError) as exc:
        print(f"执行失败: {exc}", file=sys.stderr)
        return 1

    payload = summary.as_dict()
    payload["results_path"] = str(
        Path(args.out) / summary.run_id / "results.jsonl"
    ) if args.execute else None

    out_dir = Path(args.out) / summary.run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    name = "dry_run_plan.json" if summary.dry_run else "summary.json"
    (out_dir / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
