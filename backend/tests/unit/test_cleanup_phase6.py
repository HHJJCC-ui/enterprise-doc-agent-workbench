"""第六阶段：文件/Redis/Evidence 边界安全（真实 tmp_path，外部边界 Fake 明确标注）。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from app.rag import evidence_snapshot as es
from app.services import account_deletion_service as ads


@pytest.fixture(autouse=True)
def _no_gate_state():
    yield


def _run(coro):
    return asyncio.run(coro)


def test_upload_cleanup_keeps_symlink_target_and_outside_sentinel(tmp_path, monkeypatch):
    monkeypatch.setattr(ads, "resolve_upload_dir", lambda: tmp_path)
    user_dir = tmp_path / "11"
    user_dir.mkdir()
    (user_dir / "a.txt").write_text("x", encoding="utf-8")
    other = tmp_path / "22"
    other.mkdir()
    (other / "b.txt").write_text("keep", encoding="utf-8")
    outside = tmp_path.parent / "p6_sentinel.txt"
    outside.write_text("sentinel", encoding="utf-8")
    try:
        link = user_dir / "link_to_outside"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("当前文件系统不支持符号链接")

        cleaner = ads.DefaultExternalCleaner()
        _run(cleaner.delete_files(11, [str(outside)]))

        assert not user_dir.exists()
        assert (other / "b.txt").read_text(encoding="utf-8") == "keep"
        assert outside.exists()                       # 根外哨兵保留
        assert outside.read_text(encoding="utf-8") == "sentinel"
    finally:
        outside.unlink(missing_ok=True)


def test_upload_cleanup_retry_after_rmtree_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(ads, "resolve_upload_dir", lambda: tmp_path)
    user_dir = tmp_path / "33"
    user_dir.mkdir()
    (user_dir / "a.txt").write_text("x", encoding="utf-8")
    calls = []
    original = ads.shutil.rmtree

    def flaky(path, *a, **k):
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeError("isolated file failure")
        return original(path, *a, **k)

    monkeypatch.setattr(ads.shutil, "rmtree", flaky)
    cleaner = ads.DefaultExternalCleaner()
    with pytest.raises(RuntimeError):
        _run(cleaner.delete_files(33, []))
    assert user_dir.exists()
    _run(cleaner.delete_files(33, []))
    assert not user_dir.exists()


class _RaisingRedis:
    async def scan_iter(self, **kwargs):
        raise ConnectionError("isolated redis disconnect")
        yield  # pragma: no cover - 构造异步生成器


def test_redis_connection_failure_is_not_success(monkeypatch):
    async def scenario():
        monkeypatch.setattr("app.core.redis_coordinator.get_client", lambda: _RaisingRedis())
        cleaner = ads.DefaultExternalCleaner()
        with pytest.raises(ConnectionError):
            await cleaner.delete_redis_keys(44)

    _run(scenario())


def test_redis_disabled_returns_unknown(monkeypatch):
    async def scenario():
        monkeypatch.setattr("app.core.redis_coordinator.get_client", lambda: None)
        cleaner = ads.DefaultExternalCleaner()
        assert await cleaner.delete_redis_keys(45) == ads.REDIS_SKIPPED_UNKNOWN

    _run(scenario())


def test_evidence_atomic_replace_failure_keeps_original(tmp_path, monkeypatch):
    store = es.EvidenceSnapshotStore(tmp_path / "s.jsonl")
    es.safe_write(store, es.build_base_snapshot(
        request_id="r1", user_id=55, question="q", query="q",
    ))
    es.safe_write(store, es.build_base_snapshot(
        request_id="r2", user_id=66, question="q", query="q",
    ))
    before = store.path.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("isolated replace failure")

    monkeypatch.setattr(es.os, "replace", boom)
    with pytest.raises(OSError):
        es.delete_user_snapshots(55, path=store.path)
    assert store.path.read_text(encoding="utf-8") == before
    assert {r["user_id"] for r in store.read_all()} == {55, 66}
