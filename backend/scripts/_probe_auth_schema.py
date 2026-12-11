"""临时探针：验证 auth / user Schema。跑完可删。"""
from datetime import datetime

from pydantic import ValidationError

from app.schemas.auth import Token, UserLogin
from app.schemas.user import UserCreate, UserRead

print("=== 字段清单 ===")
print("  UserCreate:", list(UserCreate.model_fields))
print("  UserRead  :", list(UserRead.model_fields))
print("  UserLogin :", list(UserLogin.model_fields))
print("  Token     :", list(Token.model_fields))

print()
print("=== 注册：密码强度 + 字节上限 ===")
for label, pwd in [
    ("8 个汉字 (24B, 合法)", "中" * 8),
    ("25 个汉字 (75B)", "中" * 25),
    ("100 个 ASCII", "a" * 100),
    ("7 个 ASCII (太短)", "a" * 7),
]:
    try:
        UserCreate(username="bob", password=pwd)
        print(f"  {label:24} -> 通过")
    except ValidationError as e:
        err = e.errors()[0]
        print(f"  {label:24} -> 拒绝 [{err['type']}] {err['msg']}")

print()
print("=== 注册：用户名约束 ===")
for label, u in [("合法", "alice_01"), ("含空格", "al ice"),
                 ("只有 2 字符", "ab"), ("含中文", "小明明")]:
    try:
        UserCreate(username=u, password="MyPass123")
        print(f"  {label:12} -> 通过")
    except ValidationError as e:
        print(f"  {label:12} -> 拒绝 {e.errors()[0]['msg']}")

print()
print("=== 登录：宽松（6 位短密码也应该能进到 Service 层）===")
try:
    login = UserLogin(username="alice", password="short6")
    print(f"  ✅ 通过 -> {login.username!r} / {login.password!r}")
    print("  （6 位密码在注册时会被拒，但登录时放行 —— 由 Service 判断对错）")
except ValidationError as e:
    print("  ❌ 被拒了 —— 说明 UserLogin 误继承了注册策略")

print()
print("=== 登录：仍然有的边界 ===")
for label, data in [
    ("空用户名", {"username": "", "password": "x"}),
    ("空密码", {"username": "a", "password": ""}),
]:
    try:
        UserLogin(**data)
        print(f"  {label:10} -> 通过 ⚠️")
    except ValidationError as e:
        print(f"  {label:10} -> 拒绝 [{e.errors()[0]['type']}]")

print()
print("=== UserRead 不泄露 password_hash ===")


class FakeUser:
    """模拟 ORM：4 个属性，比 Schema 声明多一个。"""

    id = 1
    username = "alice"
    created_at = datetime(2026, 10, 13)
    password_hash = "$2b$12$fakefakefakefakefakefakefakefakefakefake"


r = UserRead.model_validate(FakeUser())
print("  转换结果:", r.model_dump())
print("  含 password_hash:", "password_hash" in r.model_dump())

print()
print("=== Token 默认值 ===")
print("  token_type =", Token(access_token="a.b.c").token_type)
