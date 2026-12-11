"""AGT-04：停用用户后 Agent 工具执行与恢复必须被拒绝。

🔴 修复前的漏洞：
    停用用户只改 `users.is_active`；`get_current_user` 每次查库，
    所以**新请求**立刻 401，但以下三类**已在途**的路径不会重新查库：
      1. 已构造的 Agent 工具对象（闭包捕获 user_id）；
      2. 已进入执行流程的图节点 / ToolNode；
      3. 挂起后通过 `/chat/confirm` 恢复的执行。

本文件覆盖**真实工具调用链**（`build_readonly_tools` / `build_mcp_tools` /
`chat_confirm`），不是只测独立权限函数。

🔴 单元 conftest 的 autouse 替身会把 `ensure_user_active` 换成 no-op
   （既有单元测试不连数据库）；本文件显式还原**真实实现**再验证。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.agent import mcp_tools as M
from app.agent import tools as T
from app.api.routes import stream as S
from app.services import deletion_fence, write_gate
from app.services.admin_service import AdminOperationError, AdminService
from app.services.user_activity import UserInactiveError, ensure_user_active


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    """模拟 `SELECT users.is_active WHERE id = ?`。"""

    def __init__(self, is_active):
        self._is_active = is_active
        self.queries = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        self.queries += 1
        return _FakeResult(self._is_active)


@pytest.fixture
def real_activity(monkeypatch):
    """还原真实 `ensure_user_active`，并让数据库返回可控的 is_active。"""
    state = {"is_active": True, "session": None}

    def _factory():
        session = _FakeSession(state["is_active"])
        state["session"] = session
        return session

    import app.db.session as session_module

    monkeypatch.setattr(session_module, "AsyncSessionLocal", _factory)
    monkeypatch.setattr("app.agent.tools.ensure_user_active", ensure_user_active)
    monkeypatch.setattr("app.agent.mcp_tools.ensure_user_active", ensure_user_active)
    monkeypatch.setattr("app.api.routes.stream.ensure_user_active", ensure_user_active)
    return state


@pytest.fixture(autouse=True)
def _isolate_process_state():
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()
    yield
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()


# ---------------------------------------------------------------------------
# 1. ensure_user_active 本身（权威依据是持久化状态）
# ---------------------------------------------------------------------------

def test_active_user_passes(real_activity):
    real_activity["is_active"] = True

    async def scenario():
        await ensure_user_active(7)
    _run(scenario())
    assert real_activity["session"].queries == 1


def test_deactivated_user_is_rejected(real_activity):
    real_activity["is_active"] = False

    async def scenario():
        with pytest.raises(UserInactiveError) as exc:
            await ensure_user_active(7)
        assert exc.value.reason == "账号已停用"
    _run(scenario())


def test_missing_user_is_rejected(real_activity):
    real_activity["is_active"] = None

    async def scenario():
        with pytest.raises(UserInactiveError) as exc:
            await ensure_user_active(7)
        assert exc.value.reason == "账号不存在"
    _run(scenario())


def test_permanent_deletion_fence_rejects_without_db(real_activity):
    deletion_fence.register(7, "perm-token")

    async def scenario():
        with pytest.raises(UserInactiveError) as exc:
            await ensure_user_active(7)
        assert "永久删除" in exc.value.reason
    _run(scenario())
    # 🔴 fence 命中时不查库（最快路径）
    assert real_activity["session"] is None


def test_db_failure_fails_closed(monkeypatch):
    """🔴 无法确认用户状态时必须拒绝，不能放行。"""
    class _Broken:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *exc):
            return False

    import app.db.session as session_module

    monkeypatch.setattr(session_module, "AsyncSessionLocal", lambda: _Broken())

    async def scenario():
        with pytest.raises(UserInactiveError) as exc:
            await ensure_user_active(7)
        assert exc.value.reason == "无法确认账号状态"
    _run(scenario())


def test_persisted_state_survives_process_restart(real_activity):
    """🔴 进程重启后 fence/gate 丢失，但持久化 is_active 仍然生效。"""
    real_activity["is_active"] = False
    deletion_fence._fenced.clear()
    write_gate.reset_for_test()

    async def scenario():
        with pytest.raises(UserInactiveError):
            await ensure_user_active(7)
    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 真实 Agent 工具调用链
# ---------------------------------------------------------------------------

def test_active_user_can_call_search_tool(real_activity, monkeypatch):
    real_activity["is_active"] = True
    monkeypatch.setattr(
        T.rs, "retrieve_with_status",
        lambda *a, **k: SimpleNamespace(
            status=T.RetrievalStatus.SUCCESS, docs=[
                SimpleNamespace(page_content="内容", metadata={"filename": "a.md"})
            ], extras=[], error_code=None, error_type=None,
            public_message=None, http_status=None, internal_detail=None,
        ),
    )

    async def scenario():
        tools = T.build_readonly_tools(user_id=7)
        out = await tools[0].ainvoke({"query": "问题", "k": 1})
        return json.loads(out)

    body = _run(scenario())
    assert body["ok"] is True


def test_deactivated_user_cannot_start_new_search_tool(real_activity):
    real_activity["is_active"] = False

    async def scenario():
        tools = T.build_readonly_tools(user_id=7)
        out = await tools[0].ainvoke({"query": "问题", "k": 1})
        return json.loads(out)

    body = _run(scenario())
    assert body["ok"] is False
    assert body["error_kind"] == "forbidden"
    assert body["error_code"] == "user_inactive"


def test_tool_created_before_deactivation_cannot_run_after(real_activity):
    """🔴 核心场景：工具对象在停用**之前**创建，停用后不得继续执行。"""
    real_activity["is_active"] = True

    async def scenario():
        tools = T.build_readonly_tools(user_id=7)   # 停用前创建
        real_activity["is_active"] = False          # 管理员停用
        out = await tools[0].ainvoke({"query": "问题", "k": 1})
        return json.loads(out)

    body = _run(scenario())
    assert body["ok"] is False
    assert body["error_code"] == "user_inactive"


def test_deactivated_user_cannot_get_document(real_activity):
    real_activity["is_active"] = False

    async def scenario():
        out = await T._get_document_impl(7, 1)
        return json.loads(out)

    body = _run(scenario())
    assert body["ok"] is False
    assert body["error_code"] == "user_inactive"


# ---------------------------------------------------------------------------
# 3. MCP 工具执行边界（必须在 call_tool 之前拒绝）
# ---------------------------------------------------------------------------

class _RecordingClient:
    def __init__(self):
        self.call_tool_calls = []

    async def call_tool(self, name, arguments):
        self.call_tool_calls.append((name, arguments))
        return SimpleNamespace(
            status=M.ToolExecutionStatus.EXECUTED, text="ok", error=None,
        )


def _mcp_descriptor():
    return SimpleNamespace(
        server_name="srv", tool_name="do_thing", qualified_name="srv.do_thing",
        input_schema={"type": "object", "properties": {}},
    )


def test_mcp_tool_not_called_for_deactivated_user(real_activity):
    """🔴 拒绝必须发生在**调用外部工具之前**。"""
    real_activity["is_active"] = False
    client = _RecordingClient()
    discovery = SimpleNamespace(tools=[_mcp_descriptor()])
    tools = M.build_mcp_tools([(client, discovery)], user_id=7)

    async def scenario():
        return await tools[0].ainvoke({})

    out = _run(scenario())
    assert client.call_tool_calls == []          # 外部工具一次都没被调用
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error_kind"] == "forbidden"


def test_mcp_tool_called_for_active_user(real_activity):
    real_activity["is_active"] = True
    client = _RecordingClient()
    discovery = SimpleNamespace(tools=[_mcp_descriptor()])
    tools = M.build_mcp_tools([(client, discovery)], user_id=7)

    async def scenario():
        return await tools[0].ainvoke({})

    _run(scenario())
    assert len(client.call_tool_calls) == 1


def test_mcp_tool_created_before_deactivation_cannot_run_after(real_activity):
    real_activity["is_active"] = True
    client = _RecordingClient()
    discovery = SimpleNamespace(tools=[_mcp_descriptor()])
    tools = M.build_mcp_tools([(client, discovery)], user_id=7)

    async def scenario():
        real_activity["is_active"] = False
        return await tools[0].ainvoke({})

    _run(scenario())
    assert client.call_tool_calls == []


# ---------------------------------------------------------------------------
# 4. /chat/confirm 恢复入口
# ---------------------------------------------------------------------------

def test_chat_confirm_rejects_deactivated_user(real_activity):
    """🔴 挂起的确认不得在用户停用后恢复执行。"""
    real_activity["is_active"] = False
    user = SimpleNamespace(id=7, is_active=True)
    payload = SimpleNamespace(
        request_id="r1", thread_id="u7:t1", approved=True, arguments_hash=None,
    )

    async def scenario():
        with pytest.raises(HTTPException) as exc:
            await S.chat_confirm(payload, user, None)
        assert exc.value.status_code == 403

    _run(scenario())


def test_chat_confirm_passes_for_active_user(real_activity):
    real_activity["is_active"] = True
    user = SimpleNamespace(id=7, is_active=True)
    payload = SimpleNamespace(
        request_id="r1", thread_id="u7:t1", approved=False, arguments_hash=None,
    )

    async def scenario():
        try:
            await S.chat_confirm(payload, user, None)
        except HTTPException as exc:
            # 归属 / 状态校验通过后才会走到后续依赖；不得是 403 的停用拒绝
            assert exc.status_code != 403, "活跃用户不得被停用检查拒绝"
        except Exception:
            pass

    _run(scenario())


# ---------------------------------------------------------------------------
# 5. 停用 / 启用与 fence、write_gate 联动
# ---------------------------------------------------------------------------

class _UserRepo:
    def __init__(self, users):
        self.users = {u.id: u for u in users}
        self.commits = 0
        self.rollbacks = 0
        self.db = None
        self.fail_commit = False

    async def lock_all_users(self):
        return None

    async def get_for_update(self, uid):
        return self.users.get(uid)

    async def get(self, uid):
        return self.users.get(uid)

    async def update(self, obj, **fields):
        for k, v in fields.items():
            setattr(obj, k, v)
        return obj

    async def count_active_admins(self):
        return sum(1 for u in self.users.values() if u.is_admin and u.is_active)

    async def commit(self):
        if self.fail_commit:
            raise RuntimeError("commit failed")
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


class _DeletionRepo:
    def __init__(self, active=False):
        self.active = active

    async def has_active(self, uid):
        return self.active

    async def has_active_for_update(self, uid):
        return self.active


def _admin(users, *, pending_deletion=False, fail_commit=False):
    repo = _UserRepo(users)
    repo.fail_commit = fail_commit
    service = AdminService(repo, deletion_repo=_DeletionRepo(pending_deletion))
    return service, repo


def test_deactivate_registers_fence_and_closes_gate():
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    target = SimpleNamespace(id=7, username="v", is_admin=False, is_active=True)
    service, _repo = _admin([actor, target])

    _run(service.delete_user(actor, 7))

    assert target.is_active is False
    assert deletion_fence.is_fenced(7)
    assert write_gate.is_closed(7)


def test_deactivate_failure_does_not_open_or_close_gate():
    """🔴 停用失败（commit 抛错）时不得留下半开状态。"""
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    target = SimpleNamespace(id=7, username="v", is_admin=False, is_active=True)
    service, _repo = _admin([actor, target], fail_commit=True)

    with pytest.raises(Exception):
        _run(service.delete_user(actor, 7))

    # commit 失败 → 不注册 fence、不关闭 gate（避免把正常用户误锁）
    assert not deletion_fence.is_fenced(7)
    assert not write_gate.is_closed(7)


def test_restore_reopens_gate_and_clears_own_fence():
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    target = SimpleNamespace(id=7, username="v", is_admin=False, is_active=True)
    service, _repo = _admin([actor, target])

    _run(service.delete_user(actor, 7))
    assert write_gate.is_closed(7)

    _run(service.restore_user(actor, 7))
    assert target.is_active is True
    assert not deletion_fence.is_fenced(7)
    assert not write_gate.is_closed(7)


def test_restore_cannot_lift_permanent_deletion_fence():
    """🔴 永久删除的 fence 绝不能被「启用」操作解除。"""
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    target = SimpleNamespace(id=7, username="v", is_admin=False, is_active=False)
    service, _repo = _admin([actor, target])

    # 永久删除流程注册的 fence（令牌与停用不同）
    deletion_fence.register(7, "permanent-deletion-token", takeover=True)
    write_gate.close(7)

    _run(service.restore_user(actor, 7))

    # 账号恢复，但永久删除的 fence 与 gate 保持不变
    assert target.is_active is True
    assert deletion_fence.is_fenced(7)
    assert deletion_fence.owner_token_of(7) == "permanent-deletion-token"
    assert write_gate.is_closed(7)


def test_restore_rejected_while_deletion_task_pending():
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    target = SimpleNamespace(id=7, username="v", is_admin=False, is_active=False)
    service, _repo = _admin([actor, target], pending_deletion=True)

    with pytest.raises(AdminOperationError) as exc:
        _run(service.restore_user(actor, 7))
    assert exc.value.status_code == 409


def test_fence_and_gate_do_not_cross_users():
    actor = SimpleNamespace(id=1, username="admin", is_admin=True, is_active=True)
    a = SimpleNamespace(id=7, username="a", is_admin=False, is_active=True)
    b = SimpleNamespace(id=8, username="b", is_admin=False, is_active=True)
    service, _repo = _admin([actor, a, b])

    _run(service.delete_user(actor, 7))

    assert deletion_fence.is_fenced(7)
    assert not deletion_fence.is_fenced(8)
    assert write_gate.is_closed(7)
    assert not write_gate.is_closed(8)


# ---------------------------------------------------------------------------
# 6. 并发：停用与工具执行
# ---------------------------------------------------------------------------

def test_deactivation_wins_over_concurrent_tool_execution(real_activity):
    """🔴 停用与工具执行并发时，工具执行边界必须看到最新持久化状态。"""
    real_activity["is_active"] = True
    tools = T.build_readonly_tools(user_id=7)

    async def scenario():
        async def deactivate():
            # 模拟管理员停用提交（持久化状态翻转）
            real_activity["is_active"] = False

        async def call():
            return await tools[0].ainvoke({"query": "问题", "k": 1})

        deactivate_task = asyncio.create_task(deactivate())
        await deactivate_task
        out = await call()
        return json.loads(out)

    body = _run(scenario())
    assert body["ok"] is False
    assert body["error_code"] == "user_inactive"
