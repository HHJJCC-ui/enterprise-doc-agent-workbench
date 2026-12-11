"""初始化数据库：按 ORM Model 创建所有表。

用法（在 backend/ 目录下执行，<venv> 为你的虚拟环境路径）：
    <venv>/Scripts/python.exe -m scripts.init_db

注意：连接信息来自 backend/.env（DB_* 配置），脚本不含任何硬编码路径或凭据。
"""

import asyncio

from app.db.base import Base
from app.db.session import engine

# ★★★ 必须 import 所有 Model，否则 Base.metadata 里没有它们，create_all 会"什么也不建"
import app.models.document  # noqa: F401


async def init_db() -> None:
    print("已注册的表:", list(Base.metadata.tables.keys()))

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    print("建表完成")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(init_db())
