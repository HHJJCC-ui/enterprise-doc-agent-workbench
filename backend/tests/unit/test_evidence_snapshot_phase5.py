"""第五阶段 HIGH-1：RAG 证据快照的归属、隔离与精确清理。"""
from __future__ import annotations

import json
import threading

import pytest

from app.rag.evidence_snapshot import (
    EvidenceSnapshotStore,
    build_base_snapshot,
    delete_user_snapshots,
    safe_write,
)
from app.services import deletion_fence, write_gate
from app.services.deletion_fence import DeletionFencedError


@pytest.fixture(autouse=True)
def _reset_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


def _snapshot(user_id, request_id):
    snap = build_base_snapshot(
        request_id=request_id, user_id=user_id, question="q", query="q",
    )
    snap["answer"] = "a"
    return snap


def test_snapshot_carries_trusted_user_id(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    assert safe_write(store, _snapshot(11, "r1")) is True
    row = store.read_all()[0]
    assert row["user_id"] == 11
    assert row["request_id"] == "r1"


def test_write_without_user_id_is_refused(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    snap = _snapshot(11, "r1")
    snap.pop("user_id")
    assert safe_write(store, snap) is False
    assert not store.path.exists()


def test_delete_removes_only_target_user(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    for i in range(3):
        safe_write(store, _snapshot(11, f"a{i}"))
    for i in range(2):
        safe_write(store, _snapshot(22, f"b{i}"))

    result = store.delete_for_user(11)
    assert result == {"removed": 3, "kept": 2, "unknown": 0, "corrupt": 0}
    remaining = store.read_all()
    assert {r["user_id"] for r in remaining} == {22}
    assert {r["request_id"] for r in remaining} == {"b0", "b1"}


def test_unknown_and_corrupt_records_are_preserved_and_counted(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(
        json.dumps({"request_id": "legacy", "question": "q"}) + "\n"
        + "{not-json}\n"
        + json.dumps({"request_id": "a", "user_id": 11}) + "\n",
        encoding="utf-8",
    )
    result = delete_user_snapshots(11, path=path)
    # 存在 UNKNOWN/损坏行时：不删任何记录，原文件保持不变（便于人工排查）
    assert result == {"removed": 0, "kept": 1, "unknown": 1, "corrupt": 1}
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3
    assert "legacy" in lines[0] and lines[1] == "{not-json}"


def test_write_rejected_while_deletion_fenced(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    write_gate.close(11)
    deletion_fence.register(11, "owner-token", takeover=True)
    assert safe_write(store, _snapshot(11, "r1")) is False
    assert not store.path.exists()
    with pytest.raises(DeletionFencedError):
        with write_gate.acquire(11):
            pass


def test_concurrent_append_and_delete_do_not_lose_other_users(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    safe_write(store, _snapshot(11, "a0"))
    for i in range(10):
        safe_write(store, _snapshot(22, f"b{i}"))

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        try:
            for i in range(20):
                store.append(_snapshot(22, f"c{i}"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    thread = threading.Thread(target=writer)
    thread.start()
    # 删除 A 与追加 B 并发：锁必须保证不截断 B 的新行
    delete_user_snapshots(11, path=store.path)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []

    rows = store.read_all()
    assert all(r["user_id"] == 22 for r in rows)
    assert len(rows) == 30  # 10 预置 + 20 并发追加，一条都不能丢
    assert not any(r["request_id"].startswith("a") for r in rows)


def test_delete_is_idempotent(tmp_path):
    store = EvidenceSnapshotStore(tmp_path / "s.jsonl")
    safe_write(store, _snapshot(11, "a0"))
    first = delete_user_snapshots(11, path=store.path)
    second = delete_user_snapshots(11, path=store.path)
    assert first["removed"] == 1
    assert second["removed"] == 0
    assert store.read_all() == []


def test_evidence_stage_runs_before_destructive_cleanup():
    from app.models.user_deletion import STAGES
    from app.services.account_deletion_service import _EXTERNAL_STAGES

    assert STAGES.index("evidence") < STAGES.index("milvus")
    assert _EXTERNAL_STAGES[0] == "evidence"
