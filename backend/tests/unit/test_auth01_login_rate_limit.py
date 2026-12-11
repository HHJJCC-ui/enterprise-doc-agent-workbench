"""AUTH-01：登录安全与暴力破解防护。

🔴 覆盖真实调用路径：FastAPI 应用 + 真实 `/api/v1/auth/login` 路由 +
   真实 `AuthService` + 真实 `LoginRateLimiter`（内存后端 / 伪 Redis 后端）。
   只替换 UserRepository（避免连接数据库）。

不保存 / 不记录明文密码、完整 Token。
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_auth_service
from app.core import login_rate_limit as lrl
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.services.auth_service import AuthService

PASSWORD = "Correct-Passw0rd!"


class FakeUserRepo:
    def __init__(self, users: dict[str, SimpleNamespace]):
        self.users = users

    async def get_by_username(self, username: str):
        return self.users.get(username)


def _user(username: str, *, is_active: bool = True):
    return SimpleNamespace(
        id=1, username=username, password_hash=hash_password(PASSWORD),
        is_active=is_active, is_admin=False,
    )


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    lrl._MEMORY_COUNTS.clear()
    lrl._MEMORY_COOLDOWNS.clear()
    yield
    lrl._MEMORY_COUNTS.clear()
    lrl._MEMORY_COOLDOWNS.clear()


def _client(repo: FakeUserRepo) -> AsyncClient:
    app.dependency_overrides[get_auth_service] = lambda: AuthService(repo)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, username: str, password: str, ip: str = "10.0.0.1"):
    return await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers={"X-Forwarded-For": ip},
    )


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. 正常登录 / 密码错误 / 不存在的账号
# ---------------------------------------------------------------------------

def test_normal_login_succeeds():
    async def scenario():
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            r = await _login(c, "alice", PASSWORD)
        assert r.status_code == 200
        assert r.json()["access_token"]
        assert r.json()["token_type"] == "bearer"
    _run(scenario())


def test_wrong_password_returns_401():
    async def scenario():
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            r = await _login(c, "alice", "wrong-password")
        assert r.status_code == 401
        assert r.json()["detail"] == "用户名或密码错误"
    _run(scenario())


def test_unknown_account_returns_identical_401():
    async def scenario():
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            unknown = await _login(c, "nobody", "whatever")
            wrong = await _login(c, "alice", "wrong-password")
        # 🔴 响应内容必须完全一致，不泄露账号是否存在
        assert unknown.status_code == wrong.status_code == 401
        assert unknown.json() == wrong.json()
    _run(scenario())


def test_inactive_user_returns_same_401():
    async def scenario():
        repo = FakeUserRepo({"alice": _user("alice", is_active=False)})
        async with _client(repo) as c:
            r = await _login(c, "alice", PASSWORD)
        assert r.status_code == 401
        assert r.json()["detail"] == "用户名或密码错误"
    _run(scenario())


# ---------------------------------------------------------------------------
# 2. 阈值 / 冷却 / 恢复
# ---------------------------------------------------------------------------

def test_reaching_threshold_blocks_and_cooldown_expires(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 3)
        monkeypatch.setattr(settings.login_rate_limit, "username_cooldown_seconds", 1)
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            for _ in range(3):
                r = await _login(c, "alice", "bad")
                assert r.status_code == 401
            # 达到阈值 → 冷却中
            blocked = await _login(c, "alice", "bad")
            assert blocked.status_code == 429
            assert blocked.json()["detail"] == "登录尝试过于频繁，请稍后再试"
            assert blocked.headers.get("Retry-After")

            # 冷却期内即使密码正确也拒绝
            still = await _login(c, "alice", PASSWORD)
            assert still.status_code == 429

            # 冷却期过后恢复
            await asyncio.sleep(1.1)
            ok = await _login(c, "alice", PASSWORD)
            assert ok.status_code == 200
    _run(scenario())


def test_blocked_response_does_not_leak_account_existence(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 2)
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            for name in ("alice", "nobody"):
                for _ in range(2):
                    await _login(c, name, "bad")
            a = await _login(c, "alice", "bad")
            b = await _login(c, "nobody", "bad")
        # 存在与不存在的账号得到完全一致的 429
        assert a.status_code == b.status_code == 429
        assert a.json() == b.json()
    _run(scenario())


# ---------------------------------------------------------------------------
# 3. 计数隔离 / IP 维度 / 成功清理
# ---------------------------------------------------------------------------

def test_counters_are_isolated_between_accounts():
    async def scenario():
        repo = FakeUserRepo({"alice": _user("alice"), "bob": _user("bob")})
        async with _client(repo) as c:
            for _ in range(5):
                await _login(c, "alice", "bad")
            blocked = await _login(c, "alice", "bad")
            assert blocked.status_code == 429
            # bob 不受影响
            ok = await _login(c, "bob", PASSWORD)
            assert ok.status_code == 200
    _run(scenario())


def test_ip_dimension_blocks_across_accounts(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 100)
        monkeypatch.setattr(settings.login_rate_limit, "ip_max_failures", 3)
        repo = FakeUserRepo({"alice": _user("alice"), "bob": _user("bob")})
        async with _client(repo) as c:
            await _login(c, "alice", "bad", ip="1.1.1.1")
            await _login(c, "bob", "bad", ip="1.1.1.1")
            await _login(c, "alice", "bad", ip="1.1.1.1")
            blocked = await _login(c, "bob", "bad", ip="1.1.1.1")
            assert blocked.status_code == 429
    _run(scenario())


def test_successful_login_clears_counters(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 3)
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            await _login(c, "alice", "bad")
            await _login(c, "alice", "bad")
            ok = await _login(c, "alice", PASSWORD)
            assert ok.status_code == 200
            # 成功后计数清零：再错 2 次仍不会触发阈值
            await _login(c, "alice", "bad")
            r = await _login(c, "alice", "bad")
            assert r.status_code == 401
    _run(scenario())


def test_forwarded_for_is_not_trusted_by_default():
    """默认不信任 X-Forwarded-For：伪造 IP 不能绕过 IP 维度限制。"""
    async def scenario():
        assert settings.login_rate_limit.trust_forwarded_for is False
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            for i in range(6):
                r = await _login(c, "alice", "bad", ip=f"9.9.9.{i}")
            # 账号维度已超限 → 无论伪造什么 IP 都被拒
            assert r.status_code == 429
    _run(scenario())


# ---------------------------------------------------------------------------
# 4. 并发计数
# ---------------------------------------------------------------------------

def test_concurrent_failures_are_counted_reliably(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 5)
        monkeypatch.setattr(settings.login_rate_limit, "ip_max_failures", 100)
        repo = FakeUserRepo({"alice": _user("alice")})
        async with _client(repo) as c:
            await asyncio.gather(*[_login(c, "alice", "bad") for _ in range(10)])
            blocked = await _login(c, "alice", "bad")
        assert blocked.status_code == 429
    _run(scenario())


# ---------------------------------------------------------------------------
# 5. Redis 后端 / 不可用策略
# ---------------------------------------------------------------------------

class FakeRedis:
    """伪 Redis：验证 Lua 脚本路径被真实调用。"""

    def __init__(self):
        self.keys: dict[str, int] = {}
        self.cooldowns: set[str] = set()
        self.eval_calls = 0
        self.deleted: list[tuple[str, ...]] = []

    async def exists(self, key):
        return 1 if key in self.cooldowns else 0

    async def eval(self, script, numkeys, *args):
        self.eval_calls += 1
        counter_key, cooldown_key = args[0], args[1]
        window, max_failures, cooldown = (int(a) for a in args[2:5])
        if cooldown_key in self.cooldowns:
            return -1
        n = self.keys.get(counter_key, 0) + 1
        self.keys[counter_key] = n
        if n >= max_failures:
            self.cooldowns.add(cooldown_key)
            self.keys.pop(counter_key, None)
            return -1
        return n

    async def delete(self, *keys):
        self.deleted.append(tuple(keys))
        for k in keys:
            self.keys.pop(k, None)
            self.cooldowns.discard(k)
        return len(keys)


def test_redis_backend_uses_atomic_script(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "username_max_failures", 2)
        fake = FakeRedis()
        limiter = lrl.LoginRateLimiter(fake)

        d0 = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d0.blocked is False and d0.backend == "redis"
        await limiter.record_failure(username="alice", ip="1.1.1.1")
        await limiter.record_failure(username="alice", ip="1.1.1.1")
        d1 = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d1.blocked is True and d1.scope == "username"
        assert fake.eval_calls >= 2

        await limiter.reset(username="alice", ip="1.1.1.1")
        d2 = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d2.blocked is False
    _run(scenario())


def test_redis_error_fails_closed():
    async def scenario():
        class Broken:
            async def exists(self, key):
                raise RuntimeError("redis down")

        limiter = lrl.LoginRateLimiter(Broken())
        d = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d.blocked is True
        assert d.backend == "redis_error"
    _run(scenario())


def test_memory_fallback_when_redis_disabled():
    async def scenario():
        limiter = lrl.LoginRateLimiter(None)
        d = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d.backend == "memory"
        assert d.blocked is False
    _run(scenario())


def test_fail_closed_when_fallback_disabled(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "allow_memory_fallback", False)
        limiter = lrl.LoginRateLimiter(None)
        d = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d.blocked is True
        assert d.backend == "unavailable"
    _run(scenario())


def test_limiter_can_be_disabled_explicitly(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings.login_rate_limit, "enabled", False)
        limiter = lrl.LoginRateLimiter(None)
        d = await limiter.is_blocked(username="alice", ip="1.1.1.1")
        assert d.blocked is False
        assert d.backend == "disabled"
    _run(scenario())


# ---------------------------------------------------------------------------
# 6. 时间对齐 / 不记录敏感信息
# ---------------------------------------------------------------------------

def test_timing_equalizer_runs_bcrypt_for_unknown_account():
    """用户不存在时也必须执行一次 bcrypt，避免时间差泄露账号存在性。"""
    async def scenario():
        repo = FakeUserRepo({})
        service = AuthService(repo)
        start = time.perf_counter()
        result = await service.login(SimpleNamespace(username="nobody", password="x"))
        elapsed = time.perf_counter() - start
        assert result is None
        # bcrypt rounds=12 的单次校验远大于 1ms；纯查库返回会是 ~0ms
        assert elapsed > 0.01, f"未知账号返回过快（{elapsed:.4f}s），存在时间差泄露"
    _run(scenario())


def test_counter_keys_do_not_store_plaintext():
    key, cooldown = lrl.LoginRateLimiter._keys("username", "alice")
    assert "alice" not in key
    assert "alice" not in cooldown
    assert len(key.split(":")[-1]) == 32


def test_username_normalization_prevents_case_bypass():
    assert lrl.normalize_username("  Alice  ") == "alice"
    assert lrl.normalize_username("ALICE") == "alice"
    assert lrl.normalize_username(None) == ""
