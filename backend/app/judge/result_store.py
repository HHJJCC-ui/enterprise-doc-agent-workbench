"""独立评测结果落盘（JSONL），不写 Gold，不改历史结果。"""
from __future__ import annotations

import json
from pathlib import Path

from app.judge.schemas import JudgeOutput


def append_result(path: str | Path, result: JudgeOutput) -> None:
    """追加一条评测结果。目录不存在时创建；不修改已有内容。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(result.model_dump(mode="json"), ensure_ascii=False) + "\n")


def read_results(path: str | Path) -> list[dict]:
    """只读回评测结果。"""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    with p.open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out
