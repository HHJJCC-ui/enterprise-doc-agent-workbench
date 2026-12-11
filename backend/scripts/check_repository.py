"""Task 6 Repository 层验证脚本。

运行方式（在 backend/ 目录下执行，<venv> 为你的虚拟环境路径）：

    <venv>/Scripts/python.exe -m scripts.check_repository

注意：

    1. 需要能够正常连接当前项目使用的数据库（连接信息来自 backend/.env）。
    2. 脚本会创建少量测试数据。
    3. 脚本会记录本次提交的测试数据主键并尝试清理。
    4. 不会按标题前缀批量删除其他数据。
    5. 源码扫描基于 `Path(__file__)` 定位项目目录，不依赖当前工作目录。
"""

import asyncio
import importlib
import inspect
import re
from pathlib import Path
from uuid import uuid4
import io
import tokenize
from sqlalchemy import func, select

from app.api.dependencies import (
    get_document_repository,
    get_document_service,
)
from app.db.session import AsyncSessionLocal
from app.models.document import Document
from app.repositories.base import BaseRepository
from app.repositories.document_repository import DocumentRepository
from app.schemas.documents import DocumentCreate, DocumentUpdate
from app.services.document_service import DocumentService

LINE = "=" * 72

# 给当前测试运行生成唯一标识。
# 避免多个测试运行之间使用相同标题。
TEST_TOKEN = uuid4().hex[:12]


def test_title(number: int) -> str:
    """构造当前测试运行专属的标题。"""
    return f"__check_repository__{TEST_TOKEN}_{number}"


def strip_comments_and_strings(source: str) -> str:
    """去掉注释与字符串字面量，只保留可执行代码。"""
    parts = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING):
            continue
        parts.append(tok.string)
    return " ".join(parts)


# 只记录本次验证中已经提交的测试数据主键。
#
# 清理时根据主键删除，不会根据标题前缀批量删除数据。
created_ids: set[int] = set()


def section(number: int, name: str) -> None:
    """打印测试分节标题。"""
    print()
    print(LINE)
    print(f"【{number}】{name}")
    print(LINE)


# ============================================================
# 1. 导入、继承和模块结构
# ============================================================

def check_1_imports() -> None:
    section(1, "导入与继承")

    assert issubclass(
        DocumentRepository,
        BaseRepository,
    ), "DocumentRepository 没有继承 BaseRepository"

    print("PASS：DocumentRepository 继承 BaseRepository")

    parameters = inspect.signature(
        DocumentService.__init__
    ).parameters

    assert "repo" in parameters, (
        "DocumentService.__init__ 缺少 repo 参数"
    )

    assert "db" not in parameters, (
        "DocumentService.__init__ 仍直接接收 db 参数"
    )

    print("PASS：DocumentService 依赖 Repository")

    service_module = importlib.import_module(
        "app.services.document_service"
    )

    assert not hasattr(
        service_module,
        "document_service",
    ), "仍存在模块级 document_service 单例"

    print("PASS：已经删除模块级 document_service 单例")


# ============================================================
# 2. Repository 直接操作
#    全程 rollback，不提交测试记录
# ============================================================

async def check_2_repository_rollback() -> None:
    section(2, "Repository 基础操作与 rollback")

    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)

        before = await repo.count()

        doc = await repo.add(
            Document(
                title=test_title(2),
                content="Repository 基础测试",
            )
        )

        assert doc.id is not None, (
            "flush 后没有取得文档主键"
        )

        print(f"PASS：add() 得到主键 id={doc.id}")

        # 验证服务端生成的字段已经加载。
        assert doc.created_at is not None, (
            "created_at 为空，请检查 refresh() "
            "以及 Document 模型的字段配置"
        )

        print(
            "PASS：refresh 后 created_at 非空：",
            doc.created_at,
        )

        doc_id = doc.id

        fetched = await repo.get(doc_id)

        assert fetched is not None, (
            "get() 没有查到刚创建的测试对象"
        )

        print("PASS：get() 查询成功")

        await repo.update(
            fetched,
            title=test_title(22),
        )

        assert fetched.title == test_title(22), (
            "update() 后对象的 title 不正确"
        )

        print("PASS：update() 更新成功")

        await repo.delete(fetched)

        current_count = await repo.count()

        assert current_count == before, (
            "flush delete 后的记录数与操作前不一致"
        )

        print("PASS：delete() 已在当前事务中生效")

        # 前面的操作没有 commit，所以这里可以回滚。
        await repo.rollback()

        # 回滚之后重新执行 SQL 查询。
        after_rollback = await repo.count()

        assert after_rollback == before, (
            "rollback 后的记录数与操作前不一致"
        )

        print("PASS：rollback 后记录数恢复到操作前状态")


# ============================================================
# 3. Service CRUD 全链路
#    正常执行 commit，但清理时只删除当前测试创建的记录
# ============================================================

