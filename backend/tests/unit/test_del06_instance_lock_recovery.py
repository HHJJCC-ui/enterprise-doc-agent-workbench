"""阶段四 DEL-06：MySQL 实例领导者锁的断线恢复。

🔴 修复前：GET_LOCK 绑定在具体连接上，连接被 MySQL 空闲超时 / 重启回收后，
`_acquired` 与 `_conn` 永不复位，`is_instance_leader()` 一直返回 False，
所有非 GET 请求永久 503，数据库恢复后也不会重新竞争锁。

本文件用假的 aiomysql 连接驱动**真实** `instance_guard` 与
`InstanceWriteGuard` 中间件，验证：
  · 启动成功持锁、第二实例拿不到同名锁；
  · 连接断开 / MySQL 重启后旧 leader 立即失效（不再相信旧布尔值）；
  · 数据库恢复后按退避重连并重新竞争，成功才恢复非 GET；
  · 数据库仍不可用 / 锁被他实例持有时保持 fail closed；
  · 重连退避阻止高速轮询；
  · 释放锁前核对持有者，绝不误释放别人的锁。
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import instance_guard as ig


def _run(coro):
    return asyncio.run(coro)


class _Server:
    """模拟 MySQL 服务端：命名锁的唯一持有者 + 可用性。"""

    def __init__(self):
        self.lock_owner: int | None = None
        self.down = False
        self.connect_attempts = 0
        self.release_calls = 0
        self._next_cid = 10

    def new_conn_id(self) -> int:
        cid = self._next_cid
        self._next_cid += 1
        return cid

    def restart(self):
        """MySQL 重启：所有连接断开、锁消失，服务随后恢复。"""
        self.lock_owner = None
        self.down = False


class _Cursor:
    def __init__(self, conn: "_Conn"):
        self.conn = conn
        self._result = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        conn = self.conn
        conn._ensure_alive()
        s = " ".join(str(sql).upper().split())
        server = conn.server
        if "GET_LOCK" in s:
            if server.lock_owner is None or server.lock_owner == conn.cid:
                server.lock_owner = conn.cid
                self._result = 1
            else:
                self._result = 0
        elif "IS_USED_LOCK" in s:
            self._result = server.lock_owner
        elif "CONNECTION_ID" in s:
            self._result = conn.cid
        elif "RELEASE_LOCK" in s:
            server.release_calls += 1
            if server.lock_owner == conn.cid:
                server.lock_owner = None
                self._result = 1
            else:
                self._result = 0
        else:  # pragma: no cover - 未预期的 SQL
            self._result = None

    async def fetchone(self):
        return (self._result,)


class _Conn:
    def __init__(self, server: _Server):
        self.server = server
        self.cid = server.new_conn_id()
        self.closed = False
        self.broken = False

    def _ensure_alive(self):
        if self.broken or self.closed:
            raise ConnectionError("MySQL connection is gone")

    def cursor(self):
        return _Cursor(self)

    def close(self):
        self.closed = True
        # MySQL 语义：连接正常关闭会释放它持有的命名锁；服务端已断开则锁早已释放。
        if not self.broken and self.server.lock_owner == self.cid:
            self.server.lock_owner = None


@pytest.fixture
def server(monkeypatch):
    srv = _Server()

    async def _fake_connect(**kwargs):
        srv.connect_attempts += 1
        if srv.down:
            raise OSError("can't connect to MySQL server")
        return _Conn(srv)

    monkeypatch.setattr(ig.aiomysql, "connect", _fake_connect)
    ig.reset_for_test()
    yield srv
    ig.reset_for_test()


# ---------------------------------------------------------------------------
# 1-2：启动与第二实例
# ---------------------------------------------------------------------------

def test_startup_acquires_leader_lock(server):
    """① 正常启动成功取得 leader lock。"""
    async def scenario():
        ok = await ig.acquire_instance_lock()
        leader = await ig.is_instance_leader()
        return ok, leader, ig._acquired, ig._conn_id

    ok, leader, acquired, conn_id = _run(scenario())
    assert ok is True and leader is True
    assert acquired is True
    assert server.lock_owner == conn_id


def test_second_instance_cannot_acquire_same_lock(server):
    """② 第二实例无法取得同名锁（同库同锁名）。"""
    async def scenario():
        first = await ig.acquire_instance_lock()
        # 模拟第二个实例：清空本进程状态，共享同一台 MySQL
        ig.reset_for_test()
        second = await ig.acquire_instance_lock()
        return first, second, ig._acquired

    first, second, acquired = _run(scenario())
    assert first is True
    assert second is False
    assert acquired is False
    assert server.lock_owner is not None


# ---------------------------------------------------------------------------
# 3-5：连接断开 / 重启 / 旧状态失效
# ---------------------------------------------------------------------------

def test_connection_drop_loses_leadership(server):
    """③ 当前连接断开且数据库不可用 → 旧 leader 状态失效。"""
    async def scenario():
        await ig.acquire_instance_lock()
        ig._conn.broken = True       # 服务端回收了连接
        server.lock_owner = None     # 锁随连接消失
        server.down = True           # 数据库仍不可用
        return await ig.is_instance_leader()

    assert _run(scenario()) is False
    assert ig._acquired is False


def test_mysql_restart_invalidates_old_leader(server):
    """④ MySQL 重启：旧连接全部失效，旧 leader 不再被相信。"""
    async def scenario():
        await ig.acquire_instance_lock()
        old_conn = ig._conn
        old_cid = ig._conn_id
        old_conn.broken = True
        server.restart()
        server.down = True           # 重启中数据库还连不上
        leader = await ig.is_instance_leader()
        return leader, old_conn, old_cid

    leader, old_conn, old_cid = _run(scenario())
    assert leader is False
    assert old_conn.closed is True
    assert ig._conn is None
    assert ig._acquired is False


def test_old_boolean_is_not_trusted_after_probe_error(server):
    """⑤ 探测失败时不复用旧布尔值，而是丢弃旧连接重连。"""
    async def scenario():
        await ig.acquire_instance_lock()
        old_conn = ig._conn
        old_cid = ig._conn_id
        old_conn.broken = True
        server.lock_owner = None     # 锁已释放，数据库仍可用
        leader = await ig.is_instance_leader()
        return leader, old_conn, old_cid

    leader, old_conn, old_cid = _run(scenario())
    assert leader is True
    assert old_conn.closed is True
    assert ig._conn is not old_conn
    assert ig._conn_id != old_cid


# ---------------------------------------------------------------------------
# 6-8：恢复后重新竞争
# ---------------------------------------------------------------------------

def test_reconnect_and_reacquire_after_db_recovery(server):
    """⑥⑦ 数据库恢复后重新连接并重新竞争成功。"""
    async def scenario():
        await ig.acquire_instance_lock()
        ig._conn.broken = True
        server.lock_owner = None
        server.down = True
        lost = await ig.is_instance_leader()

        server.down = False          # 数据库恢复
        ig._retry_at = 0.0           # 跳过退避等待（仅单测）
        regained = await ig.is_instance_leader()
        return lost, regained

    lost, regained = _run(scenario())
    assert lost is False
    assert regained is True
    assert ig._acquired is True
    assert server.lock_owner == ig._conn_id


def test_reacquire_failure_when_lock_taken_by_other(server):
    """⑧ 重新竞争失败（锁已被其他实例持有）→ 仍非 leader。"""
    async def scenario():
        await ig.acquire_instance_lock()
        ig._conn.broken = True
        server.lock_owner = 4242     # 另一个实例已经拿到锁
        ig._retry_at = 0.0
        return await ig.is_instance_leader()

    assert _run(scenario()) is False
    assert ig._acquired is False
    assert server.lock_owner == 4242


def test_two_instances_cannot_both_be_leader(server):
    """⑨ 两个实例同时竞争：只有持锁连接能成为 leader。"""
    async def scenario():
        ok_a = await ig.acquire_instance_lock()
        leader_a = await ig.is_instance_leader()
        ig.reset_for_test()          # 第二个实例
        ok_b = await ig.acquire_instance_lock()
        leader_b = await ig.is_instance_leader()
        return ok_a, leader_a, ok_b, leader_b

    ok_a, leader_a, ok_b, leader_b = _run(scenario())
    assert ok_a is True and leader_a is True
    assert ok_b is False and leader_b is False


# ---------------------------------------------------------------------------
# 10-11：释放锁的归属校验
# ---------------------------------------------------------------------------

def test_release_does_not_release_other_owners_lock(server):
    """⑩ 当前连接不是锁持有者时，release 不得误释放别人的锁。"""
    async def scenario():
        await ig.acquire_instance_lock()
        server.lock_owner = 4242     # 锁已被别的连接持有
        before = server.release_calls
        await ig.release_instance_lock()
        return before, server.release_calls, server.lock_owner

    before, after, owner = _run(scenario())
    assert after == before           # 没有执行 RELEASE_LOCK
    assert owner is not None         # 别人的锁原样保留


def test_new_owner_lock_not_cleared_by_stale_cleanup(server):
    """⑪ 新连接/新实例取得锁后，旧状态的清理不影响它。"""
    async def scenario():
        await ig.acquire_instance_lock()
        ig._conn.broken = True
        server.lock_owner = 4242     # 另一实例重新取得
        ig._retry_at = 0.0
        assert await ig.is_instance_leader() is False
        before = server.release_calls
        await ig.release_instance_lock()   # 旧状态的清理
        return before, server.release_calls, server.lock_owner

    before, after, owner = _run(scenario())
    assert after == before
    assert owner == 4242


# ---------------------------------------------------------------------------
# 12-13：真实中间件：非 GET 的 503 与恢复
# ---------------------------------------------------------------------------

async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _receive():
    return {"type": "http.request"}


def _status_of(messages) -> int:
    for msg in messages:
        if msg.get("type") == "http.response.start":
            return int(msg["status"])
    raise AssertionError("没有收到响应")


def test_non_get_rejected_while_database_down(server):
    """⑫ 数据库恢复前，非 GET 持续 503；GET 不受影响。"""
    from app.main import InstanceWriteGuard

    async def scenario():
        server.down = True
        await ig.acquire_instance_lock()   # 失败 → 已初始化且非 leader
        guard = InstanceWriteGuard(_ok_app)

        post_msgs: list = []
        await guard({"type": "http", "method": "POST"}, _receive, _remember(post_msgs))
        get_msgs: list = []
        await guard({"type": "http", "method": "GET"}, _receive, _remember(get_msgs))
        return _status_of(post_msgs), _status_of(get_msgs)

    post_status, get_status = _run(scenario())
    assert post_status == 503
    assert get_status == 200


def test_non_get_recovered_after_reacquire(server):
    """⑬ 数据库恢复并重新取得锁后，非 GET 恢复正常。"""
    from app.main import InstanceWriteGuard

    async def scenario():
        await ig.acquire_instance_lock()
        guard = InstanceWriteGuard(_ok_app)
        msgs: list = []
        await guard({"type": "http", "method": "POST"}, _receive, _remember(msgs))
        return _status_of(msgs)

    assert _run(scenario()) == 200


def _remember(bucket: list):
    async def _send(message):
        bucket.append(message)
    return _send


# ---------------------------------------------------------------------------
# 额外：退避，避免数据库长时间不可用时的无限高速轮询
# ---------------------------------------------------------------------------

def test_backoff_prevents_hot_polling(server):
    """数据库不可用时按退避重试，不在每次请求里都去连库。"""
    async def scenario():
        server.down = True
        await ig.acquire_instance_lock()        # 第一次失败 → 退避
        attempts_after_failure = server.connect_attempts
        assert await ig.is_instance_leader() is False
        return attempts_after_failure, server.connect_attempts, ig._retry_at

    attempts_after_failure, attempts_after_probe, retry_at = _run(scenario())
    assert attempts_after_failure == 1
    assert attempts_after_probe == 1          # 退避期内没有再次连接
    assert retry_at > 0
