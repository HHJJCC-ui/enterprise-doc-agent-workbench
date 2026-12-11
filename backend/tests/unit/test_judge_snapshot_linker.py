"""Gold ↔ Snapshot 关联测试（阶段17）。

关键：用**真实** Gold 与**真实**快照验证；同时用合成数据覆盖歧义/缺失分支。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.judge.gold_loader import load_gold
from app.judge.snapshot_linker import (
    BASIS_EXACT_UNIQUE,
    BASIS_EXPLICIT,
    CONF_HIGH,
    CONF_MEDIUM,
    CONF_NONE,
    LINK_MATCHED,
    LINK_PENDING,
    link_gold_to_snapshots,
    load_mapping,
    load_snapshots,
)

REAL_GOLD = ""
REAL_SNAPSHOT = ""

# 真实 Gold / 快照数据集位于仓库之外（历史审计工作区），通过环境变量提供根目录：
#     AI_PROJECT_AUDIT_DATA=<审计数据根目录>
# 未提供或文件缺失时，依赖真实数据的用例跳过 —— 不伪造数据，断言强度不变。
_AUDIT_ROOT = os.environ.get("AI_PROJECT_AUDIT_DATA", "").strip()
if _AUDIT_ROOT:
    REAL_GOLD = str(
        Path(_AUDIT_ROOT) / "implement-evidence-gate-stage14" / "01_GoldDataset_v2_final.jsonl"
    )
    REAL_SNAPSHOT = str(
        Path(_AUDIT_ROOT) / "implement-evidence-gate-stage16E-2"
        / "_runtime_snapshots" / "rag_evidence_snapshots.jsonl"
    )

requires_real_data = pytest.mark.skipif(
    not (REAL_GOLD and REAL_SNAPSHOT
         and Path(REAL_GOLD).exists() and Path(REAL_SNAPSHOT).exists()),
    reason="未提供真实 Gold/快照数据集（设置环境变量 AI_PROJECT_AUDIT_DATA 指向审计数据根目录）",
)


def _snap(qid_suffix, question, *, status="success", gen="success", answer="答", sid=None):
    return {
        "snapshot_id": sid or f"snap{qid_suffix}",
        "request_id": f"rid{qid_suffix}",
        "question": question,
        "status": status,
        "generation_status": gen,
        "answer": answer,
        "evidences": [],
    }


class _G:
    def __init__(self, qid, question):
        self.question_id = qid
        self.question = question


# ---------- 1/2：真实数据读取 ----------

@requires_real_data
def test_load_real_gold():
    records, report = load_gold(REAL_GOLD)
    assert report.ok and len(records) == 54


@requires_real_data
def test_load_real_snapshot():
    snaps = load_snapshots([REAL_SNAPSHOT])
    assert len(snaps) >= 1
    assert all("snapshot_id" in s and "request_id" in s for s in snaps)


# ---------- 3：真实精确关联 ----------

@requires_real_data
def test_real_exact_question_link():
    records, _ = load_gold(REAL_GOLD)
    snaps = load_snapshots([REAL_SNAPSHOT])
    links = link_gold_to_snapshots(records, snaps)
    matched = [l for l in links if l.matched]
    assert len(matched) == 1
    link = matched[0]
    assert link.gold_id == "v2_009"
    assert link.link_basis == BASIS_EXACT_UNIQUE
    assert link.link_confidence == CONF_MEDIUM
    assert link.request_id and link.snapshot_id


# ---------- 4：禁止顺序关联 ----------

def test_no_order_based_linking(tmp_path):
    """快照顺序与 Gold 顺序相反时，绝不能按下标配对。"""
    gold = [_G("g1", "问题一"), _G("g2", "问题二")]
    snaps = [_snap("B", "问题二"), _snap("A", "问题一")]  # 顺序反转
    links = link_gold_to_snapshots(gold, snaps)
    by_id = {l.gold_id: l for l in links}
    assert by_id["g1"].snapshot["snapshot_id"] == "snapA"
    assert by_id["g2"].snapshot["snapshot_id"] == "snapB"


def test_no_fuzzy_linking():
    """仅"相似"（包含/前缀）不算匹配，必须 pending。"""
    gold = [_G("g1", "RAG 分为哪两个阶段")]
    snaps = [_snap("A", "RAG 分为哪两个阶段？")]  # 差一个问号
    links = link_gold_to_snapshots(gold, snaps)
    assert links[0].status == LINK_PENDING
    assert links[0].reason == "no_snapshot_for_question"


# ---------- 5：无法关联 → pending ----------

def test_unmatched_is_pending():
    links = link_gold_to_snapshots([_G("g1", "无快照的问题")], [])
    assert links[0].status == LINK_PENDING
    assert links[0].link_confidence == CONF_NONE


def test_ambiguous_multiple_snapshots_pending():
    gold = [_G("g1", "同一个问题")]
    snaps = [_snap("A", "同一个问题"), _snap("B", "同一个问题")]
    links = link_gold_to_snapshots(gold, snaps)
    assert links[0].status == LINK_PENDING
    assert "ambiguous" in links[0].reason


def test_unusable_snapshot_kept_as_single_candidate():
    """唯一候选但执行失败 → 仍关联，交由 runner 记 system_error。"""
    gold = [_G("g1", "q")]
    snaps = [_snap("A", "q", status="error", gen="not_attempted", answer=None)]
    links = link_gold_to_snapshots(gold, snaps)
    assert links[0].status == LINK_MATCHED
    assert links[0].reason == "snapshot_not_successful"


# ---------- 显式映射 ----------

def test_explicit_mapping_wins(tmp_path):
    gold = [_G("g1", "q")]
    snaps = [_snap("A", "q"), _snap("B", "q")]
    mapping = {"g1": {"gold_id": "g1", "request_id": "ridB"}}
    links = link_gold_to_snapshots(gold, snaps, mapping)
    assert links[0].status == LINK_MATCHED
    assert links[0].link_basis == BASIS_EXPLICIT
    assert links[0].link_confidence == CONF_HIGH
    assert links[0].snapshot["snapshot_id"] == "snapB"


def test_explicit_mapping_missing_snapshot_pending():
    gold = [_G("g1", "q")]
    mapping = {"g1": {"gold_id": "g1", "request_id": "nope"}}
    links = link_gold_to_snapshots(gold, [], mapping)
    assert links[0].status == LINK_PENDING
    assert links[0].reason == "explicit_mapping_snapshot_missing"


def test_load_mapping_rejects_duplicates(tmp_path):
    p = tmp_path / "m.jsonl"
    p.write_text(
        json.dumps({"gold_id": "g1", "request_id": "r1"}) + "\n"
        + json.dumps({"gold_id": "g1", "request_id": "r2"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="gold_id 重复"):
        load_mapping(p)


def test_load_snapshots_rejects_missing_file():
    with pytest.raises(FileNotFoundError):
        load_snapshots(["D:/definitely/not/here.jsonl"])
