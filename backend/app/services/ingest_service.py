"""文档索引编排 —— 把「已入库的文档」变成「可检索的向量」。
职责边界：
    编排：MySQL 文档 → 清洗 → 切块 → 向量化 → 写入 → 更新 status
    不负责 HTTP、不负责文件读取、不负责清洗/切块/写入的实现。
 async / 同步的分界：
    DB 侧是 AsyncSession（Repository 方法全 async）；
    embedding 与 Milvus 是同步阻塞调用。
    后者必须丢进 asyncio.to_thread，否则阻塞事件循环。
    线程边界（最重要）：
    AsyncSession 不是线程安全的，ORM 对象也绑在 Session 上。
    进线程的只能是纯数据：int / str / langchain Document。
"""

import asyncio
import logging
import re
import time

from langchain_core.documents import Document as LCDocument

from app.core.storage import StoragePathResolver
from app.models.document import STATUS_DELETING, Document as DocumentModel
from app.rag.loaders import load_file
from app.rag.normalizers import normalize_documents
from app.rag.splitters import split_documents
from app.rag.vectorstore import add_documents, delete_by_document
from app.repositories.document_repository import DocumentRepository
from app.schemas.ingest import IngestResult
from app.services import deletion_fence, document_lock, write_gate
from app.services.permitted_io import run_in_thread_permitted

# 创建两个常量用于表示文档状态
STATUS_READY = "ready"  # 文档经过解析、清洗、切块、向量化，最终成功写入向量数据库，可以参与后续的语义检索。
STATUS_FAILED = "failed"  # 文档处理失败，放入向量数据库失败，或者向量数据库写入失败。

# 文档错误详情最大长度，防止数据库字段溢出，而出现存储错误
# 数据库列是 VARCHAR(500)。不截断会让「更新 status」自己失败
# （Data too long），于是失败原因反而丢了。
_DETAIL_MAX = 500

logger = logging.getLogger(__name__)

# 让绝对路径不暴露在 status_detail 中，防止泄露敏感信息
# 脱敏用：绝对路径可能出现在第三方异常消息里
# （例如 "File not found: <项目根>/backend/data/sample/x.pdf"），
# 而 status_detail 会通过 DocumentRead 返回给客户端。
_PATH_PATTERN = re.compile(
    r"(?<![\w])[A-Za-z]:[\\/][^\s，。；、'\"]*"
    r"|(?<![:\w/])/(?:[\w.\-]+/)+[\w.\-]*"
)


# 创建一个异常类，用于表示文档处理失败，文档不存在
class DocumentNotFoundError(Exception):
    """文档不存在，或不属于当前用户。
       两种情况用同一个异常：对外表现一致，避免通过状态码枚举别人的文档。
    """


class DocumentDeletingError(Exception):
    """文档正处于删除流程中，重新索引被拒绝（RAG-01）。

    🔴 删除中的文档**永远**不能被重新索引恢复成 ready：
       否则「删除已删掉向量 → 重新索引又写回向量 → 状态回到 ready」
       会让删除静默失败，并留下数据库里不存在的孤儿向量。
    """

def _load_for_index(storage_path: str, document_id: int, title: str) -> list[LCDocument]:
    """从原文件重新解析，并把来源字段改写成对客户端安全的值。"""
    # 兼容历史绝对路径与新相对路径；解析交给统一入口。
    docs = load_file(StoragePathResolver.from_stored(storage_path))
    for doc in docs:
        doc.metadata["source"] = f"db://documents/{document_id}"
        doc.metadata["filename"] = title
    return docs

# 创建一个辅助函数，用于把异常信息转为可存进数据库的字符串
def _safe_detail(exc: BaseException) -> str:
    """把异常转成「可存进 VARCHAR(500) 且不泄露绝对路径」的诊断文本。
      只做两件事：替换绝对路径、折叠空白并截断。
      它**不能**保证去掉所有敏感信息（密钥、连接串等），
      所以不要把密钥类内容放进异常消息。
    """
    # 把异常信息变成  类型：异常信息  的格式
    raw = f"{type(exc).__name__}: {exc}"
    # 把绝对路径替换为<path>,防止泄露敏感信息
    raw = _PATH_PATTERN.sub("<path>", raw)
    # 折叠空白并截断
    raw = " ".join(raw.split())
    # 返回截断后的字符串
    return raw[:_DETAIL_MAX]


