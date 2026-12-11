"""动态 MCP Server 配置的持久化（JSON 文件）。

为什么不进数据库
----------------
    本阶段只增加"配置"一类数据，不值得为它加一张表 + Alembic 迁移：
      - 数据量是"个位数到几十条"，没有并发写压力；
      - 与既有做法一致（`MCP_SERVERS_JSON` 就是 JSON，`SKILL_ROOT` 就是目录）；
      - 配置属于"部署期数据"，不是业务实体，进库反而要处理多实例同步。

不存密钥（硬约束）
------------------
    文件里只允许出现**环境变量名**（`auth.token_env` / `headers_env`），
    绝不出现令牌本身。`mcp_config.py` 会拒绝 `auth` 里的未知字段，
    本模块再额外拒绝 stdio 的 `env`（那只能由运维在 MCP_SERVERS_JSON 配）。

并发
----
    - 同一进程内：同一配置文件使用 threading.RLock，避免事件循环内并发
      读-改-写交错；
    - 跨进程：使用配置文件旁边的稳定 lock 文件（fcntl/msvcrt）；
    - 写入仍用"唯一临时文件 + fsync + os.replace"。
    多进程文件锁只覆盖完整的读-改-写事务；list 这类只读接口依赖
    os.replace 的原子性，不会读到半个 JSON。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, TypeVar

from app.core.storage import resolve_mcp_config_path
from app.extensions.mcp_config import validate_mcp_server
from app.extensions.models import McpServerConfig

logger = logging.getLogger(__name__)

MCP_SERVERS_FILE_ENV = "MCP_SERVERS_FILE"

# 默认：DATA_ROOT/mcp_servers.json（DATA_ROOT 未配置时为 backend/data）
DEFAULT_CONFIG_PATH = resolve_mcp_config_path()

_FILE_VERSION = 1
# 等待其它 Worker 释放配置文件锁的上限；不给运维增加复杂配置面。
DEFAULT_LOCK_TIMEOUT = 5.0


class ConfigStoreError(RuntimeError):
    """配置文件损坏或无法写入。

    🔴 损坏时**不覆盖**：宁可让管理接口报错，也不能把运维手写的配置冲掉。
    """


class ConfigFileState(StrEnum):
    """配置文件的真实状态；不可把错误归类成“空配置”。"""

    NOT_FOUND = "not_found"
    VALID_EMPTY = "valid_empty"
    VALID_CONFIG = "valid_config"
    CORRUPT_JSON = "corrupt_json"
    INVALID_ENCODING = "invalid_encoding"
    READ_ERROR = "read_error"
    WRITE_ERROR = "write_error"
    LOCK_TIMEOUT = "lock_timeout"


class ConfigStateError(ConfigStoreError):
    """配置文件处于不可服务状态（损坏 / 编码错误 / 读错误）。"""

    def __init__(self, kind: ConfigFileState, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class ConfigLockTimeoutError(ConfigStateError):
    """等待跨进程配置文件锁超时。"""

    def __init__(self, message: str = "等待 MCP 配置文件锁超时") -> None:
        super().__init__(ConfigFileState.LOCK_TIMEOUT, message)


T = TypeVar("T")


def resolve_config_path() -> Path:
    raw = (os.getenv(MCP_SERVERS_FILE_ENV) or "").strip()
    # 每次重新解析，保证测试/运行期切换 DATA_ROOT 后仍能落到正确目录。
    return Path(raw) if raw else resolve_mcp_config_path()


# 🔴 同一进程内的线程锁：与文件锁配合使用；不横跨网络/外部服务。
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _thread_lock(path: Path) -> threading.RLock:
    key = Path(os.path.abspath(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


class _FileLock:
    """跨进程 advisory lock；进程异常退出时由操作系统释放。

    - Windows：按配置文件绝对路径派生命名 Mutex；进程退出时 OS 释放所有权。
    - POSIX：fcntl.flock 稳定 lock 文件。
    - POSIX 不在 release 时删除 lock 文件，避免 inode/句柄竞争。
    """

    def __init__(self, path: Path, *, timeout: float = DEFAULT_LOCK_TIMEOUT) -> None:
        self._path = Path(str(path) + ".lock")
        self._timeout = max(0.0, float(timeout))
        self._fd: int | None = None
        self._handle: object | None = None
        self._owned = False
        self.last_error: Exception | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _mutex_name(self) -> str:
        import hashlib

        key = str(Path(os.path.abspath(self._path))).lower()
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]
        return f"Global\\ai-project-mcp-config-{digest}"

    def _try_lock(self) -> bool:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # WAIT_OBJECT_0 / WAIT_ABANDONED 都表示已获得所有权；
            # 后者表示前一个进程异常退出，Mutex 状态已被 OS 恢复。
            result = kernel32.WaitForSingleObject(self._handle, 0)
            if result in (0, 0x00000080):
                self._owned = True
                return True
            return False

        import fcntl

        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            self.last_error = exc
            return False

    def _open_lock_file(self) -> None:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.CreateMutexW(None, False, self._mutex_name())
            if not handle:
                self.last_error = ctypes.WinError(ctypes.get_last_error())
                raise OSError(
                    f"无法创建/打开 MCP 配置锁 Mutex：{self._mutex_name()}: "
                    f"{self.last_error}"
                )
            self._handle = handle
            return

        self._path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(self._path, flags, 0o600)
        self._fd = fd

    def acquire(self) -> None:
        self._open_lock_file()
        deadline = time.monotonic() + self._timeout
        while True:
            if self._try_lock():
                if os.name != "nt":
                    try:
                        os.chmod(self._path, 0o600)
                    except OSError:
                        pass
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.release()
                last = (
                    f"，最后错误 {type(self.last_error).__name__}: {self.last_error}"
                    if self.last_error else ""
                )
                raise ConfigLockTimeoutError(
                    f"等待 MCP 配置文件锁超时：{self._path.name}{last}"
                )
            time.sleep(min(0.02, max(0.001, remaining)))

    def release(self) -> None:
        if os.name == "nt":
            if self._handle is None or not self._owned:
                return
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if not kernel32.ReleaseMutex(self._handle):
                self.last_error = ctypes.WinError(ctypes.get_last_error())
            kernel32.CloseHandle(self._handle)
            self._handle = None
            self._owned = False
            return

        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        finally:
            os.close(fd)

    def __enter__(self) -> "_FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _acquire_file_lock(path: Path, *, timeout: float) -> _FileLock:
    # 返回未进入的 context manager；with 语句负责 acquire/release，避免双重加锁。
    return _FileLock(path, timeout=timeout)


class McpConfigStore:
    """一个 JSON 文件里的 MCP Server 配置集合。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else resolve_config_path()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def lock_path(self) -> Path:
        return Path(str(self._path) + ".lock")

    # ------------------------------------------------------------------ 读

    def read_state(
        self,
    ) -> tuple[list[dict[str, Any]], list[str], ConfigFileState]:
        """读取原始配置并明确分类；调用方可据此决定是否 fail-closed。"""
        if not self._path.exists():
            return [], [], ConfigFileState.NOT_FOUND

        try:
            text = self._path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return [], ["MCP 配置文件不是 UTF-8 编码"], ConfigFileState.INVALID_ENCODING
        except OSError as exc:
            return [], [f"读取 MCP 配置文件失败：{exc}"], ConfigFileState.READ_ERROR

        if not text.strip():
            return [], [], ConfigFileState.VALID_EMPTY

        try:
            data = json.loads(text)
        except ValueError as exc:
            return [], [f"MCP 配置文件不是合法 JSON：{exc}"], ConfigFileState.CORRUPT_JSON

        if not isinstance(data, dict):
            return [], ["MCP 配置文件顶层必须是对象"], ConfigFileState.CORRUPT_JSON

        raw_items = data.get("servers")
        if not isinstance(raw_items, list):
            return [], ["MCP 配置文件缺少 servers 数组"], ConfigFileState.CORRUPT_JSON

        items: list[dict[str, Any]] = []
        errors: list[str] = []
        for index, item in enumerate(raw_items):
            if isinstance(item, dict):
                items.append(item)
            else:
                errors.append(f"servers[{index}] 不是对象")
        return items, errors, ConfigFileState.VALID_CONFIG

    def load_raw(self) -> tuple[list[dict[str, Any]], list[str]]:
        """兼容旧接口：返回 (items, errors)。

        🔴 管理接口不要直接用它判断“是否存在/是否为空”；那会把损坏文件
           误判成空配置。需要 fail-closed 的路径请使用 `load_raw_checked()`。
        """
        items, errors, _state = self.read_state()
        return items, errors

    def load_raw_checked(self) -> list[dict[str, Any]]:
        """读取原始配置；文件损坏 / 编码错误 / 读错误时抛 ConfigStateError。"""
        items, _errors, state = self.read_state()
        if state in {
            ConfigFileState.NOT_FOUND,
            ConfigFileState.VALID_EMPTY,
            ConfigFileState.VALID_CONFIG,
        }:
            return items
        raise ConfigStateError(
            state,
            f"MCP 配置文件不可用（{state.value}）：{self._path.name}",
        )

    def load_configs(self) -> tuple[list[McpServerConfig], list[str]]:
        """读取并校验成 `McpServerConfig` 列表。

        全局 JSON 损坏/编码/读取失败会抛 `ConfigStateError`；
        单个配置项非法仍通过 errors 返回，不阻止其它合法项加载。
        """
        items = self.load_raw_checked()
        configs: list[McpServerConfig] = []
        errors: list[str] = []
        for index, item in enumerate(items):
            if "env" in item:
                errors.append(
                    f"servers[{index}] env: 配置文件不允许写入明文环境变量；"
                    "请使用 MCP_STDIO_PASSTHROUGH_ENV 引用进程环境变量")
                continue
            result = validate_mcp_server(item)
            if not result.valid:
                first = result.issues[0]
                errors.append(f"servers[{index}] {first.field}: {first.message}")
                continue
            assert result.value is not None
            configs.append(result.value)
        return configs, errors

    def state(self) -> ConfigFileState:
        """只读配置状态，供诊断 / 管理接口统一映射。"""
        _items, _errors, state = self.read_state()
        return state

    def exists(self, name: str) -> bool:
        """配置里是否已有这个名称（含非法项，避免"覆盖"掉坏配置）。

        🔴 文件损坏时抛错，不返回 False。
        """
        items = self.load_raw_checked()
        return any(item.get("name") == name for item in items)

    # ------------------------------------------------------------------ 写

    async def add(self, raw: dict[str, Any]) -> None:
        """追加一条配置；名称重复时抛 ConfigStoreError。"""
        name = str(raw.get("name") or "")
        # 🔴 配置文件只允许环境变量名引用，不允许内联密钥值
        if "env" in raw:
            raise ConfigStoreError(
                "配置文件不允许写入明文 env；请使用 MCP_STDIO_PASSTHROUGH_ENV "
                "显式引用进程环境变量")

        def transaction() -> None:
            # 🔴 锁内重新读取最新配置，绝不携带锁外旧快照写回。
            items = self.load_raw_checked()
            if any(item.get("name") == name for item in items):
                raise ConfigStoreError(f"MCP Server 已存在：{name}")
            items.append(dict(raw))
            self._write(items)

        await self._run_write_transaction(transaction)

    async def remove(self, name: str) -> bool:
        """删除一条配置；不存在返回 False。"""

        def transaction() -> bool:
            items = self.load_raw_checked()
            remaining = [item for item in items if item.get("name") != name]
            if len(remaining) == len(items):
                return False
            self._write(remaining)
            return True

        return await self._run_write_transaction(transaction)

    # ------------------------------------------------------------------ 事务

    async def _run_write_transaction(self, transaction: Callable[[], T]) -> T:
        """完整跨进程读改写事务：线程锁 -> 文件锁 -> 重读 -> 写入。"""
        path_lock = _thread_lock(self._path)

        def run() -> T:
            with path_lock:
                # 每个配置文件对应自己的 .lock 文件；进程退出后 OS 自动释放。
                with _acquire_file_lock(self._path, timeout=DEFAULT_LOCK_TIMEOUT):
                    return transaction()

        return await asyncio.to_thread(run)

    # ------------------------------------------------------------------ 内部

    def _write(self, items: list[dict[str, Any]]) -> None:
        """原子写入：唯一临时文件 + fsync + os.replace。"""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": _FILE_VERSION, "servers": items},
            ensure_ascii=False, indent=2,
        )
        tmp = self._path.with_name(
            f"{self._path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:12]}"
        )
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                # 配置里可能有内部地址，仅属主可读
                os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise ConfigStateError(
                ConfigFileState.WRITE_ERROR,
                f"写入 MCP 配置文件失败：{exc}",
            ) from exc


_STORE_CACHE: dict[Path, McpConfigStore] = {}


def get_store() -> McpConfigStore:
    """按当前环境变量取 store 单例。

    🔴 路径每次重新解析（测试会 monkeypatch `MCP_SERVERS_FILE`），
       同一路径复用同一个实例。
    """
    path = resolve_config_path()
    store = _STORE_CACHE.get(path)
    if store is None:
        store = McpConfigStore(path)
        _STORE_CACHE[path] = store
    return store
