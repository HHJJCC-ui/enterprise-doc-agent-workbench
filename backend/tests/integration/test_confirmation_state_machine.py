"""确认状态机的**真实 MySQL** 验证（默认跳过，需 `-m integration`）。

为什么必须是集成测试
--------------------
    CAS 的正确性完全取决于数据库的行级条件更新：
    `UPDATE ... WHERE version = ? AND status = ?` 是否真的只有一个事务成功。
    用假 Service 测，测的是"我以为的语义"，不是 MySQL 的语义。

🔴 所有数据库操作放在**同一个协程**里：
   同一个 AsyncEngine 跨多个 asyncio.run() 复用会报
   'NoneType' object has no attribute 'send'（Windows + aiomysql 特性）。

覆盖：暂停、恢复（含一次性）、取消、超时清理、越权、旧 owner 失效。
"""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.db.session import AsyncSessionLocal, engine
from app.services.idempotency_service import ClaimStatus, IdempotencyService


async def _any_user_id(session) -> int | None:
    return (await session.execute(text("SELECT id FROM users LIMIT 1"))).scalar()


async def _cleanup(session, user_id: int, thread_id: str) -> None:
    await session.execute(
        text("DELETE FROM agent_requests WHERE user_id = :u AND thread_id = :t"),
        {"u": user_id, "t": thread_id},
    )
    await session.execute(
        text("DELETE FROM thread_execution WHERE user_id = :u AND thread_id = :t"),
        {"u": user_id, "t": thread_id},
    )
    await session.commit()


async def _status(session, user_id: int, thread_id: str) -> str:
    return (
        await session.execute(
            text("SELECT status FROM thread_execution WHERE user_id = :u AND thread_id = :t"),
            {"u": user_id, "t": thread_id},
        )
    ).scalar()


