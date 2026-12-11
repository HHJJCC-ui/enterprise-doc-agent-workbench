"""安全相关：密码哈希与 JWT 签发/校验。

这个模块只做「密码学原语」，不含业务规则。
业务规则（用户是否存在、密码是否匹配）在 AuthService 里。
"""
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt

from app.core.config import settings

# bcrypt 算法上限：只处理前 72 字节。
# bcrypt 5.x 对超过 72 字节的输入直接抛 ValueError（不是静默截断），
# 所以必须在这里主动截断。
BCRYPT_MAX_PASSWORD_BYTES = 72


def _password_to_bytes(password: str) -> bytes:
    """检查密码的 UTF-8 字节长度。"""
    raw = password.encode("utf-8")
    if len(raw) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError("密码的 UTF-8 编码长度不能超过 72 字节")
    return raw


# 把密码加密变成哈希值
def hash_password(password: str) -> str:
    """将密码加密变成哈希值。"""
    raw = _password_to_bytes(password)
    hash_password = bcrypt.hashpw(
        raw,
        bcrypt.gensalt(rounds=12),
    ).decode("utf-8")
    return hash_password


# 校验明文密码和哈希值是否匹配
def verify_password(password: str, password_hash: str) -> bool:
    """校验明文密码和哈希值是否匹配。"""
    try:
        raw = _password_to_bytes(password)
        hashed = password_hash.encode("utf-8")
        return bcrypt.checkpw(raw, hashed)
    except ValueError:
        # 超长输入或无效哈希不应导致登录接口返回 500。
        return False

# 创建JWT令牌
def create_access_token(user_id: int) -> str:
    """创建 JWT 令牌。"""
    now = datetime.now(timezone.utc)  # 当前时间
    expire_at = now +timedelta(
        minutes = settings.jwt.expire_minutes
    )  # 过期时间

    #创建荷载
    payload : dict[str,Any] = {
        "sub":str(user_id),
        "iat":int(now.timestamp()),
        "exp":int(expire_at.timestamp()),
    }

    # 签发令牌
    token = jwt.encode(
        payload,      # 荷载
        settings.jwt.secret.get_secret_value(),  # 密钥
        algorithm=settings.jwt.algorithm,    # 算法
    )

    return token

# 校验JWT令牌
def decode_access_token(token : str) -> dict[str,Any]:
    """解码 JWT 令牌。"""
    return jwt.decode(
        token,
        settings.jwt.secret.get_secret_value(),  # 密钥
        algorithms=[settings.jwt.algorithm],  # 算法
        options={
            "require":["sub","iat","exp"],
        }
    )

