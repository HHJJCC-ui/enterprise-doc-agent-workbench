"""用户资源相关的请求 / 响应 Schema。

这里定义「用户」这个资源本身的出入参，
可被任何模块复用（不限于认证流程）。
"""
from pydantic import BaseModel, Field, ConfigDict, field_validator
from datetime import datetime

"""创建用户的请求体。"""


class UserCreate(BaseModel):
    """注册请求体。

    刻意不让客户端传 id / created_at / password_hash ——
    那些是服务端的职责。客户端能传的越少，出错面越小。

    这里的约束是「注册策略」：密码强度要求、bcrypt 字节上限。
    登录不要复用这个类（见 schemas/auth.py 的 UserLogin）。
    """

    # 🔴 注册不允许提交 is_admin / is_active 等未声明字段
    model_config = ConfigDict(extra="forbid")

    # 用户名：长度对齐数据库列 String(50)，字符集收紧到字母数字下划线。
    username: str = Field(
        min_length=3,
        max_length=50,
        pattern=r"^[a-zA-Z0-9_]+$",
        description="用户名",
    )

    # 密码：min_length 挡弱密码，max_length 挡畸形输入。
    # ⚠️ max_length 数的是「字符」不是「字节」，见下方 validator。
    password: str = Field(
        min_length=8,
        max_length=72,
        description="密码",
    )

    # 在用户注册时，提前拦截超过 bcrypt 72 字节限制的密码，避免密码哈希阶段报错，导致注册接口返回 500。
    @field_validator("password", mode="after")
    @classmethod
    def check_password_byte_length(cls, v: str) -> str:
        """按 UTF-8 字节数校验密码长度。

        为什么必须有：
            bcrypt 只处理前 72 字节，hash_password() 对超长输入直接抛
            ValueError（不是静默截断）。
            而 Field(max_length=72) 数的是字符 —— 72 个汉字是 216 字节，
            能通过 Field 检查，然后在 hash_password 里炸，注册接口 500。

        执行顺序：
            Field 的类型与长度校验先跑，通过后才进这里。
            所以到这里 v 一定是不超过 72 字符的 str。
        """
        if len(v.encode("utf-8")) > 72:
            raise ValueError("密码过长：UTF-8 编码后不能超过 72 字节")
        return v


# 用户信息响应
class UserRead(BaseModel):
    """用户信息响应。

    🔴 不包含 password_hash；is_admin / is_active 只用于前端展示，
       任何权限判断仍以后端数据库为准。
    """
    id: int = Field(description="用户ID")
    username: str = Field(description="用户名")
    is_admin: bool = Field(default=False, description="是否为管理员")
    is_active: bool = Field(default=True, description="账号是否有效（逻辑删除后为 false）")
    created_at: datetime = Field(description="创建时间")
    model_config = ConfigDict(from_attributes=True)  # 允许 model_validate() 从任意对象的属性读取数据，而不要求输入是 dict
