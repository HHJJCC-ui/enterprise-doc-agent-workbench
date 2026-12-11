"""测试全局隔离。

EvidenceSnapshot 默认写入 backend/data/evidence_snapshots。
单元测试若落到真实目录会污染运行时数据，因此在每个测试前把
EVIDENCE_SNAPSHOT_DIR 指向临时目录，并清空进程内默认 store 缓存。

这不是绕过业务逻辑：生产路径仍由 get_default_store() 解析环境变量，
只是把测试的落盘位置重定向到 pytest 的 tmp_path。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.mcp.stdio_policy import STDIO_ALLOWLIST_ENV
from app.rag import evidence_snapshot as _es

_TEST_FAKE_SERVER = (Path(__file__).parent / "support" / "fake_mcp_server.py").resolve()


@pytest.fixture(autouse=True)
def _isolate_evidence_snapshot_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(_es.SNAPSHOT_DIR_ENV, str(tmp_path / "evidence_snapshots"))
    _es.reset_default_store()
    yield
    _es.reset_default_store()


@pytest.fixture(autouse=True)
def _stdio_allowlist_for_tests(monkeypatch):
    """测试用 STDIO Server 的绝对路径白名单。

    这不是关闭安全检查：生产默认白名单仍为空；测试只是提供了
    运维本来就该提供的显式绝对路径配置。专项安全用例会覆盖该 env。
    """
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV,
        f'"{sys.executable}" "{_TEST_FAKE_SERVER}"',
    )
