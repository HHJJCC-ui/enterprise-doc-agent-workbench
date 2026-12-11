"""认证业务逻辑：注册与登录。

本层负责决定执行什么业务操作、事务何时提交，
不直接编写 SQLAlchemy 查询语句（那是 Repository 的事）。
"""

import threading

from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.schemas.auth import Token, UserLogin
from app.schemas.user import UserCreate

# MySQL 错误码：1062 = Duplicate entry（唯一约束冲突）
MYSQL_DUPLICATE_ENTRY = 1062

# username 的唯一索引名。
# 来源：alembic/versions/ea3e1c575d53_initial_users.py 里的
#       op.create_index(op.f('ix_users_username'), 'users', ['username'], unique=True)
USERNAME_UNIQUE_INDEX = "ix_users_username"

# 🔴 AUTH-01 时间对齐：用户不存在时也必须跑一次等价的 bcrypt 校验。
#    否则「用户不存在」会在 0ms 返回，而「密码错误」要 ~250ms（rounds=12），
#    攻击者用时间差就能枚举已注册用户名。
#    占位哈希懒生成（一次 ~250ms），不写死任何看起来像密钥的字符串。
_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None


def _timing_equalizer_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        with _DUMMY_HASH_LOCK:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = hash_password("login-timing-equalizer-placeholder")
    return _DUMMY_HASH


def _is_duplicate_username(exc: IntegrityError) -> bool:
    """判断这个 IntegrityError 是否来自 username 的唯一索引冲突。

    为什么不把所有 IntegrityError 都当成"用户名重复"：
        唯一约束冲突只是 IntegrityError 的一种。外键违反、主键重复
        同样会抛 IntegrityError。不加区分地返回 None（→ HTTP 409），
        会把真正的数据库故障伪装成"用户名已被占用"，排查时看不出线索。

    判定依据（两层）：
        1. MySQL 错误码 1062 = Duplicate entry
        2. 错误消息里出现 username 的索引名 —— 排除"主键重复"等其他 1062
    """
    orig = exc.orig
    if orig is None:
        return False

    args = getattr(orig, "args", ())
    if not args or args[0] != MYSQL_DUPLICATE_ENTRY:
        return False

    return USERNAME_UNIQUE_INDEX in str(orig)


class AuthService:
    """认证服务。

    依赖 UserRepository，不直接依赖 AsyncSession。
    每个请求通过 FastAPI 的依赖注入获取对应的 Service 实例。

    事务边界在本层：
        Repository 只 flush（把语句发给数据库），
        Service 决定何时 commit / rollback —— 这是 Task 6 定下的分层约定。

    注意：本层不处理 HTTP，所以不 import FastAPI，
    也不需要 get_current_user（那是 app/api/dependencies.py 的职责）。
    """

    def __init__(self, user_repo: UserRepository) -> None:
        self.user_repo = user_repo

    # 注册
    async def register(self, payload: UserCreate) -> User | None:
        """注册新用户。

        返回 None 表示用户名已被占用（由 Router 转 409）。

        两层防重：
            第一层 username_exists() —— 挡掉绝大多数重复，给用户友好提示。
            第二层 数据库唯一索引 + IntegrityError —— 兜住并发竞态。

            只靠第一层不够：检查与插入之间存在时间窗（TOCTOU），
            两个请求可能同时通过检查，然后都去 INSERT，
            数据库会拒绝其中一个 —— 这个异常必须被处理。
        🔴 AUTH-05 时间对齐：先做密码哈希再查重。
        修复前先查重后哈希，「用户名已占用」会在 0ms 返回，
        而「注册成功」要 ~250ms（bcrypt rounds=12）——
        攻击者用时间差就能枚举已注册用户名，与响应内容无关。
        """
        # 🔴 先哈希（无论是否重名都要付出等价成本），再做存在性检查
        hashed = hash_password(payload.password)

        # 校验用户名是否已被占用
        if await self.user_repo.username_exists(payload.username):
            return None

        # 创建用户对象
        user = User(
            username=payload.username,
            password_hash=hashed,
            # 显式写出默认值，避免将来模型默认值变化导致注册即管理员
            is_admin=False,
            is_active=True,
        )

        # 保存并提交
        try:
            await self.user_repo.add(user)
            await self.user_repo.commit()
        except IntegrityError as exc:
            # 🔴 必须 rollback：IntegrityError 之后 session 处于失败状态，
            #    不 rollback 的话后续任何查询都会抛 PendingRollbackError。
            #
            #    注意 get_db 里的 try/except 看不到这个异常 ——
            #    因为我们在 Service 内部就把它捕获了。
            #    所以"谁捕获异常，谁负责恢复事务状态"。
            await self.user_repo.rollback()

            if _is_duplicate_username(exc):
                # 并发下另一个请求先插入了同名用户 —— 这是预期的业务冲突
                return None

            # 不是用户名冲突，是真正的数据库故障 —— 继续抛出，
            # 让 FastAPI 记录成 500 并保留堆栈，不要伪装成 409。
            # 裸 raise（不带参数）才能保留原始堆栈。
            raise

        return user

    # 登录
    async def login(self, payload: UserLogin) -> Token | None:
        """校验用户名密码，成功返回 Token，失败返回 None。

        返回 None 表示凭据不对（由 Router 统一转 401）。

        🔴 失败时不区分「用户不存在」和「密码错误」：
            如果区分了，攻击者可以用登录接口枚举已注册的用户名 ——
            「用户不存在」等于告诉他这个用户名没被占用（可以拿去注册钓鱼），
            「密码错误」等于告诉他这个用户名已经存在（可以拿去撞库）。
            两种情况都返回 None，由 Router 转成同一条 401 响应。

        本方法只读不写，所以没有 commit。

        🔴 AUTH-01 时间对齐：用户不存在时同样执行一次 bcrypt 校验，
        避免「用户不存在」比「密码错误」快 ~250ms 而泄露账号存在性。
        """
        # 按用户名查用户
        user = await self.user_repo.get_by_username(payload.username)
        if user is None:
            # 🔴 时间对齐：结果必然为 False，只为消耗与「密码错误」等价的 bcrypt 时间。
            verify_password(payload.password, _timing_equalizer_hash())
            return None

        # 校验密码
        if not verify_password(payload.password, user.password_hash):
            return None

        # 逻辑删除/停用用户不能重新登录；仍返回统一的 None -> 401，避免账号枚举
        if not user.is_active:
            return None

        # 签发访问令牌
        return Token(access_token=create_access_token(user.id))