async def check_3_service_crud() -> None:
    section(3, "Service CRUD 全链路")

    async with AsyncSessionLocal() as db:
        service = DocumentService(
            DocumentRepository(db)
        )

        # 创建
        doc = await service.create(
            DocumentCreate(
                title=test_title(3),
                content="Service CRUD 测试内容 A",
            )
        )

        doc_id = doc.id

        # create() 已经 commit，立即登记测试数据主键。
        created_ids.add(doc_id)

        assert doc.id is not None, (
            "Service create() 没有返回主键"
        )

        assert doc.created_at is not None, (
            "Service create() 返回的 created_at 为空"
        )

        print(
            f"PASS：create() 创建成功，"
            f"id={doc_id}，created_at={doc.created_at}"
        )

        # get
        fetched = await service.get(doc_id)

        assert fetched is not None, (
            "Service get() 没有查到刚创建的文档"
        )

        assert fetched.title == test_title(3), (
            "Service get() 返回了错误的文档"
        )

        print("PASS：get() 查询成功")

        # list
        documents = await service.list(
            skip=0,
            limit=50,
        )

        assert any(
            item.id == doc_id
            for item in documents
        ), "list() 结果中没有刚创建的文档"

        print("PASS：list() 包含刚创建的文档")

        # update
        updated = await service.update(
            doc_id,
            DocumentUpdate(
                title=test_title(33),
                content="Service CRUD 测试内容 B",
            ),
        )

        assert updated is not None, (
            "Service update() 意外返回 None"
        )

        assert updated.title == test_title(33), (
            "Service update() 的 title 不正确"
        )

        assert updated.content == "Service CRUD 测试内容 B", (
            "Service update() 的 content 不正确"
        )

        print("PASS：update() 更新成功")

        # delete
        deleted = await service.delete(doc_id)

        assert deleted is True, (
            "Service delete() 没有成功删除记录"
        )

        assert await service.get(doc_id) is None, (
            "删除后仍能查询到文档"
        )

        created_ids.discard(doc_id)

        print("PASS：delete() 成功，删除后无法查询")


# ============================================================
# 4. 不存在的文档
# ============================================================

async def check_4_not_found() -> None:
    section(4, "不存在的文档")

    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)
        service = DocumentService(repo)

        result = await db.execute(
            select(
                func.coalesce(
                    func.max(Document.id),
                    0,
                )
            )
        )

        max_id = int(result.scalar_one())

        # 根据当前表中的最大 ID 选择一个更大的候选值。
        # 正常测试数据不会占用该值。
        missing_id = max_id + 100_000

        assert await service.get(missing_id) is None, (
            "不存在的文档应该返回 None"
        )

        updated = await service.update(
            missing_id,
            DocumentUpdate(
                title="不存在的文档",
                content="不存在的内容",
            ),
        )

        assert updated is None, (
            "更新不存在的文档应该返回 None"
        )

        deleted = await service.delete(missing_id)

        assert deleted is False, (
            "删除不存在的文档应该返回 False"
        )

        print("PASS：get() 对不存在的文档返回 None")
        print("PASS：update() 对不存在的文档返回 None")
        print("PASS：delete() 对不存在的文档返回 False")


# ============================================================
# 5. 事务提交与回滚
# ============================================================

async def check_5_transaction() -> None:
    section(5, "事务提交与回滚")

    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)

        before = await repo.count()

        # 先创建一条真正提交的测试记录。
        committed_doc = await repo.add(
            Document(
                title=test_title(5),
                content="已提交的测试记录",
            )
        )

        committed_id = committed_doc.id

        assert committed_id is not None, (
            "提交测试对象没有取得主键"
        )

        await repo.commit()

        # commit 后立即登记，供异常情况下清理。
        created_ids.add(committed_id)

        after_commit = await repo.count()

        assert after_commit == before + 1, (
            "commit 后记录数没有增加 1"
        )

        print("PASS：commit 后记录数增加 1")

        # 再创建一条只用于 rollback 的记录。
        pending_doc = await repo.add(
            Document(
                title=test_title(55),
                content="应该回滚的测试记录",
            )
        )

        pending_id = pending_doc.id

        assert pending_id is not None, (
            "rollback 测试对象没有取得主键"
        )

        # 先保存主键，再 rollback。
        # 不要在回滚之后依赖原 ORM 对象的属性。
        await repo.rollback()

        after_rollback = await repo.count()

        assert after_rollback == after_commit, (
            "rollback 后记录数发生了意外变化"
        )

        assert await repo.get(pending_id) is None, (
            "回滚后的测试记录仍然存在"
        )

        print("PASS：rollback 撤销了未提交的测试记录")

        # 清理已经 commit 的测试记录。
        persisted = await repo.get(committed_id)

        assert persisted is not None, (
            "已经提交的测试记录意外消失"
        )

        await repo.delete(persisted)
        await repo.commit()

        created_ids.discard(committed_id)

        assert await repo.get(committed_id) is None, (
            "清理已提交的测试记录失败"
        )

        print("PASS：已提交的测试记录也已清理")


