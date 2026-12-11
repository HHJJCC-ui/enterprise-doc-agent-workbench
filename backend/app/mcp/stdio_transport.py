"""STDIO 传输：通过本地子进程的标准输入输出与 MCP Server 通信。

协议形态
--------
    stdin  ：客户端 → 服务端，每行一个 JSON-RPC 消息（换行分隔）
    stdout ：服务端 → 客户端，同样是每行一个 JSON-RPC 消息
    stderr ：服务端的日志，**不是协议内容**

🔴 三个必须处理好的坑（都是真实会死锁/泄漏的）
    1. **stderr 必须持续排空**
       如果 `stderr=PIPE` 却没人读，子进程日志写满管道缓冲区（Windows 约 4KB）
       就会阻塞在 write 上，连带 stdout 也不再产出 —— 整个连接假死。
       所以专门起一个任务把 stderr 读走（只保留最后几行用于报错）。
    2. **stdout EOF 要唤醒所有等待者**
       子进程崩溃时 stdout 直接 EOF，正在 `await` 的请求会永远挂住。
       读循环退出时必须把所有 pending future 置为异常。
    3. **关闭要"先礼后兵"**
       先关 stdin 让对端读到 EOF 自行退出；超时再 kill。
       只 kill 不关 stdin，子进程可能来不及清理临时文件。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any

from app.mcp.errors import McpConnectionError, McpProtocolError, McpTimeoutError
from app.mcp.protocol import decode
from app.mcp.stdio_policy import build_stdio_child_env
from app.mcp.transport import BaseTransport

# 关闭时给子进程的自我退出时间
_SHUTDOWN_TIMEOUT = 3.0
# stderr 只保留最后 N 行，避免无限增长
_STDERR_TAIL = 20


class StdioTransport(BaseTransport):
    """用子进程的 stdin/stdout 跑 JSON-RPC。"""

    def __init__(
        self,
        command: str,
        args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        *,
        cwd: str | None = None,
    ) -> None:
        self._command = command
        self._args = tuple(args)
        self._env = dict(env or {})
        self._cwd = cwd

        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._closed = False

    # ------------------------------------------------------------------ 属性

    @property
    def stderr_tail(self) -> str:
        """子进程最近输出的 stderr（用于异常信息，不对外暴露）。"""
        return "\n".join(self._stderr_tail)

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self) -> int | None:
        """子进程退出码；仍在运行或从未启动时为 None。

        测试用它证明 close() 之后子进程确实退出了（没有泄漏）。
        """
        return self._proc.returncode if self._proc is not None else None

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        if self._proc is not None:
            return

        # 🔴 只注入最小基础环境 + 明确透传项 + 运维显式 env
        child_env = build_stdio_child_env(self._env)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._command,
                *self._args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env,
                cwd=self._cwd,
            )
        except FileNotFoundError as exc:
            raise McpConnectionError(f"找不到 MCP 启动命令：{self._command}") from exc
        except OSError as exc:
            raise McpConnectionError(f"启动 MCP 子进程失败：{exc}") from exc

        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def close(self) -> None:
        """关闭连接。可重复调用，不抛异常。"""
        if self._closed:
            return
        self._closed = True

        proc = self._proc
        # 1) 先关 stdin，让对端读到 EOF
        if proc is not None and proc.stdin is not None:
            try:
                if not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:  # noqa: BLE001 - 关闭阶段不抛
                pass

        # 2) 等它自己退，超时才 kill
        if proc is not None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=_SHUTDOWN_TIMEOUT)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_SHUTDOWN_TIMEOUT)
                except asyncio.TimeoutError:
                    pass

        # 3) 取消后台任务
        for task in (self._reader_task, self._stderr_task):
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                pass

        self._fail_pending(McpConnectionError("MCP 连接已关闭"))

    # ------------------------------------------------------------------ 发送

    async def send_request(self, message: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None:
            raise McpConnectionError("MCP 子进程尚未启动")

        message_id = message.get("id")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[message_id] = future
        try:
            await self._write(message)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise McpTimeoutError(f"等待 MCP 响应超时（{timeout}s）") from exc
        finally:
            # 无论成功/超时/异常都要摘掉，否则字典会随请求数无限增长
            self._pending.pop(message_id, None)

    async def send_notification(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise McpConnectionError("MCP 子进程尚未启动")
        await self._write(message)

    async def _write(self, message: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise McpConnectionError(
                f"MCP 子进程已退出，无法写入：{self.stderr_tail[-300:]}"
            ) from exc

    # ------------------------------------------------------------------ 接收

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break  # EOF：子进程退出
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = decode(text)
                except McpProtocolError:
                    # 单行坏数据不能打断整条连接
                    continue

                message_id = message.get("id")
                future = self._pending.get(message_id)
                if future is not None and not future.done():
                    future.set_result(message)
                # 没有 id = 通知；id 不在 pending = 迟到的响应或服务端请求，当前阶段忽略
        finally:
            self._fail_pending(
                McpConnectionError(
                    f"MCP 子进程已退出（stderr：{self.stderr_tail[-300:] or '无'}）"
                )
            )

    async def _drain_stderr(self) -> None:
        """持续排空 stderr，防止管道写满导致子进程阻塞。"""
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
                    del self._stderr_tail[:-_STDERR_TAIL]
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 排空失败不影响主流程
            pass

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()
