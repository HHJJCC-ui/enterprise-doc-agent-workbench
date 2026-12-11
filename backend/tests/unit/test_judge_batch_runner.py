"""Judge 批量评测执行器测试（阶段17）。

覆盖：评分分支 / 状态机 / 断点续跑 / 去重 / dry-run / 上限 / 并发 / 结果文件 / 不污染 RAG。
评分分支用受控合成数据（真实数据结构）；加载与关联用真实文件（见 linker 测试）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.judge.batch_runner import (
    MAX_CONCURRENCY,
    ST_EVALUATED,
    ST_JUDGE_ERROR,
    ST_NEEDS_REVIEW,
    ST_SYSTEM_ERROR,
    ST_UNJUDGEABLE,
    BatchConfig,
    read_results,
    results_path,
    run_batch,
)

QUOTE = "yield 之后的代码不能用来修改返回值。"

# 真实 Gold / 快照数据集位于仓库之外（历史审计工作区），通过环境变量提供根目录：
#     AI_PROJECT_AUDIT_DATA=<审计数据根目录>
# 未提供或文件缺失时，依赖真实数据的用例跳过 —— 不伪造数据，断言强度不变。
_AUDIT_ROOT = os.environ.get("AI_PROJECT_AUDIT_DATA", "").strip()
REAL_GOLD = (
    str(Path(_AUDIT_ROOT) / "implement-evidence-gate-stage14" / "01_GoldDataset_v2_final.jsonl")
    if _AUDIT_ROOT else ""
)
REAL_SNAPSHOT = (
    str(Path(_AUDIT_ROOT) / "implement-evidence-gate-stage16E-2"
        / "_runtime_snapshots" / "rag_evidence_snapshots.jsonl")
    if _AUDIT_ROOT else ""
)

requires_real_data = pytest.mark.skipif(
    not (REAL_GOLD and REAL_SNAPSHOT
         and Path(REAL_GOLD).exists() and Path(REAL_SNAPSHOT).exists()),
    reason="未提供真实 Gold/快照数据集（设置环境变量 AI_PROJECT_AUDIT_DATA 指向审计数据根目录）",
)


# ---------------- 构造真实结构的数据 ----------------

def _gold_line(qid, label="answerable", question=None, answer=None, quotes=None):
    return {
        "question_id": qid,
        "question": question or f"问题-{qid}",
        "gold_label": label,
        "gold_answer": answer or QUOTE,
        "evidence_ids": ["7"] if label != "unanswerable" else [],
        "evidence_quotes": (quotes if quotes is not None else [QUOTE]) if label != "unanswerable" else [],
        "missing_information": ["缺失X"] if label == "partial" else [],
    }


def _snap_line(qid, *, answer="回答", content=QUOTE, status="success", gen="success",
               error_code=None, question=None):
    return {
        "snapshot_id": f"snap-{qid}",
        "request_id": f"rid-{qid}",
        "question": question or f"问题-{qid}",
        "status": status,
        "generation_status": gen,
        "error_code": error_code,
        "answer": answer,
        "model": "fake-model",
        "evidence_count": 1 if content else 0,
        "evidences": ([{
            "rank": 1, "chunk_id": "7", "content": content,
            "prompt_content": f"[来源: fastapi.md]\n{content}",
            "filename": "fastapi.md", "source": "db://documents/46", "file_type": "markdown",
            "page": None, "h1": "H", "h2": "H2", "h3": "",
            "score": 0.7, "bm25_score": None, "rerank_score": 0.98, "metadata": {},
        }] if content else []),
    }


def _write(tmp_path, gold_lines, snap_lines, name="case"):
    gold = tmp_path / f"{name}_gold.jsonl"
    snap = tmp_path / f"{name}_snap.jsonl"
    gold.write_text("\n".join(json.dumps(g, ensure_ascii=False) for g in gold_lines), encoding="utf-8")
    snap.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in snap_lines), encoding="utf-8")
    return str(gold), str(snap)


def _judge(**result):
    base = dict(
        correctness="correct", error_type="none", evidence_assessment="supported",
        refusal_assessment="not_applicable", hallucination_detected=False,
        unsupported_claims=[], reason="理由", needs_human_review=False,
    )
    base.update(result)
    return lambda messages: dict(base)


def _cfg(tmp_path, gold, snap, **kw):
    return BatchConfig(
        gold_path=gold, snapshot_paths=[snap], out_dir=str(tmp_path / "out"),
        run_id=kw.pop("run_id", "run1"), dry_run=kw.pop("dry_run", False),
        model_name="mock-judge", **kw,
    )


# ---------------- 6-8：三类标签评分 ----------------

def test_answerable_evaluated(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g1")], [_snap_line("g1")])
    summary = run_batch(_cfg(tmp_path, g, s), judge=_judge())
    assert summary.evaluated == 1
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["status"] == ST_EVALUATED
    assert row["correctness"] == "correct"
    assert row["score"] == 1.0 and row["score_source"] == "derived"


def test_partial_evaluated(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g2", "partial")], [_snap_line("g2")])
    summary = run_batch(_cfg(tmp_path, g, s), judge=_judge(correctness="partially_correct"))
    assert summary.evaluated == 1
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["gold_label"] == "partial"
    assert row["score"] == 0.5


def test_unanswerable_evaluated(tmp_path):
    g, s = _write(
        tmp_path,
        [_gold_line("g3", "unanswerable", answer="根据现有资料无法回答。")],
        [_snap_line("g3", answer="根据现有资料无法回答", content=None)],
    )
    summary = run_batch(_cfg(tmp_path, g, s), judge=_judge(refusal_assessment="appropriate"))
    assert summary.evaluated == 1


# ---------------- 9-11：错误类型识别 ----------------

def test_false_refusal_detected(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g4")], [_snap_line("g4", answer="无法回答")])
    run_batch(_cfg(tmp_path, g, s), judge=_judge(
        correctness="incorrect", error_type="false_refusal", score=0.0))
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["error_type"] == "false_refusal"


def test_unsupported_answer_detected(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g5")], [_snap_line("g5")])
    run_batch(_cfg(tmp_path, g, s), judge=_judge(
        correctness="incorrect", error_type="unsupported_answer", score=0.0))
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["error_type"] == "unsupported_answer"


def test_hallucination_detected(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g6")], [_snap_line("g6")])
    run_batch(_cfg(tmp_path, g, s), judge=_judge(
        correctness="incorrect", error_type="hallucination",
        hallucination_detected=True, unsupported_claims=["编造点"], score=0.0))
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["hallucination_detected"] is True
    assert row["unsupported_claims"] == ["编造点"]


# ---------------- 12：system_error 不进分母 ----------------

def test_system_error_not_counted_as_normal(tmp_path):
    g, s = _write(
        tmp_path,
        [_gold_line("g7")],
        [_snap_line("g7", status="error", gen="not_attempted", answer=None,
                    error_code="embedding_timeout")],
    )

    def must_not_call(messages):
        raise AssertionError("system_error 不得调用 Judge")

    summary = run_batch(_cfg(tmp_path, g, s), judge=must_not_call)
    assert summary.system_error == 1
    assert summary.evaluated == 0
    assert summary.judge_llm_calls == 0
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["status"] == ST_SYSTEM_ERROR
    assert row["system_error_detail"]["error_code"] == "embedding_timeout"


# ---------------- 13：judge_error ----------------

def test_judge_error_handled(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g8")], [_snap_line("g8")])

    def fail(messages):
        raise RuntimeError("boom")

    summary = run_batch(_cfg(tmp_path, g, s, retries=0), judge=fail)
    assert summary.judge_error == 1
    assert summary.judge_llm_calls == 1
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["status"] == ST_JUDGE_ERROR


def test_judge_retry_counted(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g9")], [_snap_line("g9")])
    calls = {"n": 0}

    def fail(messages):
        calls["n"] += 1
        raise RuntimeError("boom")

    run_batch(_cfg(tmp_path, g, s, retries=2), judge=fail)
    assert calls["n"] == 3  # 1 次 + 2 次重试


# ---------------- 14：unjudgeable 强制人工复核 ----------------

def test_unjudgeable_forces_human_review(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g10")], [_snap_line("g10")])
    run_batch(_cfg(tmp_path, g, s), judge=_judge(correctness="unjudgeable", score=None))
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["status"] == ST_UNJUDGEABLE
    assert row["needs_human_review"] is True


# ---------------- 16：unverifiable 强制人工复核（快照无正文） ----------------

def test_unverifiable_forces_review(tmp_path):
    """有来源但正文缺失 → unverifiable → 强制人工复核（D2 保护在批量链路仍生效）。"""
    g, s = _write(tmp_path, [_gold_line("g11")], [_snap_line("g11", content=None)])
    # 手动把该快照改成"有 1 条证据但 content 为 None"，才能命中 unverifiable（而非 absent）
    snap_path = Path(s)
    rows = [json.loads(l) for l in snap_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows[0]["evidences"] = [{
        "rank": 1, "chunk_id": "7", "content": None, "prompt_content": None,
        "filename": "fastapi.md", "source": "db://documents/46", "file_type": "markdown",
        "page": None, "h1": "", "h2": "", "h3": "",
        "score": None, "bm25_score": None, "rerank_score": None, "metadata": {},
    }]
    snap_path.write_text(json.dumps(rows[0], ensure_ascii=False), encoding="utf-8")

    run_batch(_cfg(tmp_path, g, s), judge=_judge(needs_human_review=False))
    row = read_results(results_path(tmp_path / "out", "run1"))[0]
    assert row["needs_human_review"] is True
    assert row["status"] == ST_NEEDS_REVIEW


# ---------------- 17/18：断点续跑与去重 ----------------

def test_resume_skips_existing(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g12"), _gold_line("g13")],
                  [_snap_line("g12"), _snap_line("g13")])
    cfg = _cfg(tmp_path, g, s, run_id="r")
    first = run_batch(cfg, judge=_judge())
    assert first.evaluated == 2

    second = run_batch(cfg, judge=_judge())
    assert second.skipped_existing == 2
    assert second.evaluated == 2  # 来自历史结果统计
    assert len(read_results(results_path(tmp_path / "out", "r"))) == 2  # 未重复追加


def test_no_double_count(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g14")], [_snap_line("g14")])
    cfg = _cfg(tmp_path, g, s, run_id="r2")
    run_batch(cfg, judge=_judge())
    run_batch(cfg, judge=_judge())
    rows = read_results(results_path(tmp_path / "out", "r2"))
    assert len(rows) == 1


# ---------------- 19：dry-run 不调用 LLM ----------------

def test_dry_run_no_llm(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g15")], [_snap_line("g15")])

    def must_not_call(messages):
        raise AssertionError("dry-run 不得调用 Judge")

    summary = run_batch(_cfg(tmp_path, g, s, dry_run=True), judge=must_not_call)
    assert summary.dry_run is True
    assert summary.planned == 1
    assert summary.judge_llm_calls == 0
    assert not results_path(tmp_path / "out", "run1").exists()


def test_dry_run_without_judge(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g16")], [_snap_line("g16")])
    summary = run_batch(_cfg(tmp_path, g, s, dry_run=True), judge=None)
    assert summary.planned == 1


# ---------------- 20：批量上限 ----------------

def test_limit_applied(tmp_path):
    golds = [_gold_line(f"L{i}") for i in range(5)]
    snaps = [_snap_line(f"L{i}") for i in range(5)]
    g, s = _write(tmp_path, golds, snaps)
    summary = run_batch(_cfg(tmp_path, g, s, limit=2), judge=_judge())
    assert summary.planned == 2
    assert summary.skipped_limit == 3
    assert len(read_results(results_path(tmp_path / "out", "run1"))) == 2


def test_limit_zero(tmp_path):
    g, s = _write(tmp_path, [_gold_line("L0")], [_snap_line("L0")])
    summary = run_batch(_cfg(tmp_path, g, s, limit=0), judge=_judge())
    assert summary.planned == 0


# ---------------- 21：并发限制 ----------------

def test_concurrency_over_max_rejected(tmp_path):
    g, s = _write(tmp_path, [_gold_line("c1")], [_snap_line("c1")])
    with pytest.raises(ValueError, match="concurrency"):
        run_batch(_cfg(tmp_path, g, s, concurrency=MAX_CONCURRENCY + 1), judge=_judge())


def test_concurrency_works(tmp_path):
    golds = [_gold_line(f"C{i}") for i in range(4)]
    snaps = [_snap_line(f"C{i}") for i in range(4)]
    g, s = _write(tmp_path, golds, snaps)
    summary = run_batch(_cfg(tmp_path, g, s, concurrency=2), judge=_judge())
    assert summary.evaluated == 4
    assert len(read_results(results_path(tmp_path / "out", "run1"))) == 4


# ---------------- 22：结果文件可读取 ----------------

def test_results_readable(tmp_path):
    g, s = _write(tmp_path, [_gold_line("g17")], [_snap_line("g17")])
    run_batch(_cfg(tmp_path, g, s), judge=_judge())
    rows = read_results(results_path(tmp_path / "out", "run1"))
    assert len(rows) == 1
    for key in ("gold_id", "question", "gold_label", "status", "request_id",
                "snapshot_id", "correctness", "score", "reason", "judge_prompt_version"):
        assert key in rows[0]
    # 可被 JSON 解析（read_results 内部已 json.loads）


# ---------------- 23：不影响 RAG 业务 ----------------

def test_batch_runner_does_not_touch_rag(monkeypatch):
    """导入/运行 batch_runner 不应触发 RAG 侧任何调用。"""
    import app.judge.batch_runner as BR
    import app.services.rag_service as RS

    assert hasattr(BR, "run_batch")
    assert hasattr(RS, "RagService")  # RAG 模块仍正常
    # batch_runner 不引用 RagService（不共享状态）
    assert "RagService" not in dir(BR)


# ---------------- 真实数据：v2_009 + 真实快照 → supported ----------------

@requires_real_data
def test_real_snapshot_yields_supported_evidence(tmp_path):
    """阶段16C 的 unverifiable 根因：真实快照含正文后应判 supported。"""
    from app.judge.evaluator import assess_evidence_support
    from app.judge.gold_loader import load_gold
    from app.judge.schemas import GoldRecord, JudgeConfig, JudgeInput, RuntimeRecord
    from app.judge.snapshot_linker import load_snapshots, link_gold_to_snapshots
    from app.judge.batch_runner import _build_runtime
    from datetime import datetime, timezone

    records, _ = load_gold(REAL_GOLD)
    links = link_gold_to_snapshots(records, load_snapshots([REAL_SNAPSHOT]))
    link = next(l for l in links if l.gold_id == "v2_009" and l.matched)
    gold = next(r for r in records if r.question_id == "v2_009")

    case = JudgeInput(
        gold=gold, runtime=_build_runtime(link),
        config=JudgeConfig(model_name="m", judge_prompt_version="judge-v1.0",
                           evaluation_time=datetime.now(timezone.utc)),
    )
    assert assess_evidence_support(case) == "supported"
