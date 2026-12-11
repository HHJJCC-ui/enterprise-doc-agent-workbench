"""Gold 快照采集工具测试（阶段17A）。

全部使用注入式 Mock api_client，**不发起真实 HTTP**、不调用 Judge。
真实 Gold 文件仅只读加载（验证 54 条与已关联/待采集统计）。

时序约定：真实服务在返回响应前写入快照，因此 Mock 客户端在"请求时"追加快照，
plan 阶段看不到它 —— 与生产行为一致。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import scripts.collect_gold_snapshots as C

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


# ---------------- 构造数据 ----------------

def _gold_line(qid, question=None, label="answerable", answer="答案", quotes=None):
    return {
        "question_id": qid,
        "question": question or f"问题-{qid}",
        "gold_label": label,
        "gold_answer": answer,
        "evidence_ids": ["7"] if label != "unanswerable" else [],
        "evidence_quotes": (quotes if quotes is not None else ["证据片段"]) if label != "unanswerable" else [],
        "missing_information": [],
    }


def _snapshot(qid, *, request_id=None, question=None, answer="回答",
              status="success", gen="success", evidences=None):
    return {
        "snapshot_id": f"snap-{qid}",
        "request_id": request_id or f"rid-{qid}",
        "question": question or f"问题-{qid}",
        "status": status,
        "generation_status": gen,
        "answer": answer,
        "model": "fake",
        "evidence_count": 1,
        "evidences": evidences if evidences is not None else [{"rank": 1, "chunk_id": "7", "content": "证据片段"}],
    }


def _write(tmp_path, gold_lines, snap_lines=None, name="c"):
    gold = tmp_path / f"{name}_gold.jsonl"
    gold.write_text("\n".join(json.dumps(g, ensure_ascii=False) for g in gold_lines), encoding="utf-8")
    snap = tmp_path / f"{name}_snap.jsonl"
    rows = snap_lines or []
    # 末尾补换行，避免后续 append 与最后一行粘连
    snap.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )
    return str(gold), str(snap)


def _append(snap_path, snap_line):
    """把一条快照追加到文件（模拟服务端写入）。"""
    with open(snap_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(snap_line, ensure_ascii=False) + "\n")


def _client_writing(snap_path, snap_line, *, answer=None):
    """模拟真实服务：请求时落盘快照，再返回 header request_id + 答案。"""
    def _call(question, k):
        _append(snap_path, snap_line)
        return C.ApiResult(
            http_status=200,
            request_id=snap_line["request_id"],
            answer=answer if answer is not None else snap_line["answer"],
        )
    return _call


def _client_writing_with_answer(snap_path, snap_line, api_answer):
    def _call(question, k):
        _append(snap_path, snap_line)
        return C.ApiResult(http_status=200, request_id=snap_line["request_id"], answer=api_answer)
    return _call


def _client_writing_with_header(snap_path, snap_line, header_request_id, api_answer=None):
    """落盘的快照 request_id 与响应头 request_id 故意不同，用于验证不一致检测。"""
    def _call(question, k):
        _append(snap_path, snap_line)
        return C.ApiResult(
            http_status=200, request_id=header_request_id,
            answer=api_answer if api_answer is not None else snap_line["answer"],
        )
    return _call


def _cfg(tmp_path, gold, snap, **kw):
    return C.CollectionConfig(
        gold_path=gold, snapshot_path=snap, mapping_path=None,
        log_path=str(tmp_path / "log.jsonl"),
        mapping_out=str(tmp_path / "map.jsonl"),
        limit=kw.pop("limit", None),
        max_requests=kw.pop("max_requests", 20),
        delay_seconds=kw.pop("delay_seconds", 0.0),
        retries=kw.pop("retries", 1),
        snapshot_wait_seconds=kw.pop("snapshot_wait_seconds", 0.0),
        dry_run=kw.pop("dry_run", False),
        **kw,
    )


# ---------------- 1. Gold 正确加载 ----------------

@requires_real_data
def test_gold_loads_real_file(tmp_path):
    planned, summary = C.plan_collection(config=C.CollectionConfig(
        gold_path=REAL_GOLD, snapshot_path=str(tmp_path / "none.jsonl"),
        mapping_path=None, log_path=str(tmp_path / "log.jsonl"),
        mapping_out=str(tmp_path / "map.jsonl"), dry_run=True,
    ))
    assert summary.gold_total == 54
    assert summary.pending == 54
    assert len(planned) == 20  # 受默认 max_requests 限制


# ---------------- 2/3. 已关联跳过 / pending 识别 ----------------

@requires_real_data
def test_already_linked_skipped(tmp_path):
    """真实 v2_009 已有快照 → 必须跳过。"""
    cfg = C.CollectionConfig(
        gold_path=REAL_GOLD, snapshot_path=REAL_SNAPSHOT, mapping_path=None,
        log_path=str(tmp_path / "log.jsonl"), mapping_out=str(tmp_path / "map.jsonl"),
        dry_run=True, max_requests=54,
    )
    planned, summary = C.plan_collection(config=cfg)
    assert summary.already_linked == 1
    assert summary.pending == 53
    assert all(g.question_id != "v2_009" for g in planned)


def test_pending_identified(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("a"), _gold_line("b")], [_snapshot("a")])
    planned, summary = C.plan_collection(config=_cfg(tmp_path, gold, snap, dry_run=True))
    assert summary.already_linked == 1
    assert [g.question_id for g in planned] == ["b"]


# ---------------- 4/5. request_id 提取与快照匹配 ----------------

def test_collect_success(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g1")])
    s = _snapshot("g1")
    summary = C.run_collection(config=_cfg(tmp_path, gold, snap),
                               api_client=_client_writing(snap, s))
    assert summary.collected == 1 and summary.failed == 0
    row = C.read_log(tmp_path / "log.jsonl")[0]
    assert row["request_id"] == "rid-g1"
    assert row["snapshot_id"] == "snap-g1"
    assert row["collection_status"] == C.CS_COLLECTED
    mapping = [json.loads(l) for l in (tmp_path / "map.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert mapping[0] == {
        "gold_id": "g1", "request_id": "rid-g1", "snapshot_id": "snap-g1",
        "basis": "collected_via_api_header", "confidence": "high",
        "collected_at": row["collected_at"],
    }


# ---------------- 6. request_id 不匹配 ----------------

def test_request_id_mismatch_fails(tmp_path):
    """快照存在但 request_id 与 header 不同 → 按 header 找不到 → 失败。"""
    gold, snap = _write(tmp_path, [_gold_line("g2")])
    s = _snapshot("g2", request_id="other-rid")
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=_client_writing_with_header(snap, s, "header-rid"),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_SNAPSHOT_MISSING


def test_request_id_mismatch_direct_verify():
    status, reason = C.verify_snapshot(
        gold_question="q", header_request_id="h", api_answer="a",
        snapshot={"request_id": "x", "question": "q"},
    )
    assert status == C.CS_REQUEST_ID_MISMATCH


# ---------------- 7. question 不匹配 ----------------

def test_question_mismatch_fails(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g3", question="原问题")])
    s = _snapshot("g3", question="别的问题")
    summary = C.run_collection(config=_cfg(tmp_path, gold, snap, retries=0),
                               api_client=_client_writing(snap, s))
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_QUESTION_MISMATCH


# ---------------- 8. 快照缺失 ----------------

def test_snapshot_missing_fails(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g4")])
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=lambda q, k: C.ApiResult(200, "rid-x", "答"),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_SNAPSHOT_MISSING


# ---------------- 9. HTTP 失败 ----------------

def test_http_error_recorded(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g5")])
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=lambda q, k: C.ApiResult(503, None, None, error_code="vector_store_unavailable"),
    )
    assert summary.failed == 1
    row = C.read_log(tmp_path / "log.jsonl")[0]
    assert row["collection_status"] == C.CS_API_ERROR
    assert "503" in row["error_reason"]


def test_http_4xx_not_retried(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g6")])
    calls = {"n": 0}

    def client(q, k):
        calls["n"] += 1
        return C.ApiResult(401, None, None)

    C.run_collection(config=_cfg(tmp_path, gold, snap, retries=3), api_client=client)
    assert calls["n"] == 1  # 4xx 不重试


# ---------------- 10. 超时 ----------------

def test_timeout_recorded(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g7")])
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=lambda q, k: C.ApiResult(None, None, None, timed_out=True),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_TIMEOUT


def test_timeout_exception_recorded(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("g8")])

    def raise_timeout(q, k):
        raise TimeoutError

    C.run_collection(config=_cfg(tmp_path, gold, snap, retries=0), api_client=raise_timeout)
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_TIMEOUT


# ---------------- 11/12. 断点续跑与去重 ----------------

def test_resume_skips_collected(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("r1"), _gold_line("r2")])
    s1, s2 = _snapshot("r1"), _snapshot("r2")

    def client(q, k):
        target = s1 if q.endswith("r1") else s2
        _append(snap, target)
        return C.ApiResult(200, target["request_id"], target["answer"])

    cfg = _cfg(tmp_path, gold, snap)
    first = C.run_collection(config=cfg, api_client=client)
    assert first.collected == 2

    calls = {"n": 0}

    def client2(q, k):
        calls["n"] += 1
        return C.ApiResult(200, "rid-r1", "回答")

    second = C.run_collection(config=cfg, api_client=client2)
    assert calls["n"] == 0, "已采集样本不得重复请求"
    assert second.pending == 0


def test_no_duplicate_records(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("d1")])
    s = _snapshot("d1")
    cfg = _cfg(tmp_path, gold, snap)
    C.run_collection(config=cfg, api_client=_client_writing(snap, s))
    C.run_collection(config=cfg, api_client=_client_writing(snap, s))
    assert len(C.read_log(tmp_path / "log.jsonl")) == 1


def test_log_based_dedupe_without_snapshot(tmp_path):
    """采集日志已记 collected（即使快照被移走）也不得重复请求。"""
    gold, snap = _write(tmp_path, [_gold_line("d2")])
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({
        "gold_id": "d2", "question": "问题-d2", "request_id": "rid-d2",
        "snapshot_id": "snap-d2", "collection_status": C.CS_COLLECTED,
        "error_reason": "", "collected_at": "2026-11-30T23:00:00+08:00",
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    calls = {"n": 0}

    def must_not_call(q, k):
        calls["n"] += 1
        return C.ApiResult(200, "rid-d2", "回答")

    _, summary = C.plan_collection(config=_cfg(tmp_path, gold, snap, dry_run=True))
    assert summary.pending == 0, "日志已 collected 的样本必须视为已完成"

    C.run_collection(config=_cfg(tmp_path, gold, snap), api_client=must_not_call)
    assert calls["n"] == 0


# ---------------- 13. dry-run 不发起 HTTP ----------------

def test_dry_run_no_http(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("x1")])

    def must_not_call(q, k):
        raise AssertionError("dry-run 不得发起 HTTP")

    summary = C.run_collection(config=_cfg(tmp_path, gold, snap, dry_run=True),
                               api_client=must_not_call)
    assert summary.http_requests == 0
    assert not (tmp_path / "log.jsonl").exists()


def test_dry_run_without_client(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("x2")])
    summary = C.run_collection(config=_cfg(tmp_path, gold, snap, dry_run=True), api_client=None)
    assert summary.planned == 1


# ---------------- 14. 不调用 Judge ----------------

def test_never_calls_judge(tmp_path, monkeypatch):
    import app.judge.evaluator as E

    def boom(*a, **k):
        raise AssertionError("采集工具不得调用 Judge")

    monkeypatch.setattr(E, "evaluate", boom)
    gold, snap = _write(tmp_path, [_gold_line("j1")])
    s = _snapshot("j1")
    summary = C.run_collection(config=_cfg(tmp_path, gold, snap),
                               api_client=_client_writing(snap, s))
    assert summary.collected == 1
    assert summary.judge_calls == 0


# ---------------- 15. 不修改 Gold ----------------

def test_gold_unchanged(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("k1")])
    s = _snapshot("k1")
    before = Path(gold).read_bytes()
    C.run_collection(config=_cfg(tmp_path, gold, snap), api_client=_client_writing(snap, s))
    assert Path(gold).read_bytes() == before


# ---------------- 16. 不覆盖历史快照 ----------------

def test_existing_snapshot_not_overwritten(tmp_path):
    """已有快照在采集前后逐字节不变（只追加，不改写）。"""
    gold, snap = _write(tmp_path, [_gold_line("k2")], [_snapshot("old", request_id="rid-old")])
    s = _snapshot("k2")
    before = Path(snap).read_bytes()
    C.run_collection(config=_cfg(tmp_path, gold, snap), api_client=_client_writing(snap, s))
    after = Path(snap).read_bytes()
    assert after.startswith(before)
    assert b"rid-old" in after


# ---------------- 17/18. 禁止顺序与相似度关联 ----------------

def test_no_order_based_matching(tmp_path):
    """快照顺序上"该配给 g1"，但问题不同 → 必须失败。"""
    gold, snap = _write(tmp_path, [_gold_line("g1", question="问题A")])
    other = _snapshot("other", question="问题B")
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=_client_writing(snap, other),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_QUESTION_MISMATCH


def test_no_fuzzy_question_match():
    """仅差一个标点也必须失败（不做相似度匹配）。"""
    status, _ = C.verify_snapshot(
        gold_question="RAG 分为哪两个阶段", header_request_id="r", api_answer="a",
        snapshot={"request_id": "r", "question": "RAG 分为哪两个阶段？",
                  "status": "success", "generation_status": "success", "answer": "a",
                  "evidences": []},
    )
    assert status == C.CS_QUESTION_MISMATCH


# ---------------- 附加：空证据 / answer 不一致 / 执行状态异常 ----------------

def test_empty_evidence_recorded_as_is(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("e1", label="unanswerable")])
    s = _snapshot("e1", evidences=[])
    summary = C.run_collection(config=_cfg(tmp_path, gold, snap),
                               api_client=_client_writing(snap, s))
    assert summary.collected == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["evidence_count"] == 0


def test_answer_mismatch_fails(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("e2")])
    s = _snapshot("e2", answer="快照答案")
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=_client_writing_with_answer(snap, s, "API答案不同"),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_ANSWER_MISMATCH


def test_generation_error_fails(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("e3")])
    s = _snapshot("e3", gen="error", answer=None)
    summary = C.run_collection(
        config=_cfg(tmp_path, gold, snap, retries=0),
        api_client=_client_writing_with_answer(snap, s, None),
    )
    assert summary.failed == 1
    assert C.read_log(tmp_path / "log.jsonl")[0]["collection_status"] == C.CS_GENERATION_ERROR


# ---------------- 执行保护 ----------------

def test_limit_and_max_requests(tmp_path):
    golds = [_gold_line(f"L{i}") for i in range(10)]
    gold, snap = _write(tmp_path, golds)
    _, summary = C.plan_collection(config=_cfg(tmp_path, gold, snap, dry_run=True,
                                              limit=5, max_requests=3))
    assert summary.planned == 3
    assert summary.skipped_limit == 2


def test_retries_respected(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("rt")])
    calls = {"n": 0}

    def client(q, k):
        calls["n"] += 1
        return C.ApiResult(503, None, None)

    C.run_collection(config=_cfg(tmp_path, gold, snap, retries=2), api_client=client)
    assert calls["n"] == 3


def test_execute_requires_allow_real_http():
    assert C.main(["--execute", "--limit", "1"]) == 2


def test_negative_retries_rejected(tmp_path):
    gold, snap = _write(tmp_path, [_gold_line("n1")])
    with pytest.raises(ValueError, match="retries"):
        C.run_collection(config=_cfg(tmp_path, gold, snap, retries=-1), api_client=None)
