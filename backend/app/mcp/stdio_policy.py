"""STDIO MCP 的命令准入与最小子进程环境。

准入设计（MCP-01 加固）
------------------------------------
    使用 `MCP_STDIO_ALLOWED_COMMANDS` 的 argv 前缀格式，但收紧为四条规则：

      1. 白名单项与提交命令的**第一个 token 必须是绝对路径**，且不能是符号链接
         （`..` / `.` 一律拒绝，避免身份混淆）；
      2. **任何参数都不得是"让解释器执行任意代码"的危险选项**
         （`-c` / `-e` / `-p` / `-r` / `-i` / `-` / `--eval` / `--require` /
         `--import` / `--loader` / `@response-file` / `cmd /c` 等）。
         白名单项与提交参数**都要过这一关**，白名单项非法 -> 全部拒绝（fail closed）；
      3. **可执行文件是解释器时，白名单项必须钉死被运行的程序**
         （至少有一个非选项参数：脚本路径 / `-m` 模块名 / npm 包名）。
         裸 `python` / 裸 `node` / `npx -y` 这类条目一律拒绝 ——
         否则 `python -c "<任意代码>"`、`python evil.py`、`python -m evil` 都能通过；
      4. 白名单前缀必须**逐 token 精确匹配**；前缀之后的额外参数
         只能传给**已被钉死的那个程序**，并且同样要过第 2 条的危险参数检查。

    🔴 第 2/3 条是 MCP-01 的核心：旧实现只做前缀匹配，
       白名单前缀之后的参数完全不校验，裸解释器 + `-c` 即可任意代码执行。

    白名单项中的路径类参数会被解析为真实路径；无法解析的 token（如 npm 包名）
    按字面比较。

最小子进程环境
--------------
    `StdioTransport` 不再无条件继承父进程全部环境变量，只注入：
      - 运行必需的少量基础变量（PATH / SystemRoot / TEMP 等）；
      - `MCP_STDIO_PASSTHROUGH_ENV` 明确列出的变量名；
      - 运维在 `MCP_SERVERS_JSON` 中显式给出的 env（管理页/JSON 文件禁止写入）。

    🔴 这不是沙箱：通过白名单的命令仍以服务进程权限运行。
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import Path
from typing import Mapping

logger = logging.getLogger(__name__)

STDIO_ALLOWLIST_ENV = "MCP_STDIO_ALLOWED_COMMANDS"
STDIO_PASSTHROUGH_ENV = "MCP_STDIO_PASSTHROUGH_ENV"

_SEPARATOR = ","
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 让常见 MCP Server 能启动的最小基础环境（不注入任意密钥）
_BASE_ENV_NAMES = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "LANG", "LC_ALL",
)

# ---------------------------------------------------------------------------
# MCP-01：危险参数与解释器识别
# ---------------------------------------------------------------------------

# 这些可执行文件（去扩展名、小写）能从参数或 stdin 取得要执行的代码，
# 因此白名单条目必须钉死"被运行的程序"，不能只登记解释器本身。
_INTERPRETER_BASENAMES = frozenset({
    "python", "python2", "python3", "pythonw", "py", "pypy",
    "node", "nodejs", "npx", "npm", "bun", "bunx", "deno", "tsx", "ts-node",
    "ruby", "perl", "php", "lua", "tclsh", "Rscript",
    "sh", "bash", "zsh", "dash", "ksh", "fish",
    "cmd", "powershell", "pwsh",
    "java", "dotnet", "mono",
})

# 会让解释器执行任意代码 / 任意脚本的参数（大小写不敏感精确匹配）。
# `-` 表示从 stdin 读脚本；`/c` `/k` 是 cmd 的执行开关。
_DANGEROUS_ARGS = frozenset({
    "-", "-c", "-e", "-p", "-i", "-r", "-R",
    "--eval", "--exec", "--command", "--print", "--interactive",
    "--require", "--import", "--loader",
    "--experimental-loader", "--experimental-network-imports",
    "--experimental-strip-types",
    "/c", "/k", "/r",
})

# 短选项连写：-pe / -ce / -er 之类（只由危险短选项组成）
_DANGEROUS_SHORT_CLUSTER = re.compile(r"^-[cepriR]{2,}$")
# 长选项带值：--eval=code / --require=./evil.js
_DANGEROUS_LONG_VALUE = re.compile(r"^(--[a-z0-9-]+)=")
# 响应文件：@file 会被部分运行时展开成参数或脚本
_RESPONSE_FILE = re.compile(r"^@.+$")

# 需要后续取值的选项；白名单项以它结尾说明"没钉死被运行的程序"
_VALUE_REQUIRED_FLAGS = frozenset({
    "-m", "-c", "-e", "-p", "-r", "-R", "-i",
    "--eval", "--exec", "--command", "--print",
    "--require", "--import", "--loader", "--experimental-loader",
})

_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")


def _is_dangerous_arg(token: str) -> bool:
    """该参数是否可能让解释器执行任意代码 / 任意脚本。"""
    raw = str(token).strip()
    if not raw:
        return False
    low = raw.lower()
    if low in _DANGEROUS_ARGS:
        return True
    if _DANGEROUS_SHORT_CLUSTER.match(low):
        return True
    if _RESPONSE_FILE.match(raw):
        return True
    matched = _DANGEROUS_LONG_VALUE.match(low)
    if matched and matched.group(1) in _DANGEROUS_ARGS:
        return True
    return False


def _interpreter_basename(command: str) -> str | None:
    """可执行文件名命中已知解释器时返回其规范化名字，否则返回 None。"""
    name = Path(str(command)).name
    if not name:
        return None
    stem = name
    for suffix in _EXECUTABLE_SUFFIXES:
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    stem = stem.lower()
    return stem if stem in _INTERPRETER_BASENAMES else None


def _is_option_token(token: str) -> bool:
    """是否以 `-` 或 `/` 开头的选项（Windows 的 cmd 用 `/c` 形式）。"""
    raw = str(token).strip()
    return raw.startswith("-") or (os.name == "nt" and raw.startswith("/"))


def _entry_pins_program(entry: tuple[str, ...]) -> bool:
    """白名单项是否钉死了"被运行的程序"（至少有一个非选项参数）。"""
    return any(not _is_option_token(token) for token in entry[1:])



def stdio_allowlist() -> tuple[tuple[str, ...], ...]:
    """读取白名单；每项按 shell 词法拆分，但**不执行**任何 shell。"""
    raw = (os.getenv(STDIO_ALLOWLIST_ENV) or "").strip()
    if not raw:
        return ()
    entries: list[tuple[str, ...]] = []
    for chunk in raw.split(_SEPARATOR):
        try:
            tokens = tuple(shlex.split(chunk.strip()))
        except ValueError:
            logger.warning("STDIO 白名单存在无法解析的条目")
            return ()
        if tokens:
            entries.append(tokens)
    return tuple(entries)


def _lookup_env(name: str) -> str | None:
    if name in os.environ:
        return os.environ[name]
    if os.name == "nt":
        lowered = name.lower()
        for key, value in os.environ.items():
            if key.lower() == lowered:
                return value
    return None


def passthrough_env_names() -> frozenset[str]:
    """解析允许传给子进程的父进程变量名；任一非法项导致全部不注入。"""
    raw = (os.getenv(STDIO_PASSTHROUGH_ENV) or "").strip()
    if not raw:
        return frozenset()
    names: set[str] = set()
    for token in raw.split(_SEPARATOR):
        name = token.strip()
        if not _ENV_NAME_PATTERN.match(name):
            logger.warning("STDIO 环境变量透传名单存在非法项，已忽略全部透传配置")
            return frozenset()
        names.add(name)
    return frozenset(names)


def build_stdio_child_env(explicit_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """构造子进程环境：基础变量 + 明确透传 + 运维显式 env。"""
    child: dict[str, str] = {}
    for name in _BASE_ENV_NAMES:
        value = _lookup_env(name)
        if value is not None:
            child[name] = value
    for name in passthrough_env_names():
        value = _lookup_env(name)
        if value is not None:
            child[name] = value
    # 🔴 固定子进程 IO 编码，避免中文输出在不同 locale 下变成乱码
    child["PYTHONIOENCODING"] = "utf-8"
    if explicit_env:
        child.update(dict(explicit_env))
    return child


def _path_like(token: str) -> bool:
    separators = {os.sep}
    if os.altsep:
        separators.add(os.altsep)
    return any(sep in token for sep in separators) or Path(token).is_absolute()


def _canonical_path(token: str, *, must_exist: bool) -> str | None:
    """规范化路径；拒绝符号链接、`..` 与非绝对路径。"""
    path = Path(token)
    if not path.is_absolute():
        return None
    if path.is_symlink():
        return None
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return None
    # `..` / `.` 会让 resolve() 与原始写法不同，统一拒绝，避免身份混淆
    if str(resolved) != str(path):
        return None
    if must_exist and not resolved.is_file():
        return None
    return str(resolved)


def _normalize_arg(token: str) -> str | None:
    if not _path_like(token):
        return token
    # 符号链接参数一律拒绝，防止运行时替换目标脚本
    if Path(token).is_symlink():
        return None
    try:
        resolved = Path(token).resolve(strict=False)
    except OSError:
        return None
    # 已存在的路径类参数用真实路径比较；不存在的按字面（npm 包名等）
    if resolved.exists():
        if str(resolved) != str(Path(token)):
            return None
        return str(resolved)
    return token


def _compare(a: str, b: str) -> bool:
    return a.lower() == b.lower() if os.name == "nt" else a == b


def check_stdio_allowed(command: str, args: tuple[str, ...] | list[str]) -> str | None:
    """检查 STDIO 配置是否在白名单内；返回 None 表示允许。

    🔴 MCP-01：四条规则全部满足才放行（见模块 docstring）：
        1. 命令与白名单项都必须是已存在的绝对路径、非符号链接、不含 `..`；
        2. **任何参数都不得是危险选项**（`-c` / `-e` / `-m` 之外的代码执行开关、
           `@response-file`、`cmd /c` 等）—— 白名单项与提交参数都要过这一关；
        3. **可执行文件是解释器时，白名单项必须钉死被运行的程序**；
        4. 白名单前缀逐 token 精确匹配；前缀之后的额外参数只能传给被钉死的程序，
           并且同样要过第 2 条。

    任何白名单项非法 -> 全部拒绝（fail closed）。
    拒绝信息只说明"哪一类规则被违反"，不回显白名单内容或具体路径。
    """
    allowlist = stdio_allowlist()
    if not allowlist:
        return (
            f"服务端未配置可信 STDIO 命令白名单（{STDIO_ALLOWLIST_ENV}），"
            "管理接口暂不允许添加 STDIO Server；请联系运维预先登记"
        )

    canonical_command = _canonical_path(str(command).strip(), must_exist=True)
    if canonical_command is None:
        return (
            "服务端 STDIO 白名单要求：命令必须是已存在的绝对路径，"
            "且不能是符号链接或包含 .."
        )

    # ---- 规则 2（提交侧）：参数不得包含危险选项 ----
    normalized_args: list[str] = []
    for arg in args:
        raw = str(arg)
        if _is_dangerous_arg(raw):
            return (
                "STDIO 参数包含会让解释器执行任意代码的危险选项，"
                "已拒绝（该参数不会进入子进程）"
            )
        normalized = _normalize_arg(raw)
        if normalized is None:
            return "STDIO 参数包含不允许的符号链接或无法解析的路径"
        normalized_args.append(normalized)
    submitted = (canonical_command, *normalized_args)

    # ---- 第一遍：校验**全部**白名单条目 ----
    # 🔴 必须先全部校验再匹配：任何一条非法 -> 整体拒绝（fail closed）。
    #    如果边校验边匹配，一条合法条目先命中就会直接放行，
    #    后面那条含危险参数的非法条目永远不会被发现。
    prepared: list[tuple[str, ...]] = []
    for entry in allowlist:
        entry_command = _canonical_path(entry[0], must_exist=True)
        if entry_command is None:
            return "服务端 STDIO 白名单包含非法命令（必须是绝对路径且非符号链接）"

        # ---- 规则 2（白名单侧）：条目本身也不得包含危险选项 ----
        for arg in entry[1:]:
            if _is_dangerous_arg(arg):
                return (
                    f"服务端 STDIO 白名单（{STDIO_ALLOWLIST_ENV}）包含会让解释器"
                    "执行任意代码的危险选项，已整体拒绝；请改为登记被运行的脚本 / 模块 / 包"
                )

        entry_args: list[str] = []
        for arg in entry[1:]:
            normalized = _normalize_arg(arg)
            if normalized is None:
                return "服务端 STDIO 白名单包含非法参数路径"
            entry_args.append(normalized)

        # ---- 规则 3：解释器必须钉死被运行的程序 ----
        interpreter = _interpreter_basename(entry_command)
        if interpreter is not None:
            prefix_tokens = (entry_command, *entry_args)
            if not _entry_pins_program(prefix_tokens):
                return (
                    f"服务端 STDIO 白名单（{STDIO_ALLOWLIST_ENV}）登记了解释器"
                    f"（{interpreter}）但没有钉死被运行的脚本 / 模块 / 包，"
                    "已整体拒绝；裸解释器条目会允许任意代码执行"
                )
            if entry_args and entry_args[-1].lower() in _VALUE_REQUIRED_FLAGS:
                return (
                    f"服务端 STDIO 白名单（{STDIO_ALLOWLIST_ENV}）条目以需要取值的选项结尾，"
                    "没有钉死被运行的程序，已整体拒绝"
                )

        prepared.append((entry_command, *entry_args))

    # ---- 第二遍：前缀逐 token 精确匹配 ----
    # 额外参数（submitted 超出 prefix 的部分）已在上面过完规则 2，
    # 它们只会作为 argv 传给**被钉死的那个程序**，不会回到解释器。
    for prefix in prepared:
        if len(submitted) >= len(prefix) and all(
            _compare(left, right) for left, right in zip(submitted, prefix)
        ):
            return None

    # 不回显白名单具体内容（可能含部署路径）
    return "该 STDIO 命令不在服务端白名单内，请联系运维登记"
