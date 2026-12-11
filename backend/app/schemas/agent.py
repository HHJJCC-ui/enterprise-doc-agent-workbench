from pydantic import BaseModel, Field, field_validator
from typing import Any, Literal


# 定义智能体的请求模型
class AgentRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="用户的问题")
    thread_id: str = Field(..., min_length=1, max_length=128, description="会话标识")
    skill_name: str | None = Field(default=None, max_length=64, description="本轮使用的 Skill 名称，可空")

    # 校验question去除问题首尾空格，拒绝空问题
    @field_validator("question", mode="before")
    @classmethod
    def _strip(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("问题不能为空")
        return value


# 定义智能体的响应模型
class AgentAnswer(BaseModel):
    question: str = Field(description="原始用户问题（按接口实际传入值返回）")
    answer: str = Field(description="智能体回答")
    sources: list[dict[str, Any]] = Field(default_factory=list, description="文档检索来源，默认空列表")
    model: str = ""
    status: Literal["success", "error"] = Field(
        default="success",
        description="success 正常完成；error 表示工具/检索服务异常，answer 为服务不可用话术",
    )
    elapsed_ms: int = Field(description="请求执行耗时，单位毫秒")
    thread_id: str = Field(description="会话标识")
