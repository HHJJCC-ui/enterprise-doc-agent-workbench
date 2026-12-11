"""Gold ↔ EvidenceSnapshot 关联（阶段17）。

关联规则（严格）：
    1. 显式映射文件优先（gold_id → request_id[/snapshot_id]），confidence=high；
    2. 否则仅接受 **问题文本完全相等且唯一** 的快照，confidence=medium；
    3. 其余一律 pending，并记录原因。

明确禁止：
    - 按 JSONL 数组顺序 / Shadow 顺序关联；
    - 按时间接近关联；
    - 按问题"相似"（模糊/包含/编辑距离）关联；
    - 把不确定的关联写入正式评测结果。

本模块只读，不修改 Gold 与快照。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LINK_MATCHED = "matched"
LINK_PENDING = "pending"

BASIS_EXPLICIT = "explicit_mapping"
BASIS_EXACT_UNIQUE = "exact_question_unique"

CONF_HIGH = "high"
CONF_MEDIUM = "medium"
CONF_NONE = "none"


@dataclass(frozen=True)
class LinkResult:
    """一条 Gold 的关联结果。"""

    gold_id: str
    status: str
    reason: str
    link_basis: str | None = None
    link_confidence: str = CONF_NONE
    request_id: str | None = None
    snapshot_id: str | None = None
    snapshot: dict[str, Any] | None = None

    @property
    def matched(self) -> bool:
        return self.status == LINK_MATCHED


def load_snapshots(paths: list[str | Path]) -> list[dict[str, Any]]:
    """读取一个或多个 JSONL 快照文件（去重按 snapshot_id）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_path in paths:
        p = Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"快照文件不存在: {p}")
        with p.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    snap = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{p} 第 {lineno} 行 JSON 解析失败: {exc.msg}") from exc
                if not isinstance(snap, dict):
                    raise ValueError(f"{p} 第 {lineno} 行不是 JSON 对象")
                sid = snap.get("snapshot_id")
                if not sid:
                    raise ValueError(f"{p} 第 {lineno} 行缺 snapshot_id")
                if sid in seen:
                    continue
                seen.add(sid)
                out.append(snap)
    return out


def load_mapping(path: str | Path | None) -> dict[str, dict[str, Any]]:
    """读取显式映射 JSONL：{gold_id, request_id, snapshot_id?}。

    这是唯一"高置信"来源。同一 gold_id 重复出现视为错误（避免歧义）。
    """
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"映射文件不存在: {p}")
    mapping: dict[str, dict[str, Any]] = {}
    with p.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"{p} 第 {lineno} 行不是 JSON 对象")
            gold_id = item.get("gold_id")
            request_id = item.get("request_id")
            if not gold_id or not request_id:
                raise ValueError(f"{p} 第 {lineno} 行缺 gold_id 或 request_id")
            if gold_id in mapping:
                raise ValueError(f"{p} 第 {lineno} 行 gold_id 重复: {gold_id!r}")
            mapping[gold_id] = item
    return mapping


def _usable(snapshot: dict[str, Any]) -> bool:
    """快照是否可用于正常评分（检索+生成都成功且 answer 非空）。"""
    return (
        snapshot.get("status") == "success"
        and snapshot.get("generation_status") == "success"
        and isinstance(snapshot.get("answer"), str)
        and bool(snapshot.get("answer", "").strip())
    )


def _find_by_request(
        snapshots: list[dict[str, Any]],
        request_id: str,
        snapshot_id: str | None = None,
) -> dict[str, Any] | None:
    for snap in snapshots:
        if snap.get("request_id") != request_id:
            continue
        if snapshot_id and snap.get("snapshot_id") != snapshot_id:
            continue
        return snap
    return None


def link_gold_to_snapshots(
        gold_records: list[Any],
        snapshots: list[dict[str, Any]],
        mapping: dict[str, dict[str, Any]] | None = None,
) -> list[LinkResult]:
    """为每条 Gold 生成关联结果。gold_records 需有 question_id / question 属性。"""
    mapping = mapping or {}
    by_question: dict[str, list[dict[str, Any]]] = {}
    for snap in snapshots:
        question = snap.get("question")
        if isinstance(question, str) and question.strip():
            by_question.setdefault(question.strip(), []).append(snap)

    results: list[LinkResult] = []
    for gold in gold_records:
        gold_id = gold.question_id
        explicit = mapping.get(gold_id)

        if explicit is not None:
            snap = _find_by_request(
                snapshots, str(explicit["request_id"]), explicit.get("snapshot_id"),
            )
            if snap is None:
                results.append(LinkResult(
                    gold_id=gold_id, status=LINK_PENDING,
                    reason="explicit_mapping_snapshot_missing",
                    link_basis=BASIS_EXPLICIT, link_confidence=CONF_HIGH,
                    request_id=str(explicit["request_id"]),
                ))
                continue
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_MATCHED, reason="explicit_mapping",
                link_basis=BASIS_EXPLICIT, link_confidence=CONF_HIGH,
                request_id=snap.get("request_id"), snapshot_id=snap.get("snapshot_id"),
                snapshot=snap,
            ))
            continue

        candidates = by_question.get((gold.question or "").strip(), [])
        if not candidates:
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_PENDING, reason="no_snapshot_for_question",
            ))
            continue

        usable = [s for s in candidates if _usable(s)]
        if len(usable) == 1:
            snap = usable[0]
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_MATCHED, reason="exact_question_unique",
                link_basis=BASIS_EXACT_UNIQUE, link_confidence=CONF_MEDIUM,
                request_id=snap.get("request_id"), snapshot_id=snap.get("snapshot_id"),
                snapshot=snap,
            ))
            continue

        if len(usable) > 1:
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_PENDING,
                reason=f"ambiguous_multiple_snapshots({len(usable)})",
            ))
            continue

        # 有候选但都不可用：唯一候选时保留，交给 runner 记为 system_error（非正常评分）。
        if len(candidates) == 1:
            snap = candidates[0]
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_MATCHED, reason="snapshot_not_successful",
                link_basis=BASIS_EXACT_UNIQUE, link_confidence=CONF_MEDIUM,
                request_id=snap.get("request_id"), snapshot_id=snap.get("snapshot_id"),
                snapshot=snap,
            ))
        else:
            results.append(LinkResult(
                gold_id=gold_id, status=LINK_PENDING,
                reason=f"all_snapshots_unusable({len(candidates)})",
            ))

    return results
