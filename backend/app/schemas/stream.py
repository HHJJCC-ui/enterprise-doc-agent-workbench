from pydantic import BaseModel,Field,field_validator

# 流请求参数
class StreamRequest(BaseModel):
    #问题
    question : str = Field(...,min_length=1,max_length=500,description="用户提出的问题")
    #线程ID，与用户会话ID绑定
    thread_id : str = Field(...,min_length=1,max_length=128,description="用户对话唯一标识")
    # 本轮使用的 Skill 名称；不传 = 默认 Agent。只传名称，不传正文
    skill_name : str | None = Field(default=None,max_length=64,description="本轮使用的 Skill 名称，可空")

    #给问题参数加一个校验器，去除问题首尾空格和判断问题是否为空
    @field_validator("question",mode="before")
    @classmethod
    def _strip(cls,value):
        #判断问题是否是字符串
        if isinstance(value,str):
            #去除问题首尾空格
            value = value.strip()
            #判断问题是否为空
            if not value:
                raise ValueError("问题不能为空")
        return value


# 确认 / 拒绝一次待执行的 MCP 工具调用
class ConfirmRequest(BaseModel):
    """确认请求。

    🔴 只接受 request_id + thread_id + approved，**不接受 tool_name 作为执行依据**：
       工具名与参数摘要由服务端从 checkpoint 里读，前端传什么都不能改变要执行的东西。
       arguments_hash 是可选的"一致性校验"，不匹配就拒绝（防止确认后偷换参数）。
    """

    # 会话标识：必须与原始请求一致
    thread_id: str = Field(..., min_length=1, max_length=128, description="会话标识")
    # 原始请求的幂等 ID（由 /chat/stream 生成并通过 confirm 事件下发）
    request_id: str = Field(..., min_length=1, max_length=64, description="原始请求 ID")
    # True=批准，False=拒绝
    approved: bool = Field(..., description="是否批准执行")
    # 可选：前端从 confirm 事件里拿到的参数摘要，用于校验"要执行的就是当初那个调用"
    arguments_hash: str | None = Field(default=None, max_length=64, description="参数摘要")
