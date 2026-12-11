"""models：SQLAlchemy ORM 模型（Python 类 ↔ 数据库表）。

这里集中 import 所有模型，目的是让 `import app.models` 就能把
全部表注册进 Base.metadata。

为什么必须这样做：
    Alembic 的 autogenerate 靠「Base.metadata ↔ 数据库」比对。
    某个 Model 没被 import，它就不在 metadata 里 ——
    于是 autogenerate 既不会创建它，也不会报错，而是生成一个
    「空迁移」，静默地什么也不做。

新增模型时，只需在这里加一行。
"""

from app.models.document import Document
from app.models.user import User
from app.models.conversation import Conversation
from app.models.agent_request import AgentRequest
from app.models.thread_execution import ThreadExecution
from app.models.user_deletion import UserDeletion

__all__ = [
    "Document", "User", "Conversation", "AgentRequest", "ThreadExecution",
    "UserDeletion",
]
