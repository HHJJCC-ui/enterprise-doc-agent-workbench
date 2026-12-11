"""评估 CLI 入口测试（Task 14 Step 6）。

验证迁移后的三种调用方式都能跑，且参数定义没丢。
只跑 `--help`（不执行评估），因此不需要 Milvus / LLM。
"""
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def test_new_entry_importable() -> None:
    from scripts.run_eval import CONFIGS, main

    assert callable(main)
    assert [name for name, _ in CONFIGS] == [
        "baseline", "rerank_only", "hybrid_only", "rewrite_only", "mmr_only", "all",
    ]


def test_module_entry_help() -> None:
    r = _run("-m", "scripts.run_eval", "--help")
    assert r.returncode == 0, r.stderr[-500:]
    assert "usage: run_eval.py" in r.stdout
    assert "--testset" in r.stdout


def test_file_entry_help() -> None:
    # 直接跑文件也要能 import app.*（sys.path 由脚本自己插入）
    r = _run("scripts/run_eval.py", "--help")
    assert r.returncode == 0, r.stderr[-500:]
    assert "usage: run_eval.py" in r.stdout


def test_legacy_entry_still_works_and_warns() -> None:
    r = _run("-m", "app.eval.run_eval", "--help")
    assert r.returncode == 0, r.stderr[-500:]
    assert "usage: run_eval.py" in r.stdout
    assert "已迁移到 scripts.run_eval" in r.stderr


def test_cli_arguments_unchanged() -> None:
    r = _run("-m", "scripts.run_eval", "--help")
    for flag in ("--testset", "--k", "--user-id", "--configs", "--rounds", "--out"):
        assert flag in r.stdout, f"参数 {flag} 丢失"
