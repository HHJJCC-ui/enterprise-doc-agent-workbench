"""文档业务逻辑。

本层负责决定执行什么业务操作，
不再直接编写 SQLAlchemy 查询语句。
"""

from app.models.document import STATUS_DELETING, Document
from app.repositories.document_repository import DocumentRepository
from app.schemas.documents import DocumentCreate, DocumentUpdate

from starlette.concurrency import run_in_threadpool

from app.core.files import unlink_quiet
from app.core.storage import StoragePathResolver
from app.services import deletion_fence, document_lock, write_gate
from app.services.document_deletion import DocumentDeletionService

class DocumentService:
    """文档业务服务。

    依赖 Repository，而不是直接依赖 AsyncSession。

    🔴 本层所有方法都要求调用方显式传入 user_id：
       它来自 get_current_user 解析出的令牌，绝不允许来自请求体。
       「这篇文档属于谁」只能由认证结果决定，不能由客户端声明。
    """

    def __init__(self, repo: DocumentRepository) -> None:
        self.repo = repo

    # 创建文档
    async def create(self, payload: DocumentCreate, *, user_id: int) -> Document:
        """创建文档，归属指定的 user_id。

        user_id 只从令牌来。若允许客户端在 body 里传，
        任何人都能往别人名下写文档。

        🔴 HIGH-3 删除隔离：create 会产生快照外的**新** document_id，
        在途请求必须检查删除 fence；触发即抛 DeletionFencedError（路由转 409）。

        第四阶段缺口四：只有 fence 检查不够 —— 检查通过后到 commit 之间
        仍可能被删除流程越过。整个「建行 + commit」必须持有用户级写入许可，
        删除方 close()+drain() 才能等到本操作真正退出后再采集最终快照。

        update / delete 只修改快照内既有行（按 user_id/document_id 归属），
        删除流程最终按 user_id 精确清理，无需重复拦截。
        """
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            doc = Document(
                user_id=user_id,
                title=payload.title,
                content=payload.content,
            )
            await self.repo.add(doc)
            await self.repo.commit()
            return doc

    # 查询某个用户的单篇文档
    async def get(self, document_id: int, *, user_id: int) -> Document | None:
        """查单篇文档；不存在或不属于该用户时返回 None（由 Router 转 404）。"""
        return await self.repo.get_for_user(document_id, user_id)

    # 查询某个用户的文档列表
    async def list(
            self,
            *,
            user_id: int,
            skip: int = 0,
            limit: int = 50,
    ) -> list[Document]:
        """分页查询该用户的文档，按 id 倒序。"""
        return await self.repo.list_by_user(user_id=user_id, skip=skip, limit=limit)

    # 更新文档
    async def update(
            self,
            document_id: int,
            payload: DocumentUpdate,
            *,
            user_id: int,
    ) -> Document | None:
        """更新该用户的文档；不属于该用户时返回 None。

        先 get_for_user 拿到「属于我的那一行」再改 ——
        不能先 get(pk) 再判断归属：那样在判断之前就已经把别人的数据取出来了，
        而且归属判断会散落到每个方法里。

        🔴 RAG-01：
          - 全程持有文档级互斥锁，与删除 / 重新索引串行化；
          - 锁内重新读取并拒绝 status == deleting 的文档（删除中的文档
            永远不能被改回可检索状态）；
          - 写入走 version CAS，rowcount != 1 一律放弃，绝不无条件覆盖。
        """
        async with document_lock.acquire_async(document_id):
            doc = await self.repo.get_for_user(document_id, user_id)
            if doc is None or doc.status == STATUS_DELETING:
                return None

            # 🔴 MEDIUM-4：修改既有文档会产生数据变更，并可能删除旧文件（外部副作用）。
            #    必须持有写入许可：删除期间拒绝，避免与 purge 并发修改/删文件。
            async with write_gate.acquire_async(user_id):
                deletion_fence.ensure_writable(user_id)

                # 锁内再读一次：写入许可可能等待了较长时间，文档状态可能已变。
                doc = await self.repo.get_for_user(document_id, user_id)
                if doc is None or doc.status == STATUS_DELETING:
                    return None

                fields: dict[str, object] = {
                    "title": payload.title,
                    "content": payload.content,
                }

                # 旧文件路径。只有「正文真的变了 + 这篇文档来自上传」时才需要切断。
                stale_file: str | None = None

                # 只有正文真的变了才让索引失效。
                # 只改标题不该把一篇 ready 的文档打回 pending —— 那是无谓的重索引成本。
                if doc.content != payload.content:
                    fields["status"] = "pending"
                    fields["status_detail"] = None

                    # 🔴 上传文档的索引是从**原文件**解析出来的，而 PUT 改的只是 documents.content。
                    #    不切断 storage_path，reindex 会继续读那份没被改过的原文件，
                    #    新正文永远进不了索引，状态却报 ready —— 谎报成功。
                    #    置 NULL 之后这份文档退回「纯文本文档」，reindex 改走 ingest_text()。
                    if doc.storage_path:
                        stale_file = doc.storage_path
                        fields["storage_path"] = None

                updated = await self.repo.cas_update_fields(
                    document_id=document_id,
                    user_id=user_id,
                    expected_version=int(doc.version),
                    fields=fields,
                )
                if not updated:
                    # 版本 / 状态不匹配：并发变更。放弃更新，绝不覆盖。
                    await self.repo.rollback()
                    return None
                await self.repo.commit()

                # 🔴 必须在 commit 之后删文件：
                #    commit 失败时文件还在，数据库与磁盘一致；
                #    反过来（先删后 commit）一旦 commit 失败，storage_path 就指向一个不存在的文件，
                #    之后每次 reindex 都是 failed。
                #    删文件失败只是孤儿文件，不影响一致性 —— 所以用 unlink_quiet。
                if stale_file:
                    await run_in_threadpool(
                        unlink_quiet, StoragePathResolver.from_stored(stale_file)
                    )

                # Core 条件更新不会刷新 ORM 对象，重新读取返回最新状态。
                return await self.repo.get_for_user(document_id, user_id)

    # 删除文档
    async def delete(self, document_id: int, *, user_id: int) -> bool:
        """删除该用户的文档；不属于该用户时返回 False。

        🔴 RAG-01：删除顺序与失败恢复由
           `app.services.document_deletion.DocumentDeletionService` 负责：
             ① 数据库事务标记 deleting（归属校验 + CAS）→ commit
             ② 检索立即隔离
             ③ 按 document_id + user_id 幂等删向量并复核残留
             ④ 向量确认清理后才物理删除数据库行
           数据库标记提交成功之前，绝不删除任何向量。

        删除是破坏性操作，越权删除比越权读取严重得多，
        所以归属判断与读取走同一条路径（不存在 / 不属于你都返回 False）。
        """
        return await DocumentDeletionService(self.repo).delete(
            document_id, user_id=user_id
        )