# ============================================================
# 6. 检查分层
# ============================================================

def check_6_layering() -> None:
    """静态检查 Router 和 Service 的分层边界。"""

    section(6, "分层纯净度")

    # 当前文件位于 backend/scripts/check_repository.py。
    backend_root = Path(__file__).resolve().parents[1]

    # 定位需要检查的两个文件。
    route_path = (
        backend_root
        / "app"
        / "api"
        / "routes"
        / "documents.py"
    )

    service_path = (
        backend_root
        / "app"
        / "services"
        / "document_service.py"
    )

    # 读取实际源码。
    route_source = route_path.read_text(
        encoding="utf-8"
    )

    service_source = service_path.read_text(
        encoding="utf-8"
    )

    # 关键修复：
    # 先剥离注释和字符串，再检查实际代码。
    route_code = strip_comments_and_strings(
        route_source
    )

    service_code = strip_comments_and_strings(
        service_source
    )

    # --------------------------------------------------
    # Router 检查
    # --------------------------------------------------

    assert not re.search(
        r"\bAsyncSession\b",
        route_code,
    ), "Router 仍然直接引用 AsyncSession"

    print("PASS：Router 不直接依赖 AsyncSession")

    assert not re.search(
        r"\bget_db\b",
        route_code,
    ), "Router 仍然直接引用 get_db"

    print("PASS：Router 不直接依赖 get_db")

    # --------------------------------------------------
    # Service 检查
    # --------------------------------------------------

    assert not re.search(
        r"\bAsyncSession\b",
        service_code,
    ), "Service 仍然直接引用 AsyncSession"

    print("PASS：Service 不直接依赖 AsyncSession")

    # 检查 Service 是否仍直接导入 SQLAlchemy。
    #
    # 注意：
    # 这里检查的是实际代码，而不是注释或文档字符串。
    assert not re.search(
        r"\b(?:from|import)\s+sqlalchemy\b",
        service_code,
    ), "Service 仍然直接导入 SQLAlchemy"

    print("PASS：Service 不直接导入 SQLAlchemy")

    # 检查是否直接构造 SQLAlchemy select 查询。
    assert not re.search(
        r"\bselect\s*\(",
        service_code,
    ), "Service 仍然直接构造 select 查询"

    print("PASS：Service 不直接构造 select 查询")

    # 检查是否直接调用 execute() 执行数据库查询。
    assert not re.search(
        r"\.\s*execute\s*\(",
        service_code,
    ), "Service 仍然直接调用 execute()"

    print("PASS：Service 不直接调用 execute()")

    print("PASS：Router 与 Service 的分层检查全部通过")


# ============================================================
# 7. 检查依赖函数
# ============================================================

async def check_7_dependency_functions() -> None:
    section(7, "依赖函数")

    async with AsyncSessionLocal() as db:
        # 显式传入参数，调用真正的依赖函数。
        repo = get_document_repository(db)

        assert isinstance(
            repo,
            DocumentRepository,
        ), "get_document_repository() 返回类型不正确"

        service = get_document_service(repo)

        assert isinstance(
            service,
            DocumentService,
        ), "get_document_service() 返回类型不正确"

        assert service.repo is repo, (
            "Service 没有持有传入的 Repository 实例"
        )

        print("PASS：get_document_repository() 返回正确")
        print("PASS：get_document_service() 返回正确")
        print("PASS：Service 持有当前 Repository 实例")


# ============================================================
# 8. 只清理当前测试创建并提交的记录
# ============================================================

async def cleanup_created_rows() -> None:
    """只清理 created_ids 中登记的主键。

    不根据标题前缀批量删除数据。
    """

    if not created_ids:
        return

    section(8, "清理测试记录")

    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)

        for document_id in list(created_ids):
            try:
                doc = await repo.get(document_id)

                if doc is not None:
                    await repo.delete(doc)
                    await repo.commit()

                # 已经不存在，或者已经成功删除。
                created_ids.discard(document_id)

                print(
                    f"已清理测试记录：id={document_id}"
                )

            except Exception:
                # 当前事务失败时先回滚。
                await repo.rollback()

                # 不吞掉异常，也不假装清理成功。
                raise

        assert not created_ids, (
            f"仍有测试数据未清理：{created_ids}"
        )

        print("PASS：本次登记的测试记录已经清理")


# ============================================================
# 主流程
# ============================================================

async def main() -> None:
    try:
        check_1_imports()

        await check_2_repository_rollback()

        await check_3_service_crud()

        await check_4_not_found()

        await check_5_transaction()

        check_6_layering()

        await check_7_dependency_functions()

        print()
        print(LINE)
        print("所有 Repository 检查均已通过。")
        print(LINE)

    finally:
        # 即使中间某项 assert 失败，也尝试清理
        # 已经登记为本次测试数据的已提交记录。
        await cleanup_created_rows()


if __name__ == "__main__":
    asyncio.run(main())
