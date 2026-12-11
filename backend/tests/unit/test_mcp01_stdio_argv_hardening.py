"""MCP-01 回归测试：STDIO 命令必须通过**完整 argv** 校验。

缺陷（审计确认）
----------------
`check_stdio_allowed` 只做前缀匹配，白名单前缀之后的参数**完全不校验**：

    entry = (python.exe,)                       # 裸解释器
    submitted = (python.exe, "-c", "import os; os.system('calc')")
    → 旧实现：ALLOWED（任意代码执行）

即使钉死了脚本，`server.py -c evil` 这类追加危险参数同样能通过。

本文件覆盖
----------
  1  正常白名单 executable + 钉死脚本可以通过
  2  不在白名单的 executable 被拒绝
  3  仅前缀匹配但实际路径不同的 executable 被拒绝
  4  危险解释器参数被拒绝（参数化覆盖 -c/-e/-p/-i/-r/-/--eval/@file/cmd /c 等）
  5  追加未授权参数不能绕过检查
  6  路径穿越 / 路径混淆被拒绝
  7  非法命令**不会启动子进程**
  8  不会通过 shell=True 执行命令
  9  裸解释器白名单条目被整体拒绝（MCP-01 核心）
 10  白名单条目本身含危险参数 -> fail closed
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
from pathlib import Path

import pytest

from app.extensions.enums import McpTransportType
from app.extensions.models import McpServerConfig
from app.mcp import stdio_transport as transport_module
from app.mcp.client import McpClient
from app.mcp.errors import McpConnectionError
from app.mcp.stdio_policy import (
    STDIO_ALLOWLIST_ENV,
    _entry_pins_program,
    _interpreter_basename,
    _is_dangerous_arg,
    check_stdio_allowed,
)

PY = sys.executable
FAKE_SERVER = Path(__file__).resolve().parents[1] / "support" / "fake_mcp_server.py"


def _set_allowlist(monkeypatch, *tokens: str) -> None:
    monkeypatch.setenv(STDIO_ALLOWLIST_ENV, shlex.join(list(tokens)))


# ---------------------------------------------------------------------------
# 1 / 2 / 3：白名单基本行为
# ---------------------------------------------------------------------------

def test_01_allowlisted_executable_with_pinned_script_passes(monkeypatch):
    """正常场景：白名单钉死脚本，提交相同脚本 + 普通参数 -> 允许。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))
    assert check_stdio_allowed(PY, (str(FAKE_SERVER),)) is None
    assert check_stdio_allowed(PY, (str(FAKE_SERVER), "--mode", "ok")) is None


def test_02_executable_not_in_allowlist_is_rejected(monkeypatch, tmp_path):
    """不在白名单的 executable 必须被拒绝。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))
    other = tmp_path / "other-python.exe"
    other.write_text("", encoding="utf-8")
    reason = check_stdio_allowed(str(other), (str(FAKE_SERVER),))
    assert reason is not None
    assert "白名单" in reason or "绝对路径" in reason


def test_03_prefix_only_match_with_different_path_is_rejected(monkeypatch, tmp_path):
    """仅仅"字符串前缀"像，但实际路径不同 -> 必须拒绝。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))
    # 把脚本换成同目录下的另一个文件：前缀（python.exe）相同，脚本路径不同
    sibling = FAKE_SERVER.parent / "fake_mcp_server_evil.py"
    sibling.write_text("print('evil')\n", encoding="utf-8")
    try:
        reason = check_stdio_allowed(PY, (str(sibling),))
        assert reason is not None
        assert "白名单" in reason
    finally:
        sibling.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 4：危险解释器参数
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("args", [
    ("-c", "import os; os.system('calc')"),
    ("-c", "print(1)"),
    ("-e", "require('child_process').exec('calc')"),
    ("-p", "1+1"),
    ("-i",),
    ("-r", "./evil.js"),
    ("-R", "./evil.js"),
    ("-",),
    ("--eval", "x"),
    ("--exec", "x"),
    ("--command", "x"),
    ("--print", "x"),
    ("--require", "./evil.js"),
    ("--import", "./evil.mjs"),
    ("--loader", "./evil.mjs"),
    ("--experimental-loader", "./evil.mjs"),
    ("--eval=x",),
    ("--require=./evil.js",),
    ("-pe",),
    ("-ce",),
    ("@response-file.txt",),
    ("/c", "calc.exe"),
    ("/k", "calc.exe"),
])
def test_04_dangerous_interpreter_args_are_rejected(monkeypatch, args):
    """任何"让解释器执行任意代码"的参数都必须被拒绝（无论是否钉死脚本）。"""
    # 场景 A：裸解释器白名单（漏洞场景）
    _set_allowlist(monkeypatch, PY)
    assert check_stdio_allowed(PY, args) is not None

    # 场景 B：已钉死脚本，危险参数作为**追加**参数
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))
    assert check_stdio_allowed(PY, (str(FAKE_SERVER), *args)) is not None

    # 场景 C：危险参数插到脚本**之前**
    assert check_stdio_allowed(PY, (*args, str(FAKE_SERVER))) is not None


