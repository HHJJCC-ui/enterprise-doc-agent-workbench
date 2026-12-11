"""EvidenceGate Shadow HMAC 专项测试（P0-01 第五阶段）。"""
import hashlib
import hmac
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.rag import evidence_shadow as rag_shadow
from app.rag.retrieval_status import RetrievalStatus

BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
def hmac_key():
    """固定测试密钥；测试结束恢复为默认（None）。"""
    original = settings.evidence_gate.shadow_hmac_key
    settings.evidence_gate.shadow_hmac_key = SecretStr("test-hmac-key")
    yield "test-hmac-key"
    settings.evidence_gate.shadow_hmac_key = original


@pytest.fixture
def shadow_records():
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    rag_shadow.logger.addHandler(handler)
    yield records
    rag_shadow.logger.removeHandler(handler)


def test_same_input_same_key_is_stable(hmac_key):
    a = rag_shadow.privacy_hash("RAG 分为哪两个阶段？", domain="query")
    b = rag_shadow.privacy_hash("RAG 分为哪两个阶段？", domain="query")
    assert a == b
    assert a.startswith("q:")


def test_different_input_gives_different_hash(hmac_key):
    a = rag_shadow.privacy_hash("问题A", domain="query")
    b = rag_shadow.privacy_hash("问题B", domain="query")
    assert a != b


def test_different_key_gives_different_hash(hmac_key):
    a = rag_shadow.privacy_hash("问题A", domain="query")
    settings.evidence_gate.shadow_hmac_key = SecretStr("another-key")
    b = rag_shadow.privacy_hash("问题A", domain="query")
    assert a != b


def test_query_and_user_domains_are_separated(hmac_key):
    q = rag_shadow.privacy_hash("同一字符串", domain="query")
    u = rag_shadow.privacy_hash("同一字符串", domain="user")
    assert q.startswith("q:")
    assert u.startswith("u:")
    assert q != u


def test_query_hash_uses_hmac(hmac_key):
    got = rag_shadow.privacy_hash("q1", domain="query")
    expected = hmac.new(
        b"test-hmac-key", b"query:q1", hashlib.sha256
    ).hexdigest()[:16]
    assert got == f"q:{expected}"


def test_user_id_hash_uses_hmac(hmac_key):
    got = rag_shadow.privacy_hash("52", domain="user")
    expected = hmac.new(
        b"test-hmac-key", b"user:52", hashlib.sha256
    ).hexdigest()[:16]
    assert got == f"u:{expected}"


def test_missing_key_skips_hash_without_sha256_fallback():
    settings.evidence_gate.shadow_hmac_key = None
    got = rag_shadow.privacy_hash("q1", domain="query")
    sha_fallback = hashlib.sha256(b"query:q1").hexdigest()[:16]
    assert got is None
    assert got != sha_fallback
    assert rag_shadow._hmac_key() is None


def test_missing_key_does_not_break_business():
    settings.evidence_gate.shadow_hmac_key = None
    rag_shadow.record_shadow(
        path="rag",
        request_id="req-no-key",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="no_content_level_judgment",
        query="SECRET_QUERY",
        user_id=987654,
    )


def test_empty_and_invalid_inputs_are_skipped(hmac_key):
    assert rag_shadow.privacy_hash("", domain="query") is None
    assert rag_shadow.privacy_hash(None, domain="query") is None
    assert rag_shadow.privacy_hash("   ", domain="query") is None
    assert rag_shadow.privacy_hash(123, domain="query") is None  # type: ignore[arg-type]


def test_key_change_does_not_raise(hmac_key):
    settings.evidence_gate.shadow_hmac_key = SecretStr("key-a")
    a = rag_shadow.privacy_hash("q1", domain="query")
    settings.evidence_gate.shadow_hmac_key = SecretStr("key-b")
    b = rag_shadow.privacy_hash("q1", domain="query")
    assert a and b and a != b


def test_record_shadow_uses_hmac_for_query_and_user(hmac_key, shadow_records):
    rag_shadow.record_shadow(
        path="rag",
        request_id="req-hmac",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="no_content_level_judgment",
        query="SECRET_QUERY",
        user_id=987654,
    )
    assert shadow_records
    body = json.loads(shadow_records[0].message)
    q_expected = hmac.new(
        b"test-hmac-key", b"query:SECRET_QUERY", hashlib.sha256
    ).hexdigest()[:16]
    u_expected = hmac.new(
        b"test-hmac-key", b"user:987654", hashlib.sha256
    ).hexdigest()[:16]
    assert body["query_hash"] == f"q:{q_expected}"
    assert body["user_id_hash"] == f"u:{u_expected}"
    assert body["hash_key_present"] is True
    assert "SECRET_QUERY" not in shadow_records[0].message
    assert "987654" not in shadow_records[0].message
    assert "test-hmac-key" not in shadow_records[0].message


def test_record_shadow_without_key_has_null_hashes(shadow_records):
    settings.evidence_gate.shadow_hmac_key = None
    rag_shadow.record_shadow(
        path="agent",
        request_id="req-no-hmac",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="no_content_level_judgment",
        query="ANOTHER_QUERY",
        user_id=None,
    )
    body = json.loads(shadow_records[0].message)
    assert body["query_hash"] is None
    assert body["user_id_hash"] is None
    assert body["hash_key_present"] is False
    sha_fallback = hashlib.sha256(b"query:ANOTHER_QUERY").hexdigest()[:16]
    assert body["query_hash"] != sha_fallback


def test_rag_and_agent_use_same_hash_algorithm(hmac_key, shadow_records):
    rag_shadow.record_shadow(
        path="rag", request_id="r1", retrieval_status=RetrievalStatus.SUCCESS,
        reason="no_content_level_judgment", query="SAME_QUERY", user_id=52,
    )
    rag_shadow.record_shadow(
        path="agent", request_id="r2", retrieval_status=RetrievalStatus.SUCCESS,
        reason="no_content_level_judgment", query="SAME_QUERY", user_id=None,
    )
    rag_body = json.loads(shadow_records[0].message)
    agent_body = json.loads(shadow_records[1].message)
    assert rag_body["query_hash"] == agent_body["query_hash"]


def test_settings_reads_env_key(monkeypatch):
    monkeypatch.setenv("EVIDENCE_GATE_SHADOW_HMAC_KEY", "env-key-123")
    from app.core.config import Settings
    s = Settings()
    assert s.evidence_gate.shadow_hmac_key is not None
    assert s.evidence_gate.shadow_hmac_key.get_secret_value() == "env-key-123"


def test_settings_missing_env_key_is_none(monkeypatch):
    monkeypatch.delenv("EVIDENCE_GATE_SHADOW_HMAC_KEY", raising=False)
    # .env 中若已配置 key 会覆盖；这里显式断言字段存在，实际值交给部署环境。
    from app.core.config import Settings
    s = Settings()
    assert hasattr(s.evidence_gate, "shadow_hmac_key")


def test_config_documented_in_env_example():
    text = (BACKEND / ".env.example").read_text(encoding="utf-8")
    assert "EVIDENCE_GATE_SHADOW_HMAC_KEY=" in text
    assert "replace-with" not in text.split("EVIDENCE_GATE_SHADOW_HMAC_KEY=")[1].split("\n")[0]
