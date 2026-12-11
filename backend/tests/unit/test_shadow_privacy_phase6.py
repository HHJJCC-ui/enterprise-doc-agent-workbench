"""第六阶段：RAG Shadow 日志隐私审计（真实 payload，不写文件）。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from pydantic import SecretStr

from app.core.config import settings
from app.rag import evidence_shadow as es
from app.rag.retrieval_status import RetrievalStatus


def test_shadow_log_contains_no_raw_user_content(monkeypatch):
    messages: list[str] = []

    class _Logger:
        def info(self, msg, *a, **k):
            messages.append(str(msg))

        def debug(self, *a, **k):
            pass

        def error(self, *a, **k):
            pass

    monkeypatch.setattr(es, "logger", _Logger())
    monkeypatch.setattr(
        settings.evidence_gate, "shadow_hmac_key", SecretStr("test-hmac-key")
    )

    hint = SimpleNamespace(
        sufficiency=SimpleNamespace(value="sufficient"),
        rule_version="v1",
        answer_type="fact",
        answer_slots=[
            SimpleNamespace(
                slot_id="answer",
                slot_type="text",
                required=True,
                status="ok",
                extracted_value="SECRET_ANSWER_FRAGMENT",
                evidence_ids=("rag:abc",),
            )
        ],
    )
    es.record_shadow(
        path="rag",
        request_id="req-001",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="ok",
        query="SECRET_QUESTION_TEXT",
        user_id=987654,
        hint_sufficiency="sufficient",
        hint_rule_version="v1",
        answer_type="fact",
        answer_slots=es._slot_summary(hint),
    )

    assert len(messages) == 1
    raw = messages[0]
    assert "SECRET_QUESTION_TEXT" not in raw
    assert "SECRET_ANSWER_FRAGMENT" not in raw
    assert "987654" not in raw
    assert "test-hmac-key" not in raw
    body = json.loads(raw)
    assert body["request_id"] == "req-001"
    assert body["query_hash"] and body["query_hash"].startswith("q:")
    assert body["user_id_hash"] and body["user_id_hash"].startswith("u:")
    assert body["answer_slots"]
    assert "extracted_value" not in body["answer_slots"][0]


def test_shadow_log_without_key_has_no_hashes(monkeypatch):
    messages: list[str] = []

    class _Logger:
        def info(self, msg, *a, **k):
            messages.append(str(msg))

    monkeypatch.setattr(es, "logger", _Logger())
    monkeypatch.setattr(settings.evidence_gate, "shadow_hmac_key", None)
    es.record_shadow(
        path="rag", request_id="req-002",
        retrieval_status=RetrievalStatus.NO_DOCS, reason="no_docs",
        query="q", user_id=1,
    )
    body = json.loads(messages[0])
    assert body["query_hash"] is None
    assert body["user_id_hash"] is None
    assert body["hash_key_present"] is False
