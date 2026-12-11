"""Repository 基类：提供通用的数据访问操作。

分层约定：

    Router -> Service -> Repository -> AsyncSession -> Database

职责：

    Service:
        业务逻辑、事务流程编排。

    Repository:
        ORM 查询、插入、更新、删除。

    AsyncSession:
        SQL 执行和事务管理。
"""
from typing import Generic, TypeVar

from sqlalchemy import func, select, inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base

# 限制泛型类型: ModelT必须是Base的子类
ModelT = TypeVar("ModelT", bound=Base)


# 定义 Repository 基类
class BaseRepository(Generic[ModelT]):
    """通用 Repository。

       子类通过 model 属性指定对应的 ORM 模型。

       例如：

           class DocumentRepository(BaseRepository[Document]):
               model = Document
       """
    model: type[ModelT]  # 子类必须指定 model 属性

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # 查询操作
    async def get(self, pk: int) -> ModelT | None:
        """按主键查询。

               找到记录：
                   返回 ORM 对象。

               没有找到：
                   返回 None。
               """
        return await self.db.get(self.model, pk)

    # 统计当前模型对应的总行数
    async def count(self) -> int:
        """统计当前模型对应数据表的总行数。

                注意：
                    当前实现统计的是全表数量。
                    未来增加用户隔离后，应根据需要增加过滤条件。
                """
        stmt = (
            select(
                func.count()).
            select_from(self.model))

        result = await self.db.execute(stmt)  # 执行查询

        return result.scalar_one()

    # 写入操作
    async def add(self, obj: ModelT) -> ModelT:
        """添加 ORM 对象。

                执行流程：

                    1. 将对象加入当前 Session。
                    2. flush，将待执行的 SQL 发送给数据库。
                    3. refresh，重新读取数据库生成的字段。
                    4. 返回对象。

                本方法不提交事务。

                refresh 在当前项目中用于确保能够读取数据库生成的
                自增主键、created_at 等字段。
                """
        self.db.add(obj)  # 将对象加入当前 Session
        await self.db.flush()  # 将待执行的 SQL 发送给数据库
        await self.db.refresh(obj)  # 重新读取数据库生成的字段
        return obj

    # 更新操作
    async def update(self, obj: ModelT, **fields: object) -> ModelT:
        """更新已经加载到当前 Session 中的 ORM 对象。

                只允许修改 ORM 模型的普通字段。
                不允许通过此方法修改主键。

                这种限制可以避免拼写错误的字段被静默设置为
                普通 Python 属性，却没有真正写入数据库。
                """
        mapper = sa_inspect(self.model)  # 获取模型的映射信息

        # 当前模型的所有映射字段
        allowed_fields = {
            attribute.key
            for attribute in mapper.column_attrs
        }

        # 当前模型的主键字段
        primary_key_fields = {
            attribute.key
            for attribute in mapper.primary_key
        }

        # 过滤出主键字段
        allowed_fields -= primary_key_fields

        # 拒绝不属于数据库列或不可修改主键的字段
        invalid_fields = set(fields) - allowed_fields

        # 判断是否有无效的字段
        if invalid_fields:
            invalid_name = ", ".join(invalid_fields)
            raise ValueError(f"不允许更新字段：{invalid_name}")

        # 进行更新
        for key, value in fields.items():
            setattr(obj, key, value)

        # 将本次更新发送给数据库，但不提交事务。
        await self.db.flush()

        return obj

    # 删除操作
    async def delete(self, obj: ModelT) -> None:
        """删除当前 Session 中的 ORM 对象。

           只执行删除操作和 flush，不主动 commit。
        """
        await self.db.delete(obj)
        await self.db.flush()

    # 事务控制
    async def commit(self) -> None:
        """提交当前 Session 的事务。"""
        await self.db.commit()

    async def rollback(self) -> None:
        """回滚当前 Session 的事务。"""
        await self.db.rollback()
