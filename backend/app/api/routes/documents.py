from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile

from app.api.dependencies import (
    CurrentUser,
    get_document_service,
    get_ingest_service,
    get_upload_service,
)
from app.rag.loaders import FileTooLargeError, UnsupportedFileTypeError
from app.rag.vectorstore import VectorStoreNotReady
from app.schemas.documents import DocumentCreate, DocumentRead, DocumentUpdate
from app.schemas.ingest import IngestResult
from app.services.deletion_fence import DeletionFencedError
from app.services.document_deletion import DocumentDeletionError
from app.services.document_service import DocumentService
from app.services.ingest_service import (
    DocumentDeletingError,
    DocumentNotFoundError,
    IngestService,
)
from app.services.upload_service import ContentTooLargeError, UploadService

# 创建文档模块化路由
router = APIRouter(prefix="/documents", tags=["Documents"])


# 创建文档接口
@router.post("", response_model=DocumentRead, status_code=201, summary="创建文档")
async def create_document(
        payload: DocumentCreate,
        current_user: CurrentUser,
        doc_service: DocumentService = Depends(get_document_service),
) -> DocumentRead:
    # user_id 来自令牌，不来自 payload
    try:
        return await doc_service.create(payload, user_id=current_user.id)
    except DeletionFencedError as exc:
        # HIGH-3 删除隔离：在途请求在写入节点被拦截，业务冲突 409
        raise HTTPException(status_code=409, detail=str(exc))


# 上传文档接口
@router.post("/upload", response_model=DocumentRead, status_code=201, summary="上传文档")
async def upload_document(
        current_user: CurrentUser,
        file: UploadFile = File(
            ...,
            description="支持 .txt/.md/.markdown/.pdf/.docx/.html/.htm，≤ 20 MiB",
        ),
        upload_service: UploadService = Depends(get_upload_service),
) -> DocumentRead:
    """
    上传只做三件事：落盘、解析正文、建 pending 行。
    索引要另外调 POST /documents/{id}/reindex ——
    这样上传的响应时间不取决于 embedding 速度。
    """
    try:
        return await upload_service.create_from_upload(
            file,
            user_id=current_user.id,
        )
    except DeletionFencedError as exc:
        # HIGH-3 删除隔离：落盘 / 建行节点被拦截，业务冲突 409
        raise HTTPException(status_code=409, detail=str(exc))
    except UnsupportedFileTypeError as exc:
        # 415：类型不受支持。必须放在最前面 —— 它是 ValueError 的子类
        raise HTTPException(status_code=415, detail=str(exc))
    except (FileTooLargeError, ContentTooLargeError) as exc:
        # 413：原文件超 20 MiB，或解析后正文超 1 MiB
        raise HTTPException(status_code=413, detail=str(exc))
    except ValueError as exc:
        # 422：0 字节 / 解析失败 / 正文为空
        raise HTTPException(status_code=422, detail=str(exc))


# 重新索引文档接口
@router.post("/{document_id}/reindex",
             response_model=IngestResult,
             summary="重建索引", )
async def reindex_document(
        document_id: int,
        current_user: CurrentUser,
        ingest_service: IngestService = Depends(get_ingest_service),
) -> IngestResult:
    """
    重新建立该文档的向量索引。
    索引流水线失败**不抛异常**，而是返回 status="failed" + detail。
    调用方必须检查 result.status，不能只看 HTTP 200。
    """
    try:
        return await ingest_service.ingest(
            document_id=document_id,
            user_id=current_user.id,
        )
    except DeletionFencedError as exc:
        # HIGH-3 删除隔离：向量写入节点被拦截，业务冲突 409
        raise HTTPException(status_code=409, detail=str(exc))
    except DocumentDeletingError as exc:
        # 🔴 RAG-01：文档正在删除中，绝不允许重新索引把它恢复成 ready。
        raise HTTPException(status_code=409, detail=str(exc))
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except VectorStoreNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# 文档列表接口
@router.get("", response_model=list[DocumentRead], summary="文档列表")
async def list_documents(
        current_user: CurrentUser,
        skip: int = Query(default=0, ge=0, description="跳过的记录数"),
        limit: int = Query(default=50, ge=0, description="返回的记录数上限"),
        doc_service: DocumentService = Depends(get_document_service),
) -> list[DocumentRead]:
    # 只返回当前用户自己的文档
    return await doc_service.list(user_id=current_user.id, skip=skip, limit=limit)


# 获取文档接口
@router.get("/{document_id}", response_model=DocumentRead, summary="获取文档")
async def get_document(
        document_id: int,
        current_user: CurrentUser,
        doc_service: DocumentService = Depends(get_document_service),
) -> DocumentRead:
    doc = await doc_service.get(document_id, user_id=current_user.id)

    # 不存在 与 不属于当前用户 走同一条 404 ——
    # 403 会告诉攻击者「这个 id 存在，只是不属于你」，可以用来枚举别人的文档。
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return doc


# 更新文档接口
@router.put("/{document_id}", response_model=DocumentRead, summary="更新文档")
async def update_document(
        document_id: int,
        payload: DocumentUpdate,
        current_user: CurrentUser,
        doc_service: DocumentService = Depends(get_document_service),
) -> DocumentRead:
    try:
        doc = await doc_service.update(document_id, payload, user_id=current_user.id)
    except DeletionFencedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return doc


# 删除文档接口
@router.delete("/{document_id}", status_code=204, summary="删除文档")
async def delete_document(
        document_id: int,
        current_user: CurrentUser,
        doc_service: DocumentService = Depends(get_document_service),
) -> None:
    try:
        success = await doc_service.delete(document_id, user_id=current_user.id)
    except DeletionFencedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except DocumentDeletionError as exc:
        # 🔴 RAG-01：删除未完成。文档保持不可检索、恢复依据保留，
        #    绝不能返回 204 假装成功；503 表示可重试，响应体不含内部细节。
        raise HTTPException(
            status_code=503,
            detail="文档删除未完成，已保留可恢复状态，请稍后重试",
        ) from exc

    if not success:
        raise HTTPException(status_code=404, detail="文档不存在")
    return None