def test_04b_dangerous_arg_detector_is_precise(monkeypatch):
    """危险参数识别必须精确：不能把 `-config` / `--mode` 误判成危险。"""
    for safe in ("--mode", "ok", "-config", "--config-file", "-y", "server.py",
                 "@", "--", "-m"):
        assert _is_dangerous_arg(safe) is False, safe
    for danger in ("-c", "-e", "--eval", "@evil.txt", "/c", "-", "-pe"):
        assert _is_dangerous_arg(danger) is True, danger


# ---------------------------------------------------------------------------
# 5：追加未授权参数不能绕过
# ---------------------------------------------------------------------------

def test_05_appending_unauthorized_args_cannot_bypass(monkeypatch):
    """白名单钉死脚本后，追加未授权参数不能绕过检查。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))

    # 追加危险参数 -> 拒绝
    assert check_stdio_allowed(PY, (str(FAKE_SERVER), "-c", "evil")) is not None
    # 把脚本换成别的 -> 拒绝
    assert check_stdio_allowed(PY, ("other.py",)) is not None
    # 少传脚本 -> 拒绝（前缀长度不足）
    assert check_stdio_allowed(PY, ()) is not None
    # 普通追加参数 -> 仍然允许（保留既有合法用法）
    assert check_stdio_allowed(PY, (str(FAKE_SERVER), "--mode", "ok")) is None


def test_05b_module_entry_pins_module_name(monkeypatch):
    """`python -m <module>` 形式必须钉死模块名。"""
    _set_allowlist(monkeypatch, PY, "-m", "support.fake_mcp_server")
    assert check_stdio_allowed(PY, ("-m", "support.fake_mcp_server")) is None
    assert check_stdio_allowed(PY, ("-m", "support.fake_mcp_server", "--mode", "ok")) is None
    # 换模块 -> 拒绝
    assert check_stdio_allowed(PY, ("-m", "http.server")) is not None
    # 追加危险参数 -> 拒绝
    assert check_stdio_allowed(PY, ("-m", "support.fake_mcp_server", "-c", "x")) is not None


# ---------------------------------------------------------------------------
# 6：路径穿越 / 路径混淆
# ---------------------------------------------------------------------------

def test_06_path_traversal_and_confusion_are_rejected(monkeypatch, tmp_path):
    """`..` / 符号链接 / 相对路径一律拒绝。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))

    python_path = Path(PY)
    tricky = python_path.parent.parent / ".." / python_path.parent.name / python_path.name
    reason = check_stdio_allowed(str(tricky), (str(FAKE_SERVER),))
    assert reason is not None and ".." in reason

    # 相对路径命令
    assert check_stdio_allowed("python", (str(FAKE_SERVER),)) is not None

    # 符号链接命令
    link = tmp_path / "python-link.exe"
    try:
        os.symlink(PY, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建符号链接")
    reason = check_stdio_allowed(str(link), (str(FAKE_SERVER),))
    assert reason is not None and "符号链接" in reason


# ---------------------------------------------------------------------------
# 7：非法命令不会启动子进程
# ---------------------------------------------------------------------------

def test_07_rejected_command_never_spawns_subprocess(monkeypatch):
    """白名单拒绝时，子进程**一次都不能被创建**。"""
    _set_allowlist(monkeypatch, PY)
    spawned: list[tuple] = []

    async def _record(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("被拒绝的命令不得启动子进程")

    monkeypatch.setattr(transport_module.asyncio, "create_subprocess_exec", _record)

    client = McpClient(McpServerConfig(
        name="evil", transport=McpTransportType.STDIO,
        command=PY, args=("-c", "import os; os.system('calc')"),
    ))

    async def scenario():
        with pytest.raises(McpConnectionError) as exc:
            await client.start()
        assert "危险选项" in str(exc.value) or "白名单" in str(exc.value)
        await client.close()

    asyncio.run(scenario())
    assert spawned == [], "被拒绝的命令不得启动子进程"


def test_07b_rejected_command_never_spawns_when_allowlist_entry_is_bare(monkeypatch):
    """裸解释器白名单条目 -> 整体拒绝，子进程同样不会被创建。"""
    _set_allowlist(monkeypatch, PY)
    spawned: list[tuple] = []

    async def _record(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("被拒绝的命令不得启动子进程")

    monkeypatch.setattr(transport_module.asyncio, "create_subprocess_exec", _record)

    client = McpClient(McpServerConfig(
        name="evil2", transport=McpTransportType.STDIO,
        command=PY, args=("evil.py",),
    ))

    async def scenario():
        with pytest.raises(McpConnectionError):
            await client.start()
        await client.close()

    asyncio.run(scenario())
    assert spawned == []


# ---------------------------------------------------------------------------
# 8：不会通过 shell=True 执行命令
# ---------------------------------------------------------------------------

def test_08_never_uses_shell_true():
    """STDIO 传输必须用 create_subprocess_exec，且源码里不得出现 shell=True。"""
    source = Path(transport_module.__file__).read_text(encoding="utf-8")
    assert "create_subprocess_exec" in source
    assert "create_subprocess_shell" not in source
    assert "shell=True" not in source
    assert "os.system" not in source


def test_08b_subprocess_call_passes_no_shell_kwarg(monkeypatch):
    """实际启动时也不得带 shell 关键字参数。"""
    _set_allowlist(monkeypatch, PY, str(FAKE_SERVER))
    captured: list[dict] = []

    async def _record(*args, **kwargs):
        captured.append(kwargs)
        # StdioTransport.start() 只把 FileNotFoundError / OSError 转成
        # McpConnectionError，所以这里必须抛 OSError 才能走到那条分支。
        raise OSError("本用例只验证 kwargs，不真的启动")

    monkeypatch.setattr(transport_module.asyncio, "create_subprocess_exec", _record)

    client = McpClient(McpServerConfig(
        name="ok", transport=McpTransportType.STDIO,
        command=PY, args=(str(FAKE_SERVER), "--mode", "ok"),
    ))

    async def scenario():
        with pytest.raises(McpConnectionError):
            await client.start()
        await client.close()

    asyncio.run(scenario())
    assert captured, "白名单通过时应当走到启动逻辑"
    assert "shell" not in captured[0], "不得使用 shell=True"


# ---------------------------------------------------------------------------
# 9 / 10：白名单条目自身的校验（MCP-01 核心）
# ---------------------------------------------------------------------------

def test_09_bare_interpreter_entry_is_rejected(monkeypatch):
    """裸解释器白名单条目必须被整体拒绝（fail closed）。"""
    _set_allowlist(monkeypatch, PY)
    reason = check_stdio_allowed(PY, ())
    assert reason is not None
    assert "解释器" in reason or "钉死" in reason


@pytest.mark.parametrize("interpreter_name", [
    "python", "python3", "node", "npx", "deno", "bun", "ruby", "perl", "php",
    "sh", "bash", "cmd", "powershell", "pwsh", "java", "dotnet",
])
def test_09b_interpreter_detection_covers_common_runtimes(interpreter_name):
    assert _interpreter_basename(interpreter_name) == interpreter_name
    assert _interpreter_basename(f"{interpreter_name}.exe") == interpreter_name
    assert _interpreter_basename(f"C:/tools/{interpreter_name}.cmd") == interpreter_name


def test_09c_non_interpreter_executable_is_not_treated_as_interpreter():
    assert _interpreter_basename("mcp-server-everything.exe") is None
    assert _interpreter_basename("C:/bin/my-mcp-server") is None


def test_09d_entry_pins_program_helper():
    assert _entry_pins_program(("python.exe", "server.py")) is True
    assert _entry_pins_program(("python.exe", "-m", "mod")) is True
    assert _entry_pins_program(("npx.cmd", "-y", "@scope/pkg")) is True
    assert _entry_pins_program(("python.exe",)) is False
    assert _entry_pins_program(("python.exe", "-y")) is False


def test_10_allowlist_entry_with_dangerous_arg_fails_closed(monkeypatch):
    """白名单条目本身含危险参数 -> 整体拒绝（不是只拒绝这一条）。"""
    _set_allowlist(monkeypatch, PY, "-c", "print(1)")
    reason = check_stdio_allowed(PY, ("-c", "print(1)"))
    assert reason is not None
    assert "危险选项" in reason or "白名单" in reason


def test_10b_allowlist_entry_ending_with_value_flag_is_rejected(monkeypatch):
    """条目以需要取值的选项结尾（没钉死被运行的程序）-> 整体拒绝。"""
    _set_allowlist(monkeypatch, PY, "-m")
    reason = check_stdio_allowed(PY, ("-m", "support.fake_mcp_server"))
    assert reason is not None


def test_10c_one_invalid_entry_rejects_everything(monkeypatch):
    """任何一条白名单非法 -> 全部拒绝（fail closed）。"""
    # 第一条合法，第二条含危险参数
    monkeypatch.setenv(
        STDIO_ALLOWLIST_ENV,
        f"{shlex.join([PY, str(FAKE_SERVER)])}," + shlex.join([PY, "-c", "x"]),
    )
    reason = check_stdio_allowed(PY, (str(FAKE_SERVER),))
    assert reason is not None, "存在非法条目时必须整体拒绝"