@pytest.mark.integration
def test_confirmation_state_machine_on_real_db() -> None:
    async def scenario():
        # 🔴 Windows + aiomysql：连接池绑定在创建它的那个事件循环上。
        #    前一个测试用 asyncio.run 建过池，本测试再建新循环就会报
        #    'NoneType' object has no attribute 'send'。
        #    close=False 只丢弃池、不去关那些属于旧循环的连接。
        await engine.dispose(close=False)
        try:
            return await _run_all()
        finally:
            await engine.dispose(close=False)

    async def _run_all():
        async with AsyncSessionLocal() as session:
            user_id = await _any_user_id(session)
            if user_id is None:
                return "skip"

            results: dict[str, object] = {}

            # ---------------- 场景 1：暂停 → 恢复 → 完成 ----------------
            tid1 = f"u{user_id}:confirm-{uuid4().hex[:8]}"
            rid1 = str(uuid4())
            svc = IdempotencyService(session)

            claimed = await svc.claim(
                user_id=user_id, request_id=rid1, thread_id=tid1, question_hash="h1")
            results["claim"] = claimed.status

            paused = await svc.pause_for_confirmation(
                record_id=claimed.record_id, owner_id=claimed.owner_id,
                version=claimed.version, user_id=user_id,
                thread_id=tid1, request_id=rid1)
            results["pause_ok"] = paused
            results["thread_after_pause"] = await _status(session, user_id, tid1)
            results["request_after_pause"] = (
                await session.execute(
                    text("SELECT status FROM agent_requests WHERE id = :i"),
                    {"i": claimed.record_id})
            ).scalar()

            # 暂停期间别人不能抢这个会话
            other_thread = await svc.claim(
                user_id=user_id, request_id=str(uuid4()), thread_id=tid1, question_hash="h2")
            results["claim_while_awaiting"] = other_thread.status

            resumed = await svc.claim_resume(
                user_id=user_id, request_id=rid1, thread_id=tid1)
            results["resume"] = resumed.status
            results["owner_changed"] = resumed.owner_id != claimed.owner_id
            # 版本号：暂停 +1、恢复 +1，所以是 +2。它是 CAS 的乐观锁，
            # 旧 owner 拿着旧版本号结算必然失败（下面那行验证）。
            results["version_bumped"] = resumed.version == claimed.version + 2
            results["thread_after_resume"] = await _status(session, user_id, tid1)

            # 旧 owner 不能再结算（换 owner 就是为了防这个）
            old_owner_settle = await svc.complete(
                record_id=claimed.record_id, owner_id=claimed.owner_id,
                version=claimed.version, user_id=user_id, thread_id=tid1,
                request_id=rid1, answer="旧执行者", sources=[], model="m")
            results["old_owner_settle"] = old_owner_settle

            done = await svc.complete(
                record_id=resumed.record_id, owner_id=resumed.owner_id,
                version=resumed.version, user_id=user_id, thread_id=tid1,
                request_id=rid1, answer="确认后的答案", sources=[], model="m")
            results["complete"] = done

            # 再次确认：已经是 completed，只能拿到回放，不会再执行
            again = await svc.claim_resume(
                user_id=user_id, request_id=rid1, thread_id=tid1)
            results["resume_after_complete"] = again.status
            results["replay_answer"] = (again.replay or {}).get("answer")

            await _cleanup(session, user_id, tid1)

            # ---------------- 场景 2：拒绝 → cancelled ----------------
            tid2 = f"u{user_id}:confirm-{uuid4().hex[:8]}"
            rid2 = str(uuid4())
            c2 = await svc.claim(user_id=user_id, request_id=rid2,
                                 thread_id=tid2, question_hash="h3")
            await svc.pause_for_confirmation(
                record_id=c2.record_id, owner_id=c2.owner_id, version=c2.version,
                user_id=user_id, thread_id=tid2, request_id=rid2)

            results["cancel_ok"] = await svc.cancel_pending(
                user_id=user_id, request_id=rid2, thread_id=tid2, reason="用户取消")
            results["thread_after_cancel"] = await _status(session, user_id, tid2)
            results["request_after_cancel"] = (
                await session.execute(
                    text("SELECT status FROM agent_requests WHERE id = :i"),
                    {"i": c2.record_id})
            ).scalar()

            # 取消之后再确认：必须拒绝，不能执行
            late = await svc.claim_resume(user_id=user_id, request_id=rid2, thread_id=tid2)
            results["resume_after_cancel"] = late.status

            # 会话已释放，可以正常开始新一轮
            fresh = await svc.claim(user_id=user_id, request_id=str(uuid4()),
                                    thread_id=tid2, question_hash="h4")
            results["claim_after_cancel"] = fresh.status
            await _cleanup(session, user_id, tid2)

            # ---------------- 场景 3：超时 → 自动清理 ----------------
            tid3 = f"u{user_id}:confirm-{uuid4().hex[:8]}"
            rid3 = str(uuid4())
            c3 = await svc.claim(user_id=user_id, request_id=rid3,
                                 thread_id=tid3, question_hash="h5")
            await svc.pause_for_confirmation(
                record_id=c3.record_id, owner_id=c3.owner_id, version=c3.version,
                user_id=user_id, thread_id=tid3, request_id=rid3)

            # 把截止时间改到过去，模拟"用户一直没确认"
            await session.execute(
                text("UPDATE agent_requests SET lease_expires_at = NOW() - INTERVAL 10 MINUTE "
                     "WHERE id = :i"), {"i": c3.record_id})
            await session.commit()

            # 超时后确认必须失败
            expired = await svc.claim_resume(user_id=user_id, request_id=rid3, thread_id=tid3)
            results["resume_expired"] = expired.status
            results["thread_after_expire"] = await _status(session, user_id, tid3)

            # 超时清理后会话可用
            after = await svc.claim(user_id=user_id, request_id=str(uuid4()),
                                    thread_id=tid3, question_hash="h6")
            results["claim_after_expire"] = after.status
            await _cleanup(session, user_id, tid3)

            # ---------------- 场景 4：越权确认 ----------------
            tid4 = f"u{user_id}:confirm-{uuid4().hex[:8]}"
            rid4 = str(uuid4())
            c4 = await svc.claim(user_id=user_id, request_id=rid4,
                                 thread_id=tid4, question_hash="h7")
            await svc.pause_for_confirmation(
                record_id=c4.record_id, owner_id=c4.owner_id, version=c4.version,
                user_id=user_id, thread_id=tid4, request_id=rid4)

            stranger = await svc.claim_resume(
                user_id=user_id + 999999, request_id=rid4, thread_id=tid4)
            results["stranger_resume"] = stranger.status

            # thread_id 不匹配也不能恢复
            wrong_thread = await svc.claim_resume(
                user_id=user_id, request_id=rid4, thread_id=tid4 + "-x")
            results["wrong_thread"] = wrong_thread.status
            await _cleanup(session, user_id, tid4)

            return results

    results = asyncio.run(scenario())
    if results == "skip":
        pytest.skip("库里没有用户，无法验证确认状态机")

    # ---- 场景 1 ----
    assert results["claim"] is ClaimStatus.CLAIMED
    assert results["pause_ok"] is True
    assert results["thread_after_pause"] == "awaiting_confirmation"
    assert results["request_after_pause"] == "awaiting_confirmation"
    assert results["claim_while_awaiting"] is ClaimStatus.THREAD_BUSY
    assert results["resume"] is ClaimStatus.CLAIMED
    assert results["owner_changed"] is True          # 恢复后换执行者
    assert results["version_bumped"] is True
    assert results["thread_after_resume"] == "processing"
    assert results["old_owner_settle"] is False      # 旧 owner 失效
    assert results["complete"] is True
    assert results["resume_after_complete"] is ClaimStatus.COMPLETED
    assert results["replay_answer"] == "确认后的答案"   # 不会再执行第二次

    # ---- 场景 2 ----
    assert results["cancel_ok"] is True
    assert results["thread_after_cancel"] == "idle"
    assert results["request_after_cancel"] == "cancelled"
    assert results["resume_after_cancel"] is ClaimStatus.CANCELLED
    assert results["claim_after_cancel"] is ClaimStatus.CLAIMED

    # ---- 场景 3 ----
    assert results["resume_expired"] is ClaimStatus.FAILED
    assert results["thread_after_expire"] == "idle"
    assert results["claim_after_expire"] is ClaimStatus.CLAIMED

    # ---- 场景 4 ----
    assert results["stranger_resume"] is ClaimStatus.CONFLICT
    assert results["wrong_thread"] is ClaimStatus.CONFLICT