# 创建一个辅助函数，用于把文档索引化
def _index_documents(
        document_id: int,
        user_id: int,
        docs: list[LCDocument],
) -> tuple[int, int]:
    """同步核心：清洗 → 切块 → 判空 → 删旧向量 → 写入。返回 (chunks, vectors)。
         必须在线程池里执行（embedding + Milvus 都是阻塞调用）。
        只接收纯数据，不得接收 ORM 对象 / Session / Repository。
        为什么「先判空、后删旧向量」：
        如果正文被改成空白，先删就会把**旧的可用索引**删掉，
        然后才判定失败 —— 等于自己把索引毁了。
        先切块判空，空白文档不会影响已有索引。
        为什么删旧向量：
        add_documents 每次插入都会生成新的 pk。
        同一文档索引两次而不清旧数据 → 库里有重复内容，
        检索时重复命中、Top-K 被稀释。
        该操作幂等：没有旧向量时返回 0。
    """
    # 进行文档清洗
    normalized_docs = normalize_documents(docs)
    # 进行文档切块
    chunks = split_documents(normalized_docs)

    # 0 块必须当失败：
    # DocumentCreate.content 只有 min_length=1，所以 " " 能通过校验；
    # 清洗后变空 → normalize_documents 丢弃 → 0 块 → add_documents([]) 返回 []。
    # 不拦就是「写入 0 条却标记 ready」，文档永远检索不到。
    if not chunks:
        raise ValueError("清洗后正文为空，没有可索引的内容")

    # 删除旧向量，防止重复索引
    # 🔴 RAG-01：删除范围同时限定 document_id 与 user_id，
    #    不允许只按 document_id 宽泛删除。
    delete_by_document(document_id, user_id=user_id)

    #写入新向量
    try:
        vector_ids = add_documents(
            chunks,
            document_id=document_id,
            user_id=user_id,
        )

        # 6. 校验写入数量
        # 这里假定 add_documents 的契约是每个 chunk 对应一个 ID。
        if len(vector_ids) != len(chunks):
            raise RuntimeError(
                f"向量写入数量不一致："
                f"chunks={len(chunks)}, vector_ids={len(vector_ids)}"
            )

    except Exception as original_exc:
        # 只有在旧索引已执行删除、开始写入新索引的阶段，
        # 才在这里清理可能产生的部分新向量。
        try:
            delete_by_document(document_id, user_id=user_id)
        except Exception as cleanup_exc:
            # 保留原始异常作为主要异常，同时记录清理失败原因。
            raise RuntimeError(
                "向量写入失败，且清理部分向量失败。"
                f"写入异常：{original_exc!s}；"
                f"清理异常：{cleanup_exc!s}"
            ) from original_exc

        raise

    return len(chunks), len(vector_ids)


