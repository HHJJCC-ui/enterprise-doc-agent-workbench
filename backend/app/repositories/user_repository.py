"""用户仓库"""
from sqlalchemy import case, func, select
from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    """用户仓库"""
    model = User

    # 根据用户名查询用户
    async def get_by_username(self, username: str) -> User | None:
        """按用户名查询用户，不存在返回 None。

        不能复用 BaseRepository.get()：
            get(pk) 走 Session.get()，那是主键查询，会先查 identity map
            （Session 的一级缓存），命中就不打数据库。
            username 不是主键，没有这条快速路径，必须显式 select。

        where(User.username == username) 是参数化条件，值由数据库驱动转义，
        不会 SQL 注入。不要写成 f"... WHERE username = '{username}'"。
        """
        stmt = select(User).where(User.username == username)  # 构建查询语句‘
        result = await self.db.execute(stmt)  #创建查询结果对象

        # 语义选择：scalar_one_or_none() 在 >1 行时抛 MultipleResultsFound，
        # 等于断言"username 唯一"。当前有唯一索引，该分支不可达；
        # 但万一哪天唯一约束丢了，它会立刻暴露，而不是静默返回第一条。
        return result.scalar_one_or_none()

    # 判断用户名是否已被占用
    async def username_exists(self, username: str) -> bool:
        """用户名是否已被占用（注册时用）。

        复用 get_by_username 而不是另写一条 count SQL：
            注册时一个用户只查一次，多取一列 password_hash 的代价可以忽略；
            而"重复"的判定规则只有一处，将来要改（比如统一转小写）
            只改这一处 —— 不会出现"查不到但插入失败"或者
            "能查到却插入成功"的逻辑分裂。

        注意：MySQL 的 utf8mb4_unicode_ci 是大小写不敏感的，
        所以 username='AbC' 和 'abc' 会被判为同一个。这与数据库的
        唯一索引行为一致，不会分裂。
        """
        return await self.get_by_username(username) is not None

    async def list_page(self, offset: int, limit: int) -> tuple[list[User], int]:
        """分页列出用户（管理员中心用）。"""
        total = await self.db.scalar(select(func.count()).select_from(User))
        result = await self.db.execute(
            select(User).order_by(User.id.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all()), int(total or 0)

    async def admin_summary(self) -> dict[str, int]:
        """一次查询拿到管理员中心概览统计。"""
        stmt = select(
            func.count(User.id),
            func.sum(case((User.is_active.is_(True), 1), else_=0)),
            func.sum(case(
                ((User.is_admin.is_(True)) & (User.is_active.is_(True)), 1),
                else_=0,
            )),
            func.sum(case((User.is_active.is_(False), 1), else_=0)),
        )
        total, active, admins, inactive = (await self.db.execute(stmt)).one()
        return {
            "total": int(total or 0),
            "active": int(active or 0),
            "admins": int(admins or 0),
            "inactive": int(inactive or 0),
        }

    async def lock_all_users(self) -> None:
        """串行化所有管理员变更。

        🔴 不锁单个目标行：两个管理员同时撤销对方，会锁不同行，无法互斥。
           这里按主键顺序锁全表用户行；管理员操作很少，代价可接受。
        """
        await self.db.execute(select(User.id).order_by(User.id.asc()).with_for_update())

    async def get_for_update(self, user_id: int) -> User | None:
        """在管理员变更事务内读取最新目标用户（绕过 identity map 旧值）。"""
        stmt = (
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def count_active_admins(self) -> int:
        """在锁内读取最新有效管理员数。

        🔴 必须是加锁读（current read），不能用普通 COUNT：
           MySQL REPEATABLE READ 下，普通 SELECT 会用事务开始时的快照；
           两个并发请求都拿着旧快照看到 2 个管理员，就会双双撤销成功。
           FOR UPDATE 读到的才是前一个事务提交后的最新结果。
        """
        stmt = (
            select(User.id)
            .where(User.is_admin.is_(True), User.is_active.is_(True))
            .with_for_update()
        )
        return len((await self.db.execute(stmt)).scalars().all())
