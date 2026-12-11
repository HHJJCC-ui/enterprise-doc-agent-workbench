"""Skill Loader：从磁盘发现并加载 SKILL.md。

职责边界
--------
    - 扫描技能根目录下的**直接子目录**，找 `SKILL.md`；
    - 解析 frontmatter（极简 YAML 子集：`key: value` 与 `- item` 列表）；
    - 交给 `app.extensions.skills.validate_skill_metadata` 做最终校验；
    - 返回元数据 + 正文。

不负责：执行 Skill、把 Skill 塞进 Prompt、Agent 调度。

🔴 为什么必须做路径检查（而不只是名称校验）
    `validate_skill_name` 只能保证"名字看起来合法"。
    但文件系统还有两个漏洞它是防不住的：
        1. **符号链接**：`skills/evil -> C:\\Windows`，名字合法，读的却是别处；
        2. **大小写不敏感**：Windows 上 `SKILL.md` 与 `skill.md` 是同一个文件。
    所以这里对每个候选目录做 `resolve()`，再要求它 `is_relative_to(root)`。

🔴 为什么名称必须和目录名一致
    `skills/foo/SKILL.md` 里写 `name: bar` 会导致：
        - 用户在聊天里选 `foo`，加载到的是 `bar` 的内容；
        - 或者两个目录声明同一个 name，后加载的覆盖前一个。
    这是身份混淆，必须拒绝。

🔴 文件大小上限
    SKILL.md 是要塞进 Prompt 的。不设上限时，一个 50MB 的"技能"能把上下文直接撑爆。
"""

from __future__ import annotations

import logging
import os
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.core.storage import resolve_skill_root as _default_skill_root
from app.extensions.enums import SkillStatus
from app.extensions.models import SkillMetadata, ValidationIssue, ValidationResult
from app.extensions.skills import validate_skill_metadata, validate_skill_name

# 技能目录里必须存在的文件名（大小写固定）
SKILL_FILENAME = "SKILL.md"

# 技能根目录环境变量（os.getenv 读取，不走 Settings）
SKILL_ROOT_ENV = "SKILL_ROOT"

# 单个 SKILL.md 的大小上限（字节）。默认 256 KiB。
DEFAULT_MAX_BYTES = 256 * 1024

# frontmatter 只支持这些标量字段；其余字段忽略（避免把未知结构塞进元数据）
_SCALAR_KEYS = ("name", "description", "updated_at", "reason")
_LIST_KEYS = ("scenarios",)

logger = logging.getLogger(__name__)

# 同名上传/删除的进程内同步。锁对象很小，且只按 Skill 名称创建；
# 文件操作没有 await，锁主要用于防止未来被线程池调用时交错。
_NAME_LOCKS_GUARD = threading.Lock()
_NAME_LOCKS: dict[str, threading.RLock] = {}


@contextmanager
def _skill_name_lock(name: str):
    with _NAME_LOCKS_GUARD:
        lock = _NAME_LOCKS.setdefault(name, threading.RLock())
    with lock:
        yield


