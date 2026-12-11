"""评测结果落盘测试：不写 Gold，不改历史结果。"""
import json

from app.judge.result_store import append_result, read_results
from app.judge.schemas import JudgeOutput


def _out(qid="q1"):
    return JudgeOutput(
        question_id=qid,
        gold_label="answerable",
        correctness="correct",
        error_type="none",
        score=1.0,
        reason="测试理由",
        judge_model="mock-judge",
        judge_prompt_version="judge-v1.0",
    )


def test_append_and_read(tmp_path):
    path = tmp_path / "nested" / "results.jsonl"
    append_result(path, _out())
    rows = read_results(path)
    assert len(rows) == 1
    assert rows[0]["question_id"] == "q1"
    assert rows[0]["judge_model"] == "mock-judge"
    assert "evaluation_time" in rows[0]


def test_append_does_not_overwrite(tmp_path):
    path = tmp_path / "results.jsonl"
    append_result(path, _out("q1"))
    append_result(path, _out("q2"))
    rows = read_results(path)
    assert [r["question_id"] for r in rows] == ["q1", "q2"]


def test_read_missing_file_returns_empty(tmp_path):
    assert read_results(tmp_path / "none.jsonl") == []


def test_system_error_result_persists(tmp_path):
    path = tmp_path / "results.jsonl"
    out = JudgeOutput(
        question_id="q3", gold_label="unanswerable", result_type="system_error",
        correctness="unjudgeable", error_type="embedding_timeout", score=None,
        system_error_type="embedding_timeout", needs_human_review=True,
    )
    append_result(path, out)
    row = read_results(path)[0]
    assert row["result_type"] == "system_error"
    assert row["score"] is None
    assert json.loads(path.read_text(encoding="utf-8"))["error_type"] == "embedding_timeout"
