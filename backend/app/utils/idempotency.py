"""幂等键与请求内容指纹的规范化工具（B-02 / T1）。

职责边界：只做纯字符串与 UUID 校验，不接触 FastAPI、数据库、Redis、
LangGraph，也不读取任何配置。

与现有请求模型的关系：
    StreamRequest / AgentRequest 都用 field_validator("question", mode="before")
    对 question 做 strip() 并在空串时抛 ValueError。本模块计算指纹时执行
    同样的 strip()，保证「接口最终传给 Agent 的 question」与「指纹对应的
    question」完全一致。
"""
import uuid
import hashlib

# 创建一个模块常量来表示最大幂等性KEY长度,标准 UUID 字符串为 8-4-4-4-12 共 36 字符；超长一律拒绝
MAX_KEY_LENGTH = 36
# 创建一个模块常量来表示问题最大长度,超过长度一律拒绝,与 StreamRequest 中的 question 字段长度限制一致
MAX_QUESTION_LENGTH = 500


# 创建一个异常类,用于表示无效的幂等性KEY和问题
class IdempotencyKeyError(ValueError):
    """幂等键或 question 不合法。
    继承 ValueError 以符合项目请求校验层（app/schemas/）的现有异常风格；单独定义类型
    是为了后续 T5 路由能精确捕获并映射为 HTTP 422，不误吞其他 ValueError。
    """

# 校验并规范化 Idempotency-Key，返回标准小写 UUIDv4 字符串
def normalize_idempotency_key(raw : str | None) -> str:
    """校验并规范化 Idempotency-Key，返回标准小写 UUIDv4 字符串。"""
    #如果幂等键为空则返回错误
    if raw is None:
        raise IdempotencyKeyError("缺少 Idempotency-Key")
    #判断幂等键是否为字符串
    if not isinstance(raw,str):
        raise IdempotencyKeyError("Idempotency-Key 必须为字符串")
    #去除幂等键首尾空格
    key = raw.strip()
    #key不能为空
    if not key:
        raise IdempotencyKeyError("Idempotency-Key 不能为空")
    #判断幂等键长度是否超过最大长度
    if len(key) > MAX_KEY_LENGTH:
        raise IdempotencyKeyError(f"Idempotency-Key 长度不能超过 {MAX_KEY_LENGTH} 个字符")
    #尝试解析为 UUIDv4
    try:
        #把key转换为 UUIDv4 对象
        parsed = uuid.UUID(key)
    except (ValueError, AttributeError, TypeError) as exc:
        raise IdempotencyKeyError("Idempotency-Key 必须是合法 UUID") from exc
    # uuid.UUID 会接受 32 位无连字符、花括号、urn: 前缀等宽松格式，
    # 这里强制要求「标准 36 位形式」，与前端 crypto.randomUUID() 对齐。
    # 同时让大写输入与小写输入收敛到同一个字符串。
    if key.lower() != str(parsed):
        raise IdempotencyKeyError("Idempotency-Key 必须是标准 UUIDv4 格式")
    #判断parsed是否为 UUIDv4
    if parsed.version != 4:
        raise IdempotencyKeyError("Idempotency-Key 必须是 UUIDv4 格式")
    #返回标准小写 UUIDv4 字符串
    return str(parsed)

#规范化问题，并返回64位的哈希值
def compute_question_hash(question : str) -> str:
    """对规范化后的 question 计算 SHA-256，返回 64 位小写十六进制字符串。"""
    #判断问题是否是字符串
    if not isinstance(question,str):
        raise IdempotencyKeyError("question 必须是字符串")
    #去除问题首尾空格
    normalized = question.strip()
    #判断是否为空
    if not normalized:
        raise IdempotencyKeyError("question 不能为空")
    #判断问题长度是否超过最大长度
    if len(normalized) > MAX_QUESTION_LENGTH:
        raise IdempotencyKeyError(f"question 长度不能超过 {MAX_QUESTION_LENGTH} 个字符")
    #计算 SHA-256 哈希值,先编码为 UTF-8 字节序列，再计算哈希值
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
