"""单样本真实 Judge 调用（阶段16C）。

只处理 --question-id 指定的一条 Gold 样本；不遍历、不批量。
读取由上游保存的运行时响应 JSON（业务 API 真实返回），调用真实 Judge 模型一次。

用法：
    python scripts/run_judge_once.py \
        --gold <gold.jsonl> --question-id v2_009 \
        --runtime <runtime.json> --out <result.json> --raw-out <raw.json>
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.judge.client import JudgeClient, JudgeModelConfig, extract_json_object  # noqa: E402
from app.judge.evaluator import evaluate  # noqa: E402
from app.judge.gold_loader import load_gold  # noqa: E402
from app.judge.prompt import PROMPT_VERSION  # noqa: E402
from app.judge.schemas import JudgeConfig, JudgeInput, RuntimeRecord  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单样本 Judge 真实调用（不批量）")
    parser.add_argument("--gold", required=True)
    parser.add_argument("--question-id", required=True)
    parser.add_argument("--runtime", required=True, help="业务 API 响应 JSON")
    parser.add_argument("--out", required=True)
    parser.add_argument("--raw-out", required=True)
    args = parser.parse_args(argv)

    records, report = load_gold(args.gold)
    if not report.ok:
        print(json.dumps({"ok": False, "errors": report.errors}, ensure_ascii=False, indent=2))
        return 1
    gold = next((r for r in records if r.question_id == args.question_id), None)
    if gold is None:
        print(f"未找到 question_id={args.question_id}", file=sys.stderr)
        return 1

    payload = json.loads(Path(args.runtime).read_text(encoding="utf-8"))
    runtime = RuntimeRecord(
        actual_answer=payload.get("answer"),
        actual_sources=payload.get("sources") or [],
        actual_status=payload.get("status") or "success",
        actual_error_code=payload.get("error_code"),
        execution_status="success" if (payload.get("status") or "success") != "error" else "system_error",
        actual_model=payload.get("model"),
        http_status=payload.get("http_status"),
    )

    cfg = JudgeModelConfig.from_env()
    case = JudgeInput(
        gold=gold,
        runtime=runtime,
        config=JudgeConfig(
            model_name=cfg.model,
            model_version=cfg.model,
            judge_prompt_version=PROMPT_VERSION,
            dataset_version="GoldDataset_v2_final",
            evaluation_time=datetime.now(timezone(timedelta(hours=8))),
        ),
    )

    client = JudgeClient(cfg)
    captured: dict = {}

    def judge_call(messages):
        started = time.perf_counter()
        text = client.complete(messages)
        captured["raw_text"] = text
        captured["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        captured["messages"] = messages
        return extract_json_object(text)

    result = evaluate(case, judge_call)

    Path(args.raw_out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.raw_out).write_text(json.dumps({
        "judge_model": cfg.model,
        "prompt_version": PROMPT_VERSION,
        "elapsed_ms": captured.get("elapsed_ms"),
        "raw_text": captured.get("raw_text"),
        "input_messages": captured.get("messages"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({"ok": True, "result": result.model_dump(mode="json")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
