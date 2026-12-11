from pydantic import BaseModel, Field, ConfigDict, field_validator

# 用户自定义要求的最大长度（与 ChatRequest.system 的 max_length 对齐）
MAX_SYSTEM_REQUIREMENT_CHARS = 2000


# 聊天消息请求模型
class ChatRequest(BaseModel):
    """聊天消息请求模型

    🔴 `system` 字段的信任级别已被降级（`/chat/simple` 安全加固）：
       它**不再创建 SystemMessage**，而是作为一条独立的 HumanMessage
       传递（"用户自定义要求"）。服务端固定的 System Prompt 始终在最前，
       用户输入无法获得系统级指令权限、无法覆盖服务端安全规则。

       字段本身保留（不改名、不删除），因此 API 请求结构不变；
       正常的角色风格 / 回答格式 / 专业领域 / 语言要求仍然完全有效。
    """
    message: str = Field(..., min_length=1, max_length=4000, description="用户消息")
    system: str | None = Field(
        default=None,
        max_length=MAX_SYSTEM_REQUIREMENT_CHARS,
        description="用户自定义要求（回答风格 / 输出格式 / 专业领域 / 语言等）。"
                    "不具备系统指令权限，不会创建 SystemMessage。",
    )

    # 字段验证消息字段不为空
    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        # 移除首尾空格
        value = value.strip()

        # 检查是否为空
        if not value:
            raise ValueError("用户消息不能为空")

        return value

    @field_validator("system")
    @classmethod
    def validate_system(cls, value: str | None) -> str | None:
        """规范化用户自定义要求。

        🔴 三件事：
          * None 保持 None（"没有自定义要求"是合法状态，不能变成空串）；
          * strip 首尾空白 —— 纯空白输入等价于"没有要求"，归一成 None，
            避免用空白绕过长度限制或产生一条只有模板的空消息；
          * strip 后再做一次长度校验 —— `Field(max_length=...)` 校验的是
            **原始值**，这里补上"有效内容"的长度约束。
        """
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if len(text) > MAX_SYSTEM_REQUIREMENT_CHARS:
            raise ValueError(
                f"用户自定义要求长度不能超过 {MAX_SYSTEM_REQUIREMENT_CHARS} 个字符"
            )
        return text


# 聊天消息响应模型
class ChatResponse(BaseModel):
    """聊天消息响应模型"""
    reply: str = Field(description="模型回复")
    model: str = Field(description="模型名称")
    # 上游没返回时是 None，不编造 0 —— 「0」和「不知道」在统计里是两回事。
    prompt_tokens: int | None = Field(default=None, description="输入 token 数")
    completion_tokens: int | None = Field(
        default=None, description="输出 token 数（含推理 token）"
    )
    total_tokens: int | None = Field(default=None, description="总 token 数")

    elapsed_ms: int = Field(description="模型推理耗时（毫秒）")
