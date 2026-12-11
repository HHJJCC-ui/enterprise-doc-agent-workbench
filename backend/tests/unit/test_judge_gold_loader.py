"""Gold Loader 单元测试：7 项覆盖。"""
import json
import os
from pathlib import Path

import pytest

from app.judge.gold_loader import load_gold

# 真实 Gold 数据集位于仓库之外（历史审计工作区），通过环境变量提供根目录：
#     AI_PROJECT_AUDIT_DATA=<审计数据根目录>
# 未提供或文件缺失时，依赖真实数据的用例跳过 —— 不伪造数据，断言强度不变。
_AUDIT_ROOT = os.environ.get("AI_PROJECT_AUDIT_DATA", "").strip()
REAL_GOLD = (
    str(Path(_AUDIT_ROOT) / "implement-evidence-gate-stage14" / "01_GoldDataset_v2_final.jsonl")
    if _AUDIT_ROOT else ""
)

requires_real_gold = pytest.mark.skipif(
    not REAL_GOLD or not Path(REAL_GOLD).exists(),
    reason="未提供真实 Gold 数据集（设置环境变量 AI_PROJECT_AUDIT_DATA 指向审计数据根目录）",
)


def _row(qid="q1", label="answerable", **overrides):
    row = {
        "question_id": qid,
        "question": "问题",
        "gold_label": label,
        "gold_answer": "答案",
        "evidence_ids": ["1"],
        "evidence_quotes": ["证据原文"],
        "missing_information": [],
    }
    row.update(overrides)
    return row


def _write(tmp_path, rows):
    path = tmp_path / "gold.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return path


def test_answerable_loaded(tmp_path):
    records, report = load_gold(_write(tmp_path, [_row()]))
    assert len(records) == 1 and report.ok and report.loaded == 1


def test_partial_loaded(tmp_path):
    records, report = load_gold(_write(tmp_path, [_row(label="partial")]))
    assert len(records) == 1 and report.ok


def test_unanswerable_loaded(tmp_path):
    records, report = load_gold(_write(tmp_path, [_row(label="unanswerable", evidence_ids=[], evidence_quotes=[])]))
    assert len(records) == 1 and report.ok


def test_duplicate_question_id_reported(tmp_path):
    _, report = load_gold(_write(tmp_path, [_row(), _row()]))
    assert not report.ok
    assert any("question_id 重复" in e for e in report.errors)


def test_missing_required_field_reported(tmp_path):
    row = _row()
    del row["gold_answer"]
    _, report = load_gold(_write(tmp_path, [row]))
    assert not report.ok
    assert any("字段校验失败" in e for e in report.errors)


def test_illegal_label_reported(tmp_path):
    _, report = load_gold(_write(tmp_path, [_row(label="bogus")]))
    assert not report.ok
    assert any("非法 gold_label" in e for e in report.errors)


def test_conflict_is_unsupported_not_silently_converted(tmp_path):
    records, report = load_gold(_write(tmp_path, [_row(label="conflict")]))
    assert records == []
    assert report.unsupported_labels == {"conflict": 1}
    assert any("unsupported_label" in e for e in report.errors)


@requires_real_gold
def test_real_gold_file_validates(tmp_path):
    """真实正式 Gold：54 条全部可评分，conflict=0。"""
    records, report = load_gold(REAL_GOLD)
    assert report.total_lines == 54
    assert report.loaded == 54
    assert report.ok and report.errors == []
