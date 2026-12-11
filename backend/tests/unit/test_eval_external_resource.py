"""外部测试资源（版权来源未确认的 PDF）判定测试。

覆盖 `scripts/run_eval.py` 的 `split_external_cases` / `plan_external_cases`：

- 未配置 AI_PROJECT_AUDIT_DATA → 依赖外部资源的用例 SKIP（不计入通过）；
- 已配置且资源存在且为合法 PDF → ready（执行原有验证）；
- 已配置但资源缺失 → FAIL；
- 已配置但文件不是合法 PDF → FAIL；
- 评测集不依赖外部资源 → none（全部可运行）。

同时覆盖 `scripts/check_split.py` 的 `_resolve_pdf`：
- 未配置环境变量 → (None, "unconfigured") → 调用方必须 SKIP；
- 已配置但缺失 → 返回确定路径 → 调用方断言存在性 → FAIL；
- 不回退到仓库内被 Git 忽略的本地 PDF。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from scripts.check_split import DEFAULT_PDF_NAME, EXTERNAL_DATA_ENV as SPLIT_ENV
from scripts.check_split import _resolve_pdf
from scripts.run_eval import (
    EXTERNAL_DATA_ENV,
    EXTERNAL_SOURCE_NAME,
    plan_external_cases,
    split_external_cases,
)


def _cases():
    return [
        {"id": "a", "expect_source": "rag.md", "expect_answerable": True},
        {"id": "b", "expect_source": EXTERNAL_SOURCE_NAME, "expect_answerable": True},
        {"id": "c", "expect_source": None, "expect_answerable": False},
    ]


# ---------------- split ----------------

def test_split_separates_external_cases():
    runnable, external = split_external_cases(_cases())
    assert [c["id"] for c in runnable] == ["a", "c"]
    assert [c["id"] for c in external] == ["b"]


# ---------------- plan：四种状态 ----------------

def test_plan_none_when_no_external_cases():
    plan = plan_external_cases([{"id": "a", "expect_source": "rag.md"}], env="")
    assert plan["status"] == "none"
    assert len(plan["runnable"]) == 1
    assert plan["skipped"] == []


def test_plan_skip_when_env_not_configured():
    plan = plan_external_cases(_cases(), env="")
    assert plan["status"] == "skip"
    assert plan["path"] is None
    # 依赖外部资源的用例被跳过，且带明确原因
    assert [s["id"] for s in plan["skipped"]] == ["b"]
    assert EXTERNAL_DATA_ENV in plan["skipped"][0]["reason"]
    # 跳过项不进入可运行集合（不得计为通过）
    assert [c["id"] for c in plan["runnable"]] == ["a", "c"]
    assert "SKIP" in plan["message"]


def test_plan_ready_when_resource_exists(tmp_path):
    pdf = tmp_path / EXTERNAL_SOURCE_NAME
    pdf.write_bytes(b"%PDF-1.4\n%fake but valid header\n")
    plan = plan_external_cases(_cases(), env=str(tmp_path))
    assert plan["status"] == "ready"
    assert plan["skipped"] == []
    assert len(plan["runnable"]) == 3          # 原有验证逻辑：全部用例可运行
    assert Path(plan["path"]).name == EXTERNAL_SOURCE_NAME


def test_plan_ready_via_sample_subdir(tmp_path):
    (tmp_path / "sample").mkdir()
    (tmp_path / "sample" / EXTERNAL_SOURCE_NAME).write_bytes(b"%PDF-1.4\n")
    plan = plan_external_cases(_cases(), env=str(tmp_path))
    assert plan["status"] == "ready"
    assert plan["path"].endswith(f"sample{os.sep}{EXTERNAL_SOURCE_NAME}")


def test_plan_fail_when_configured_but_missing(tmp_path):
    plan = plan_external_cases(_cases(), env=str(tmp_path))
    assert plan["status"] == "fail"
    assert plan["runnable"] == []              # 不得静默跳过
    assert "FAIL" in plan["message"] and "缺失" in plan["message"]


def test_plan_fail_when_not_a_pdf(tmp_path):
    bad = tmp_path / EXTERNAL_SOURCE_NAME
    bad.write_bytes(b"this is not a pdf at all")
    plan = plan_external_cases(_cases(), env=str(tmp_path))
    assert plan["status"] == "fail"
    assert "不是合法的 PDF" in plan["message"]


def test_plan_reads_real_environment(monkeypatch):
    monkeypatch.delenv(EXTERNAL_DATA_ENV, raising=False)
    assert plan_external_cases(_cases())["status"] == "skip"
    monkeypatch.setenv(EXTERNAL_DATA_ENV, "/nonexistent-external-dir")
    assert plan_external_cases(_cases())["status"] == "fail"


# ---------------- check_split._resolve_pdf ----------------

def test_resolve_pdf_unconfigured_returns_none(monkeypatch):
    monkeypatch.delenv(SPLIT_ENV, raising=False)
    path, source = _resolve_pdf(None)
    assert path is None and source == "unconfigured"


def test_resolve_pdf_env_missing_returns_path_for_fail(monkeypatch, tmp_path):
    monkeypatch.setenv(SPLIT_ENV, str(tmp_path))
    path, source = _resolve_pdf(None)
    assert source == "env"
    assert path is not None and not path.exists()   # 调用方断言存在性 → FAIL


def test_resolve_pdf_env_present(monkeypatch, tmp_path):
    (tmp_path / DEFAULT_PDF_NAME).write_bytes(b"%PDF-1.4\n")
    monkeypatch.setenv(SPLIT_ENV, str(tmp_path))
    path, source = _resolve_pdf(None)
    assert source == "env" and path.exists()


def test_resolve_pdf_cli_wins(monkeypatch, tmp_path):
    monkeypatch.setenv(SPLIT_ENV, str(tmp_path))
    cli = tmp_path / "mine.pdf"
    path, source = _resolve_pdf(str(cli))
    assert source == "cli" and path == cli


def test_resolve_pdf_never_falls_back_to_repo_sample(monkeypatch):
    """仓库内被 Git 忽略的本地 PDF 不得被当成公开测试资源。"""
    monkeypatch.delenv(SPLIT_ENV, raising=False)
    path, source = _resolve_pdf(None)
    assert path is None
    assert source == "unconfigured"
