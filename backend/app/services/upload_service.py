"""上传编排 —— 把「客户端上传的文件」变成「待索引的文档行」。
职责边界：
    负责：扩展名校验 / 限量读入 / UUID 落盘 / 解析成正文 / 建 documents 行 / 失败清残留
    不负责：切块、embedding、写向量（IngestService）
    不负责：HTTP 状态码（Router 把异常映射成 415/413/422）
安全约定：
    ① 落盘路径**绝不**使用客户端文件名或路径，只用服务端生成的 uuid4
    ② 客户端文件名只用于两件事：取扩展名做校验、取展示标题
    ③ 两级大小限制各管一段：原文件 ≤ max_file_mib，解析后正文 ≤ max_content_bytes
"""

from pathlib import Path
from uuid import uuid4

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.files import unlink_quiet
from app.core.storage import StoragePathResolver, resolve_upload_dir
from app.models.document import Document
from app.rag.loaders import (
    SUPPORTED_EXTENSIONS,
    FileTooLargeError,
    UnsupportedFileTypeError,
    load_file,
)
from app.repositories.document_repository import DocumentRepository
from app.services import deletion_fence, write_gate
from app.services.permitted_io import run_in_thread_permitted

# 一次读多少字节。1 MiB：比默认 8 KiB 少很多次 await，
# 又不至于让内存峰值随文件线性放大。
_READ_CHUNK = 1024 * 1024  # 1024 KiB

# 标题最大长度
_TITLE_MAX = 100


# 创建两个异常类
class ContentTooLargeError(ValueError):
    """解析后的正文超过应用层上限（与 MySQL 列容量无关）。"""


class EmptyUploadError(ValueError):
    """上传的文件是 0 字节。"""


# 定义一个辅助函数用于获取文件扩展名
def _safe_ext(filename: str | None) -> str:
    """
    只从客户端获取文件扩展名，不包含点号。
    """
    return Path(Path(filename or "").name).suffix.lower()


# 定义一个辅助函数用于获取文件标题
# 客户端没给文件名、或给的是空串/纯空白/只有目录时用的兜底标题。
# 不能返回空串 —— 空标题在前端列表里是一行空白，用户无法识别，
# 也没法用标题搜索。这个值要稳定、可读、不随环境变化。
_FALLBACK_TITLE = "未命名文档"


def _make_title(filename: str | None) -> str:
    """
    用客户端文件名做展示标题（含扩展名，方便前端识别格式）。

    空值兜底（Task 14）：
        filename 为 None / "" / "   " / "/"（Path.name 为空）时，
        返回 _FALLBACK_TITLE，而不是空串。
        注意 "/path/to/" 的 Path.name 是 "to"，不属于空值 —— 不需要兜底。
        只兜底"没有可用的名字"，不吞其他异常 —— 本函数不做任何 IO。
    """
    name = Path(filename or "").name.strip()
    # 截断到最大长度（兜底值也走同一截断，保证长度契约一致）
    return (name or _FALLBACK_TITLE)[:_TITLE_MAX]


# 定义一个辅助函数用于用客户端文件名做展示标题（含扩展名，方便前端识别格式）。
def _target_path(user_id: int, ext: str) -> Path:
    """
    按 user_id 分目录：便于排查，也让"删除某用户全部文件"变得简单。
    """

    # 数据目录由统一配置解析，不依赖当前终端目录。
    dest_dir = resolve_upload_dir() / str(user_id)

    # 如目录不存在，创建它，如果存在，不报错
    dest_dir.mkdir(parents=True, exist_ok=True)

    # 返回文件名,并解析为绝对路径
    return (dest_dir / f"{uuid4().hex}{ext}").resolve()


# 定义一个辅助函数来把数据写入文件中
def _write_bytes(dest: Path, data: bytes) -> None:
    """
    把数据写入文件中。
    """
    return dest.write_bytes(data)


# 定义一个辅助函数来对解析后的正文进行校验，是否超过最大大小
def _check_content_size(content: str) -> None:
    """
    按 **UTF-8 字节数**校验，不是字符数。
    为什么不用 len(content)：MySQL 的列宽是字节，
    一个中文字符占 3 字节，按字符数校验会放过 3 倍超限的数据。
    """
    # 校验正文大小
    size = len(content.encode("utf-8"))
    # 如果超过最大大小，抛出异常
    if size > settings.upload.max_content_bytes:
        raise ContentTooLargeError(f"解析后的正文大小 {size} 超过应用层上限 {settings.upload.max_content_bytes}")


