from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

#创建对话请求模型
class ConversationCreate(BaseModel):
    """创建对话请求模型"""
    title : str | None = Field(default=None,max_length=100)

#创建对话更新请求模型
class ConversationUpdate(BaseModel):
    """更新对话请求模型"""
    title : str = Field(...,min_length=1,max_length=100)


#创建对话响应模型
class ConversationRead(BaseModel):
    """对话响应模型"""
    id : int = Field(description="会话数据库主键")
    thread_id : str = Field(description="LangGraph 会话标识")
    title : str = Field(description="会话标题")
    created_at : datetime = Field(description="创建时间")
    updated_at : datetime = Field(description="更新时间")

    # 允许 Pydantic 直接从 ORM 对象的属性中读取数据，不需要先转换成字典。
    model_config = ConfigDict(from_attributes=True)


class MessageRead(BaseModel):
    """会话历史消息（只含 state 里真实存在的字段）。"""
    id: str = ""
    role: str = Field(description="user | assistant")
    content: str

