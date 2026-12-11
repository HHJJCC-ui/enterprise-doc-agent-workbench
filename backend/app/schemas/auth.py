"""认证流程相关的请求 / 响应 Schema。

只放「登录」和「令牌」这类认证流程专属的模型；
用户资源本身的模型在 schemas/user.py。
"""
from pydantic import BaseModel, Field

"""登录请求体。"""


class UserLogin(BaseModel):
    """登录请求体。
        刻意不复用 UserCreate：
        UserCreate 带注册策略（password min_length=8 + 72 字节校验）。
        如果登录也用它，一个当年用 6 位密码注册成功的老用户，
        今天登录会被 min_length=8 拒掉，返回 422 ——
        而正确行为是 401（凭据不对）。
        登录只做「边界限定」：非空 + 有上限（防超大输入），不校验强度。
        强度是注册时的事。
        username 也不套注册的 pattern：格式合法与否交给
        查不到 → 401」判断，而不是在入口用 422 拒绝。
    """
    username: str = Field(..., min_length=1, max_length=50, description="用户名")
    password: str = Field(..., min_length=1, max_length=128, description="密码")


"""登录成功的响应体。"""


class Token(BaseModel):
    """登录成功返回的访问令牌。

  token_type 看起来没用，但它是 OAuth 2.0 / RFC 6750 的标准字段。
  客户端库读它来决定怎么用这个 token —— 看到 "bearer" 就知道放进请求头：

      Authorization: Bearer <access_token>
  """
    access_token: str
    token_type: str = "bearer"
