"""统一运行时数据目录与 documents.storage_path 解析。

设计边界：
    - 默认数据根目录固定为 backend/data（按本文件位置推导），与进程 CWD 无关；
    - DATA_ROOT 可覆盖根目录；绝对路径配置一律优先，保持历史行为；
    - 历史 UPLOAD_DIR / VECTORSTORE_URI 默认值形如 "./data/uploads"，
      解析时兼容去掉旧 "data/" 前缀，不迁移也不移动任何现有文件；
    - storage_path 新记录写"相对数据根目录的 POSIX 路径"，
      历史绝对路径原样按绝对路径解析，保证老数据可读。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.core.config import BACKEND_DIR, settings

_DEFAULT_DATA_ROOT = BACKEND_DIR / "data"
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def get_data_root() -> Path:
    """返回统一数据根目录；未配置时保持原有 backend/data 位置。"""
    raw = (settings.data.root or "").strip()
    if not raw:
        return _DEFAULT_DATA_ROOT
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (BACKEND_DIR / path)


def _strip_legacy_data_prefix(value: str) -> str:
    """兼容 "./data/uploads" 这类历史默认值。"""
    normalized = str(value).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized in ("data", "data/"):
        return ""
    if normalized.startswith("data/"):
        return normalized[len("data/"):]
    return normalized


def resolve_data_path(value: str | Path) -> Path:
    """把配置里的路径解析成实际路径；绝对路径优先，其余相对 DATA_ROOT。"""
    text = str(value).strip()
    path = Path(text).expanduser()
    if path.is_absolute() or _WINDOWS_ABSOLUTE.match(text):
        return path
    return get_data_root() / _strip_legacy_data_prefix(text)


def resolve_upload_dir() -> Path:
    return resolve_data_path(settings.upload.dir)


def resolve_milvus_uri() -> Path:
    return resolve_data_path(settings.vectorstore.uri)


def resolve_evidence_dir() -> Path:
    return resolve_data_path("evidence_snapshots")


def resolve_mcp_config_path() -> Path:
    return resolve_data_path("mcp_servers.json")


def resolve_skill_root() -> Path:
    return resolve_data_path("skills")


class StoragePathResolver:
    """Documents.storage_path 的唯一读写入口。"""

    @staticmethod
    def to_stored(path: str | Path) -> str:
        """落库前转换：根目录内写相对路径，根目录外保留绝对路径。"""
        raw = str(path).strip()
        candidate = Path(raw).expanduser()
        if candidate.is_absolute() or _WINDOWS_ABSOLUTE.match(raw):
            try:
                relative = candidate.resolve().relative_to(get_data_root().resolve())
                return relative.as_posix()
            except (ValueError, OSError):
                # 根目录外的历史/外部路径：原样保留，不改写、不搬移。
                return raw
        return candidate.as_posix()

    @staticmethod
    def from_stored(value: str | None) -> Path | None:
        """读取时还原：老绝对路径按原路径，新相对路径按 DATA_ROOT。"""
        if not value:
            return None
        return resolve_data_path(value)
