"""只读 Gold Dataset 加载与校验。

不修改文件；不评分；conflict 显式返回 unsupported_label。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from app.judge.schemas import ALL_GOLD_LABELS, SUPPORTED_GOLD_LABELS, GoldRecord


@dataclass(frozen=True)
class LoadReport:
    total_lines: int
    loaded: int
    unsupported_labels: dict[str, int]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


def load_gold(path: str | Path) -> tuple[list[GoldRecord], LoadReport]:
    """读取 JSONL 并逐条校验。

    返回 (可评分记录, 校验报告)。非法样本记入 errors 但不抛异常，
    以便一次性暴露全部问题；question_id 重复同样记入 errors。
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Gold 文件不存在: {p}")

    records: list[GoldRecord] = []
    errors: list[str] = []
    unsupported: dict[str, int] = {}
    seen: set[str] = set()
    total = 0

    with p.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                continue
            total += 1
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append(f"line {lineno}: JSON 解析失败: {exc.msg}")
                continue

            if not isinstance(raw, dict):
                errors.append(f"line {lineno}: 记录不是 JSON 对象")
                continue

            qid = raw.get("question_id")
            if not isinstance(qid, str) or not qid.strip():
                errors.append(f"line {lineno}: 缺 question_id")
                continue
            if qid in seen:
                errors.append(f"line {lineno}: question_id 重复: {qid!r}")
                continue
            seen.add(qid)

            label = raw.get("gold_label")
            if label not in ALL_GOLD_LABELS:
                errors.append(f"line {lineno} ({qid}): 非法 gold_label={label!r}")
                continue

            if label not in SUPPORTED_GOLD_LABELS:
                unsupported[label] = unsupported.get(label, 0) + 1
                errors.append(f"line {lineno} ({qid}): unsupported_label={label!r} 暂不评分")
                continue

            # 只投影 Judge 必需字段，Gold 原文其余字段留在原文件。
            projected = {
                "question_id": qid,
                "question": raw.get("question"),
                "gold_label": label,
                "gold_answer": raw.get("gold_answer"),
                "evidence_ids": raw.get("evidence_ids") or [],
                "evidence_quotes": raw.get("evidence_quotes") or [],
                "missing_information": raw.get("missing_information") or [],
                "parent_question_id": raw.get("parent_question_id"),
                "conversation_context": raw.get("conversation_context"),
            }
            try:
                records.append(GoldRecord.model_validate(projected))
            except ValidationError as exc:
                errors.append(f"line {lineno} ({qid}): 字段校验失败: {exc.errors()[0]['msg']}")

    return records, LoadReport(
        total_lines=total,
        loaded=len(records),
        unsupported_labels=unsupported,
        errors=errors,
    )
