"""阶段五 AGT-05：SSE 长时间无输出时的心跳保活。

🔴 修复前：单次 LLM 调用可能约 180 秒没有任何字节输出，网关 idle timeout
直接断流，前端表现为"回答中途消失"。

本文件直接驱动真实 `_with_heartbeat` / `_stream`，验证：
  · 长时间没有业务事件时持续发送 SSE comment 心跳；
  · 正常 token 输出不丢失、顺序不变，心跳只出现在事件之间；
  · 心跳是注释帧，不进入 event/data，不会被当成答案；
  · tool / confirm 等业务事件原样透传；
  · 结束事件只出现一次，且之后不再有心跳；
  · 业务异常、客户端取消都能清理后台生产者并停止心跳。
"""
from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from app.api.routes.stream import (
    SSE_HEARTBEAT_SECONDS,
    _stream,
    _with_heartbeat,
    sse,
    sse_comment,
)
from app.core.config import StreamSettings, settings


def _run(coro):
    return asyncio.run(coro)


async def _collect(gen) -> list[str]:
    out: list[str] = []
    async for item in gen:
        out.append(item)
    return out


def _business(frames: list[str]) -> list[str]:
    """去掉心跳，只留业务帧。"""
    return [f for f in frames if f != sse_comment()]


# ---------------------------------------------------------------------------
# 1. 长时间无业务事件 → 持续心跳
# ---------------------------------------------------------------------------

def test_heartbeat_emitted_while_llm_silent():
    async def source():
        yield sse("stage", {"name": "thinking"})
        await asyncio.sleep(0.12)          # 模拟长时间无 token
        yield sse("done", {"elapsed_ms": 1})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    beats = [f for f in frames if f == sse_comment()]
    business = _business(frames)
    assert len(beats) >= 3
    assert business[0] == sse("stage", {"name": "thinking"})
    assert business[-1] == sse("done", {"elapsed_ms": 1})


def test_heartbeat_interval_is_configurable_and_conservative():
    assert settings.stream.heartbeat_seconds == 15.0
    assert SSE_HEARTBEAT_SECONDS == settings.stream.heartbeat_seconds
    # 保守：必须明显小于常见网关的 60s idle timeout。
    assert 0 < SSE_HEARTBEAT_SECONDS <= 30
    assert StreamSettings(heartbeat_seconds=5).heartbeat_seconds == 5
    with pytest.raises(ValidationError):
        StreamSettings(heartbeat_seconds=0)


# ---------------------------------------------------------------------------
# 2-4. token 不丢失、心跳不进入正文
# ---------------------------------------------------------------------------

def test_tokens_not_lost_between_heartbeats():
    tokens = [sse("answer", {"answer": f"t{i}", "sources": [], "model": "m"})
              for i in range(6)]

    async def source():
        for item in tokens:
            yield item
            await asyncio.sleep(0.03)      # 每个 token 之间都会触发心跳

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    assert _business(frames) == tokens     # 业务帧完整、顺序不变
    assert any(f == sse_comment() for f in frames)


def test_heartbeat_is_pure_comment_frame():
    async def source():
        await asyncio.sleep(0.05)
        yield sse("done", {})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    beats = [f for f in frames if f == sse_comment()]
    assert beats
    for beat in beats:
        assert beat == ": ping\n\n"
        assert "event:" not in beat
        assert "data:" not in beat


def test_heartbeat_is_ignored_by_sse_parser():
    """复刻前端 parseSseFrames 的判定：只有 data 的帧才是业务事件。"""
    def parse(buf: str) -> list[str]:
        result = []
        for raw in buf.split("\n\n"):
            event = "message"
            data = ""
            for line in raw.split("\n"):
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
            if data:
                result.append(event)
        return result

    async def source():
        yield sse("answer", {"answer": "正文"})
        await asyncio.sleep(0.05)
        yield sse("done", {})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    assert parse("".join(frames)) == ["answer", "done"]  # 心跳完全不可见


# ---------------------------------------------------------------------------
# 5-6. 结束事件唯一、之后不再有心跳
# ---------------------------------------------------------------------------

def test_done_event_emitted_once_and_last():
    async def source():
        yield sse("answer", {"answer": "a"})
        await asyncio.sleep(0.03)
        yield sse("done", {"elapsed_ms": 9})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    assert sum(1 for f in frames if f.startswith("event: done")) == 1
    assert frames[-1] == sse("done", {"elapsed_ms": 9})


def test_no_heartbeat_after_done():
    async def source():
        yield sse("done", {})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    done_at = frames.index(sse("done", {}))
    assert all(f != sse_comment() for f in frames[done_at + 1:])


# ---------------------------------------------------------------------------
# 7. 业务异常：传播给调用方并清理
# ---------------------------------------------------------------------------

def test_source_exception_propagates_and_cleans_up():
    cleaned: list[bool] = []

    async def source():
        try:
            yield sse("answer", {"answer": "partial"})
            raise RuntimeError("graph boom")
        finally:
            cleaned.append(True)

    async def scenario():
        with pytest.raises(RuntimeError):
            await _collect(_with_heartbeat(source(), interval=0.01))

    _run(scenario())
    assert cleaned == [True]


# ---------------------------------------------------------------------------
# 8. 客户端断开：停止心跳并取消下游任务
# ---------------------------------------------------------------------------

def test_client_cancel_stops_heartbeat_and_source():
    beats: list[str] = []
    finalised: list[bool] = []

    async def source():
        try:
            while True:
                yield sse("stage", {"name": "thinking"})
                await asyncio.sleep(0.02)   # 永不再产生业务事件
        finally:
            finalised.append(True)

    async def scenario():
        async def consume():
            async for item in _with_heartbeat(source(), interval=0.01):
                if item == sse_comment():
                    beats.append(item)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.06)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        snapshot = len(beats)
        await asyncio.sleep(0.06)           # 取消后不应再有心跳
        return snapshot

    snapshot = _run(scenario())
    assert snapshot > 0                     # 取消前确实在发心跳
    assert len(beats) == snapshot           # 取消后停止
    assert finalised == [True]              # 下游生成器被正确收尾


# ---------------------------------------------------------------------------
# 9. tool / confirm 等业务事件原样透传
# ---------------------------------------------------------------------------

def test_tool_and_confirm_events_pass_through_unchanged():
    tool = sse("tool", {"name": "search", "count": 1})
    confirm = sse("confirm", {"tool_name": "mcp__x", "confirmation_required": True})

    async def source():
        yield tool
        await asyncio.sleep(0.03)
        yield confirm
        yield sse("done", {})

    frames = _run(_collect(_with_heartbeat(source(), interval=0.01)))
    assert _business(frames) == [tool, confirm, sse("done", {})]


# ---------------------------------------------------------------------------
# 10. 真实 _stream 包装走同一条心跳路径
# ---------------------------------------------------------------------------

def test_stream_wrapper_uses_heartbeat_pipeline():
    async def source():
        yield sse("answer", {"answer": "ok"})
        yield sse("done", {})

    response = _stream(source())
    assert response.media_type == "text/event-stream"

    async def drain():
        return [chunk async for chunk in response.body_iterator]

    frames = _run(drain())
    assert _business(frames) == [sse("answer", {"answer": "ok"}), sse("done", {})]