class IngestService:
    """索引编排服务。
    依赖 Repository（与 DocumentService 一致），不直接依赖 AsyncSession。
    生命周期与请求一致：由 Step 4 的依赖注入按请求创建，**不是全局单例**。
    """

    def __init__(self, repo: DocumentRepository) -> None:
        self.repo = repo

    # 创建一个辅助函数，用于更新索引并提交
    async def _mark(self, doc, status: str, detail: str | None, ) -> bool:
        """条件更新文档状态（CAS）。

        🔴 RAG-01：绝不允许无条件覆盖数据库状态。
          - 必须带 version 条件；
          - 必须带 status != deleting 条件 —— 删除中的文档永远不能被
            重新标记为 pending / ready / failed。
        返回 False 表示条件不匹配（文档已被并发修改 / 正在删除）。
        """
        try:
            ok = await self.repo.cas_update_fields(
                document_id=doc.id,
                user_id=doc.user_id,
                expected_version=int(doc.version),
                fields={"status": status, "status_detail": detail},
            )
            if not ok:
                await self.repo.rollback()
                return False
            await self.repo.commit()
            return True
        except Exception:
            await self.repo.rollback()
            raise

    #创建一个辅助函数，从数据库中取得数据，可以确认这篇文档属于当前用户
    async def _load_owned(self,document_id: int,user_id: int) -> DocumentModel | None:
        """取「属于当前用户」的文档；不存在或不属于他，抛同一个异常。"""
        doc = await self.repo.get_for_user(document_id,user_id)
        if doc is None:
            raise DocumentNotFoundError(f"文档不存在：id={document_id}")
        return doc

    #创建一个辅助函数用于统一安排索引及成功，失败处理收尾
    async def _ingest_with_docs(self,doc: DocumentModel,docs: list[LCDocument]) -> IngestResult:
        """两条来源（原文件 / 纯正文）共用同一条收尾逻辑。

        🔴 RAG-01：全程持有文档级互斥锁，与删除流程串行化 ——
           删除要么等本次索引完整结束再开始，要么先完成、本次索引被状态检查拒绝。
        """
        #记录开始时间
        t0 = time.perf_counter()

        async with document_lock.acquire_async(doc.id):
            # 锁内重新读取：等待锁期间文档可能已进入删除流程。
            fresh = await self.repo.get_for_user(doc.id, doc.user_id)
            if fresh is None:
                raise DocumentNotFoundError(f"文档不存在：id={doc.id}")
            if fresh.status == STATUS_DELETING:
                raise DocumentDeletingError(
                    f"文档 {doc.id} 正在删除中，不能重新索引"
                )
            doc = fresh

            # 🔴 缺口四：整个"向量写入 → 状态回填"持有用户级写入许可，
            #    覆盖到 _mark commit 完成，消除检查后到 Milvus 真正写入之间的窗口。
            #    删除方 close() + drain() 会等待本许可退出。
            async with write_gate.acquire_async(doc.user_id):
                deletion_fence.ensure_writable(doc.user_id)

                #进行索引化，和处理失败
                try:
                    # 索引化（含 delete 旧向量 + add 新向量，均在线程池同步执行）
                    # 🔴 MEDIUM-3：取消安全 —— 线程真正结束前不释放写入许可。
                    chunks,vectors = await run_in_thread_permitted(
                        doc.user_id,_index_documents,doc.id,doc.user_id,docs
                    )
                except Exception as exc:
                    #调用辅助函数，把异常信息转为可存进数据库的字符串
                    detail = _safe_detail(exc)
                    #更新索引
                    marked = await self._mark(doc,STATUS_FAILED,detail)
                    if not marked:
                        # 文档已进入删除流程：绝不把它改回 failed / ready。
                        raise DocumentDeletingError(
                            f"文档 {doc.id} 正在删除中，不能重新索引"
                        ) from exc
                    #返回索引化失败后的响应结果
                    return IngestResult(
                        document_id = doc.id,
                        status = STATUS_FAILED,
                        chunks=0,
                        vectors=0,
                        elapsed_ms =int((time.perf_counter() - t0) * 1000),
                        detail=detail,
                    )

                #索引化成功后的响应结果
                #更新索引
                marked = await self._mark(doc,STATUS_READY,None)
                if not marked:
                    # 🔴 向量已经写进去了，但文档正在被删除：
                    #    必须清掉刚写的向量，否则会留下数据库里不存在的孤儿向量。
                    try:
                        await run_in_thread_permitted(
                            doc.user_id,
                            delete_by_document,
                            doc.id,
                            user_id=doc.user_id,
                        )
                    except Exception:  # noqa: BLE001 - 清理失败只记日志
                        logger.error(
                            "重新索引与删除冲突后的向量清理失败 | document_id=%s",
                            doc.id,
                        )
                    raise DocumentDeletingError(
                        f"文档 {doc.id} 正在删除中，不能重新索引"
                    )
                #返回索引化成功后的响应结果
                return IngestResult(
                    document_id = doc.id,
                    status = STATUS_READY,
                    chunks=chunks,
                    vectors=vectors,
                    elapsed_ms =int((time.perf_counter() - t0) * 1000),
                )

    #创建一个方法用于没有原文件，直接使用数据库正文索引化
    async def ingest_text(self,document_id:int,*,user_id:int) -> IngestResult:
        """从文档正文索引化。"""
        #确认这篇文档属于当前用户
        doc = await self._load_owned(document_id,user_id)

        #获取文档正文
        lc_doc = LCDocument(
            page_content=doc.content,
            metadata={
                "source": f"db://documents/{doc.id}",
                "filename": doc.title,
                "file_type":"text",
            }
        )
        #调用辅助函数，统一安排索引及成功，失败处理收尾
        return await self._ingest_with_docs(doc,[lc_doc])

    #创建一个方法用于从原文件索引化
    async def ingest_file(self,document_id:int,*,user_id:int) -> IngestResult:
        """从文档原文件索引化。"""
        #确认这篇文档属于当前用户
        doc = await self._load_owned(document_id,user_id)

        #判断文件是否有原文件路径
        if not doc.storage_path:
            raise ValueError(f"文档 {doc.id} 没有原文件，不能走 ingest_file")

        #解析原文件，获取正文和元数据
        docs = await asyncio.to_thread(
            _load_for_index,doc.storage_path,doc.id,doc.title
        )
        #调用辅助函数，统一安排索引及成功，失败处理收尾
        return await self._ingest_with_docs(doc,docs)

    #创建一个方法作为总入口，根据是否有原文件，调用不同的方法
    async def ingest(self,document_id:int,*,user_id:int) -> IngestResult:
        """统一入口：有原文件走文件，没有走正文。"""
        #确认这篇文档属于当前用户
        doc = await self._load_owned(document_id,user_id)

        #判断是否有原文件路径
        if doc.storage_path:
            return await self.ingest_file(document_id,user_id=user_id)

        #没有原文件路径，走正文索引化
        return await self.ingest_text(document_id,user_id=user_id)




