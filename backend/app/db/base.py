"""所有 ORM Model 的统一基类。"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """所有 ORM Model 的基类。

    继承它之后，SQLAlchemy 才能将 Python 类映射为数据库表。

    所有已导入并注册的 ORM Model，
    都会被记录在 Base.metadata 中。
    """