# 创建上传服务
class UploadService:
    """
    上传服务。
    依赖 Repository（与 DocumentService 一致），不直接依赖 AsyncSession。
    生命周期与请求一致，由 Router 的 Depends 按请求创建。
    """

    def __init__(self, repo: DocumentRepository):
        self.repo = repo

    # 定义一个方法来，上传文件
    async def create_from_upload(
            self,
            file: UploadFile,
            *,
            user_id: int,
    ) -> Document:
        """
        校验 → 限量读入 → 落盘 → 解析 → 建行。**不建立索引**（C3=A）。
        失败时保证"要么有一行完整数据 + 一个文件，要么什么都没有"。

        🔴 缺口四：整个"落盘 → 建行"操作持有用户级写入许可，
        覆盖到 commit 完成才释放。删除方 close() + drain() 会等待本许可退出，
        彻底消除"检查 fence 后到落盘 / 建行之间"的竞争窗口。
        许可申请失败（删除已开始）抛 DeletionFencedError（路由层转 409）。
        """
        # 扩展名校验（无副作用，可在许可外）
        ext = _safe_ext(file.filename)
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFileTypeError(
                f"不支持的文件类型：{ext or '(无扩展名)'}；"
                f"支持：{sorted(SUPPORTED_EXTENSIONS)}"
            )

        # 🔴 取得写入许可：覆盖落盘 + 建行 + commit 全过程。
        async with write_gate.acquire_async(user_id):
            # 即时 fence 检查：已注册删除的用户立即拒绝（双重保险）。
            deletion_fence.ensure_writable(user_id)

            #分块读取文件
            data = await self._read_limited(file)

            #落盘（UUID 名，与客户端文件名无关）
            dest = _target_path(user_id, ext)

            # 写入数据,用线程池
            # 🔴 MEDIUM-3：取消安全 —— 线程真正结束前不释放写入许可。
            await run_in_thread_permitted(
                user_id,
                _write_bytes,
                dest,
                data,
            )
            #解析 + 正文大小校验；任何失败都要清掉刚写的文件
            try:
                #加载文件
                docs = await run_in_threadpool(load_file,dest)
                #创建一个变量，用于记录解析后的正文
                content ="\n\n".join(doc.page_content for doc in docs).strip()
                # 校验正文大小
                _check_content_size(content)
            except Exception:
                # 清掉刚写的文件
                await run_in_threadpool(unlink_quiet,dest)
                raise
            # 建行
            doc = Document(
                user_id=user_id,
                title=_make_title(file.filename),
                content=content,
                # 新记录存相对路径（DATA_ROOT 内），老绝对路径仍由 StoragePathResolver 兼容读取。
                storage_path = StoragePathResolver.to_stored(dest),
            )
            # 保存到数据库
            try:
                await self.repo.add(doc)
                await self.repo.commit()
            except Exception:
                #回滚数据库事务
                await self.repo.rollback()
                # 清掉刚写的文件
                await run_in_threadpool(unlink_quiet,dest)
                raise
            return doc


    # 定义一个方法来，分块上传文件，防止内存溢出
    async def _read_limited(
            self,
            file: UploadFile,
    ) -> bytes:
        """分块读入，累计超限立刻抛错（不把整个大文件读完再判断）。"""
        # 从配置中获取最大文件大小
        limit = settings.upload.max_file_mib * 1024 * 1024
        # 创建一个列表用于记录每次读取的数据
        parts: list[bytes] = []
        # 创建一个变量用于记录读取的总字节数
        total = 0

        # 进去写入数据
        while True:
            # 分块读取数据
            chunk = await file.read(_READ_CHUNK)
            # 如果读取到的数据为空，说明读取完了
            if not chunk:
                break
            total += len(chunk)

            # 如果超过最大大小，抛出异常
            if total > limit:
                raise FileTooLargeError(
                    f"文件过大：超过上限 {settings.upload.max_file_mib} MiB"
                )
            # 把数据写入列表
            parts.append(chunk)
        # 判断是否为空
        if total == 0:
            raise EmptyUploadError("上传的文件是 0 字节")

        return b"".join(parts)