def _is_reparse_point(path: Path) -> bool:
    """识别 symlink、Windows Junction 以及其他未知 Reparse Point。

    Windows 上不能只看 `is_symlink()`：Junction 可能返回 False。
    无法识别的 reparse point 一律按危险处理。
    """
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            return True
    if os.name == "nt":
        try:
            st = path.lstat()
        except OSError:
            return True
        return bool(st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return False


@dataclass(frozen=True)
class SkillLoadError:
    """一个加载失败的技能。"""

    name: str          # 目录名（可能本身就不合法）
    code: str
    message: str
    path: str = ""


@dataclass(frozen=True)
class LoadedSkill:
    """加载成功的技能：元数据 + 正文。"""

    metadata: SkillMetadata
    content: str = ""


@dataclass(frozen=True)
class SkillLoadResult:
    """一次全量发现的结果。"""

    skills: tuple[LoadedSkill, ...] = ()
    errors: tuple[SkillLoadError, ...] = ()

    def metadata_map(self) -> dict[str, SkillMetadata]:
        """给 `resolve_skill_selection` 用的 name -> metadata 映射。"""
        return {item.metadata.name: item.metadata for item in self.skills}


def _unquote(value: str) -> str:
    """去掉 YAML 的引号包裹，但**只在整段被同一种引号包住时**才去。

    🔴 不能直接 `value.strip("\"'")`：
       那样会把值里合法的引号一起删掉。
       实测踩过：description 写成 `避免"传上去了但搜不到"`，
       结尾那个 `"` 被当成包裹引号删了，前端看到的描述就少一个字符。
    """
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """解析 `---` 包裹的 frontmatter，返回 (字段字典, 正文)。

    只支持极简 YAML 子集：
        key: value
        key:
          - item1
          - item2
    不支持嵌套、多行字符串、锚点等 —— 技能元数据用不到，
    为了它们引入一个 YAML 依赖不值得。

    🔴 没有 frontmatter 时返回 ({}, 原文)，由上层决定这算不算错。
    """
    if not text.startswith("---"):
        return {}, text

    lines = text.splitlines()
    # 第一行必须是 ---（允许首行 BOM 已被 utf-8-sig 去掉）
    end_index = -1
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end_index = index
            break
    if end_index < 0:
        return {}, text  # 没有结束标记 = 不是 frontmatter

    fields: dict[str, object] = {}
    current_list_key: str | None = None
    current_list: list[str] = []

    def flush_list() -> None:
        nonlocal current_list_key, current_list
        if current_list_key is not None:
            fields[current_list_key] = tuple(current_list)
        current_list_key, current_list = None, []

    for raw_line in lines[1:end_index]:
        line = raw_line.rstrip()
        if not line.strip():
            continue
        stripped = line.strip()

        if stripped.startswith("- "):
            if current_list_key is not None:
                current_list.append(_unquote(stripped[2:]))
            continue

        flush_list()
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = _unquote(value)

        if key in _LIST_KEYS and not value:
            current_list_key = key
            current_list = []
            continue
        if key in _SCALAR_KEYS and value:
            fields[key] = value

    flush_list()
    body = "\n".join(lines[end_index + 1:]).lstrip("\n")
    return fields, body


class SkillLoader:
    """从固定根目录加载 Skill。"""

    def __init__(self, root: str | Path, *, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        # 🔴 resolve() 一次，之后所有比较都用绝对真实路径
        self._root = Path(root).resolve()
        self._max_bytes = max_bytes

    @property
    def root(self) -> Path:
        return self._root

    # ------------------------------------------------------------------ 发现

    def discover(self) -> SkillLoadResult:
        """扫描根目录下的直接子目录，逐个尝试加载。

        🔴 只扫一层：Skill 不允许嵌套（`skills/a/b/SKILL.md` 视为不存在），
           避免"深目录 + 同名"造成的身份歧义。
        """
        if not self._root.is_dir():
            return SkillLoadResult(errors=(
                SkillLoadError(name="", code="root_missing",
                               message=f"技能根目录不存在：{self._root}", path=str(self._root)),
            ))

        skills: list[LoadedSkill] = []
        errors: list[SkillLoadError] = []

        for child in sorted(self._root.iterdir()):
            if not child.is_dir():
                continue
            result = self._load_dir(child)
            if isinstance(result, SkillLoadError):
                errors.append(result)
            else:
                skills.append(result)

        return SkillLoadResult(skills=tuple(skills), errors=tuple(errors))

    def load_one(self, name: str) -> ValidationResult[LoadedSkill]:
        """按名字加载单个技能（聊天里用户选了某个 Skill 时用）。

        名称先过 `validate_skill_name`，再过路径检查 —— 两道都不能省。
        """
        name_result = validate_skill_name(name)
        if not name_result.valid:
            return ValidationResult.failure(name_result.issues)

        target = self._root / name
        if not target.is_dir():
            from app.extensions.models import ValidationIssue

            return ValidationResult.failure([
                ValidationIssue("name", "skill_not_found", f"Skill 不存在：{name}")
            ])

        loaded = self._load_dir(target)
        if isinstance(loaded, SkillLoadError):
            from app.extensions.models import ValidationIssue

            return ValidationResult.failure([
                ValidationIssue("name", loaded.code, loaded.message)
            ])
        return ValidationResult.success(loaded)

    # ------------------------------------------------------------------ 写入 / 删除

    def save_new(self, text: str) -> ValidationResult[LoadedSkill]:
        """把一段 SKILL.md 文本落成**新技能**：`<root>/<name>/SKILL.md`。

        为什么先校验再落盘：上传成功后 Loader 扫不到（或扫到但判非法）等于
        前端显示"添加成功"、Agent 却用不了。所以这里复用**同一套**解析与校验，
        写完后还会用 `_load_dir` 真正回读一次；回读失败就删掉刚建的目录。

        🔴 不允许覆盖：目标目录已存在（含符号链接）一律拒绝。
        🔴 名称只来自 frontmatter，且先过 `validate_skill_name`（无路径分隔符、
           无 `..`），因此 `root / name` 不可能跳出根目录；落盘前仍再 resolve 一次。
        🔴 不执行文本内容，只当数据写文件。
        """
        if not isinstance(text, str) or not text.strip():
            return ValidationResult.failure([
                ValidationIssue("content", "skill_content_empty", "SKILL.md 内容不能为空")
            ])

        encoded = text.encode("utf-8")
        if len(encoded) > self._max_bytes:
            return ValidationResult.failure([
                ValidationIssue(
                    "content", "skill_content_too_large",
                    f"SKILL.md 超过 {self._max_bytes} 字节（实际 {len(encoded)}）")
            ])

        fields, _body = parse_frontmatter(text)
        if not fields:
            return ValidationResult.failure([
                ValidationIssue(
                    "content", "frontmatter_missing",
                    "SKILL.md 缺少 --- 包裹的 frontmatter")
            ])

        name_result = validate_skill_name(fields.get("name"))
        if not name_result.valid:
            return ValidationResult.failure(name_result.issues)
        assert name_result.value is not None
        name = name_result.value

        if not self._root.is_dir():
            return ValidationResult.failure([
                ValidationIssue(
                    "root", "root_missing",
                    "技能根目录不存在，请先创建目录或检查 SKILL_ROOT 配置")
            ])

        target = self._root / name
        with _skill_name_lock(name):
            return self._save_new_locked(text, name, target)

    def _save_new_locked(self, text: str, name: str, target: Path) -> ValidationResult[LoadedSkill]:
        # lexists 能识别"断链符号链接"（exists 会返回 False）
        if os.path.lexists(target):
            if target.is_symlink():
                return ValidationResult.failure([
                    ValidationIssue("name", "skill_symlink", "拒绝处理符号链接形式的 Skill 目录")
                ])
            if _is_reparse_point(target):
                return ValidationResult.failure([
                    ValidationIssue("name", "skill_reparse", "拒绝处理 Junction/未知 Reparse Point")
                ])
            return ValidationResult.failure([
                ValidationIssue("name", "skill_exists", f"Skill 已存在：{name}（不覆盖）")
            ])

        created = False
        loaded_ok = False
        try:
            target.mkdir()
            created = True
            resolved = target.resolve()
            if resolved != target and not resolved.is_relative_to(self._root):
                raise OSError("技能目录解析后不在根目录内")

            skill_file = resolved / SKILL_FILENAME
            # "x" = 独占创建：即使有人抢在前面建了同名文件也不会被覆盖
            with skill_file.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            created = True

            loaded = self._load_dir(resolved)
            if isinstance(loaded, SkillLoadError):
                return ValidationResult.failure([
                    ValidationIssue("content", loaded.code, loaded.message)
                ])
            loaded_ok = True
            return ValidationResult.success(loaded)
        except OSError as exc:
            return ValidationResult.failure([
                ValidationIssue("content", "skill_write_error", f"写入 SKILL.md 失败：{exc}")
            ])
        finally:
            # 写入成功但回读校验失败时，残缺目录会污染列表，必须清掉。
            if created and not loaded_ok:
                self._cleanup_failed_write(target)

    def delete(self, name: str) -> ValidationResult[str]:
        """删除一个 Skill 目录。

        🔴 七道检查缺一不可：名称合法 → 目录存在 → 非符号链接 →
           resolve 后仍在根内 → 不是根本身 → 是目录 → 含 SKILL.md。
        🔴 删除时不跟随符号链接：链接本身 unlink，绝不递归进目标目录。
        """
        name_result = validate_skill_name(name)
        if not name_result.valid:
            return ValidationResult.failure(name_result.issues)

        if not self._root.is_dir():
            return ValidationResult.failure([
                ValidationIssue("root", "root_missing", "技能根目录不存在")
            ])

        target = self._root / name
        with _skill_name_lock(name):
            return self._delete_locked(name, target)

    def _delete_locked(self, name: str, target: Path) -> ValidationResult[str]:
        if not os.path.lexists(target):
            return ValidationResult.failure([
                ValidationIssue("name", "skill_not_found", f"Skill 不存在：{name}")
            ])

        if target.is_symlink():
            return ValidationResult.failure([
                ValidationIssue("name", "skill_symlink", "拒绝删除符号链接形式的 Skill 目录")
            ])
        if _is_reparse_point(target):
            return ValidationResult.failure([
                ValidationIssue("name", "skill_reparse", "拒绝删除 Junction/未知 Reparse Point")
            ])

        try:
            resolved = target.resolve()
        except OSError as exc:
            return ValidationResult.failure([
                ValidationIssue("name", "path_error", f"路径解析失败：{exc.strerror or exc}")
            ])

        if resolved == self._root or not resolved.is_relative_to(self._root):
            return ValidationResult.failure([
                ValidationIssue("name", "path_escape", "技能目录解析后不在根目录内，拒绝删除")
            ])

        if not resolved.is_dir():
            return ValidationResult.failure([
                ValidationIssue("name", "skill_not_found", f"Skill 不是目录：{name}")
            ])

        skill_file = resolved / SKILL_FILENAME
        if not skill_file.is_file():
            # 历史空残留目录允许受控恢复；含未知文件的目录绝不自动递归删除。
            try:
                empty = not any(resolved.iterdir())
            except OSError as exc:
                return ValidationResult.failure([
                    ValidationIssue("name", "skill_delete_error", f"读取 Skill 目录失败：{exc.strerror or exc}")
                ])
            if not empty:
                return ValidationResult.failure([
                    ValidationIssue(
                        "name", "skill_file_missing",
                        f"{name} 不是有效 Skill 目录（缺少 {SKILL_FILENAME}，且目录非空）")
                ])

        # 删除前最后一次检查类型，避免 TOCTOU 中路径被替换成链接/Junction。
        if target.is_symlink():
            return ValidationResult.failure([
                ValidationIssue("name", "skill_symlink", "删除前检测到符号链接，拒绝递归删除")
            ])
        if _is_reparse_point(target):
            return ValidationResult.failure([
                ValidationIssue("name", "skill_reparse", "删除前检测到 Junction/未知 Reparse Point，拒绝递归删除")
            ])

        try:
            _safe_rmtree(target)
        except OSError as exc:
            return ValidationResult.failure([
                ValidationIssue("name", "skill_delete_error", f"删除失败：{exc.strerror or exc}")
            ])

        return ValidationResult.success(name)

    # ------------------------------------------------------------------ 内部

    def _cleanup_failed_write(self, target: Path) -> None:
        """清掉本次上传创建的半成品目录；不处理链接/Junction。"""
        if _is_reparse_point(target) or not target.exists():
            return
        try:
            _safe_rmtree(target)
        except OSError as exc:
            logger.warning(
                "Skill 上传失败清理未完成 | name=%s type=%s",
                target.name, type(exc).__name__,
            )

    def _load_dir(self, directory: Path) -> LoadedSkill | SkillLoadError:
        dir_name = directory.name

        # 1) 目录名本身必须是合法 Skill 名
        name_result = validate_skill_name(dir_name)
        if not name_result.valid:
            return SkillLoadError(
                name=dir_name,
                code="name_invalid",
                message=name_result.issues[0].message,
                path=dir_name,
            )

        # 2) 路径必须在根目录之内（防符号链接逃逸）
        if directory.is_symlink():
            return SkillLoadError(
                dir_name, "path_escape",
                "技能目录解析后不在技能根目录内（可能是符号链接）", dir_name)
        if _is_reparse_point(directory):
            return SkillLoadError(
                dir_name, "skill_reparse",
                "拒绝加载 Junction/未知 Reparse Point", dir_name)

        try:
            resolved = directory.resolve()
        except OSError as exc:
            return SkillLoadError(dir_name, "path_error", f"路径解析失败：{exc}", dir_name)

        if not resolved.is_relative_to(self._root):
            return SkillLoadError(
                dir_name, "path_escape",
                "技能目录解析后不在技能根目录内（可能是符号链接）", dir_name)

        # 3) 必须存在 SKILL.md
        skill_file = resolved / SKILL_FILENAME
        if not skill_file.is_file():
            return SkillLoadError(
                dir_name, "skill_file_missing",
                f"缺少 {SKILL_FILENAME}", dir_name)

        # 4) 大小上限（先看 stat，避免把大文件读进内存）
        try:
            size = skill_file.stat().st_size
        except OSError as exc:
            return SkillLoadError(dir_name, "read_error", f"读取失败：{exc}", dir_name)
        if size > self._max_bytes:
            return SkillLoadError(
                dir_name, "too_large",
                f"{SKILL_FILENAME} 超过 {self._max_bytes} 字节（实际 {size}）", dir_name)

        # 5) 读文件（utf-8-sig 兼容带 BOM 的文件）
        try:
            text = skill_file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            return SkillLoadError(dir_name, "read_error", f"读取失败：{exc}", dir_name)

        # 6) 解析 frontmatter
        fields, body = parse_frontmatter(text)
        if not fields:
            return SkillLoadError(
                dir_name, "frontmatter_missing",
                "SKILL.md 缺少 --- 包裹的 frontmatter", dir_name)

        # 7) 名称必须与目录名一致（防身份混淆）
        declared_name = str(fields.get("name") or "").strip()
        if declared_name != dir_name:
            return SkillLoadError(
                dir_name, "name_mismatch",
                f"frontmatter 里的 name={declared_name!r} 与目录名 {dir_name!r} 不一致",
                dir_name)

        # 8) 交给 extensions 做最终校验
        validated = validate_skill_metadata({
            **fields,
            "source": f"{self._root.name}/{dir_name}/{SKILL_FILENAME}",
            "status": SkillStatus.AVAILABLE.value,
        })
        if not validated.valid:
            first = validated.issues[0]
            return SkillLoadError(dir_name, first.code, first.message, dir_name)

        assert validated.value is not None
        return LoadedSkill(metadata=validated.value, content=body)


def resolve_skill_root() -> Path:
    """技能根目录：环境变量优先，否则用 DATA_ROOT/skills。

    🔴 这是 **Skill 域自己的 provider**，不依赖 MCP bootstrap：
       Skills 路由与 Agent 的 Skill 注入都只需要"给我一个 loader"，
       不应该为了这个函数去 import MCP 模块（否则 Skill 会反向依赖 MCP）。
    """
    raw = (os.getenv(SKILL_ROOT_ENV) or "").strip()
    return Path(raw) if raw else _default_skill_root()


def get_skill_loader() -> SkillLoader:
    """构造 SkillLoader。

    🔴 永远返回一个 loader（不返回 None）：
       "没配置"和"目录不存在"是两种不同的可诊断状态，
       让调用方通过 `loader.root.is_dir()` 自己判断，比返回 None 丢失信息更好。
    """
    return SkillLoader(resolve_skill_root())


def _safe_rmtree(path: Path) -> None:
    """删除目录树，但**绝不跟随符号链接/junction**。

    `shutil.rmtree` 在删除链接时不会跟进去（这一点是对的），但它会先
    `os.scandir(path)`；本函数显式区分入口，行为更容易审计：
        链接 / junction -> 删链接本身（Windows junction 用 rmdir，不动目标）；
        目录 -> 递归；
        文件 -> unlink。
    Windows 上只读文件 `unlink` 会 PermissionError，先尝试 chmod 去只读再删。
    """
    if _is_reparse_point(path):
        if path.is_symlink():
            os.unlink(path)
            return
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            os.rmdir(path)
            return
        raise OSError("拒绝递归删除未知 Reparse Point")

    with os.scandir(path) as entries:
        for entry in entries:
            is_junction = bool(getattr(entry, "is_junction", lambda: False)())
            if entry.is_symlink():
                os.unlink(entry.path)
            elif is_junction:
                # 🔴 junction 不是符号链接，但指向另一个目录；
                #    os.rmdir 只移除 junction 本身，不会递归目标。
                os.rmdir(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                _safe_rmtree(Path(entry.path))
            else:
                _unlink_file(entry.path)
    os.rmdir(path)


def _unlink_file(path: str) -> None:
    try:
        os.unlink(path)
    except PermissionError:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        os.unlink(path)
