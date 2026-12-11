"""单元测试的公共替身。

🔴 AGT-04：`ensure_user_active` 在**工具执行边界**查库确认用户状态
（用户存在 / active / 不在永久删除隔离区）。

既有单元测试直接调用 `_search_documents_impl` / `_get_document_impl` /
MCP 工具的 `_run`，没有数据库会话；这里把它们替换成 no-op，
与既有 `_fetch_document` 的替身约定完全一致（不改变任何断言）。

真实行为由 `tests/unit/test_agt04_deactivated_user_tools.py`
（用 Fake Session 验证真实查询与拒绝路径）与隔离库集成测试覆盖。
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _stub_user_activity_for_unit_tests(monkeypatch):
    async def _always_active(user_id):
        return None

    monkeypatch.setattr("app.agent.tools.ensure_user_active", _always_active)
    monkeypatch.setattr("app.agent.mcp_tools.ensure_user_active", _always_active)
    monkeypatch.setattr(
        "app.api.routes.stream.ensure_user_active", _always_active
    )
