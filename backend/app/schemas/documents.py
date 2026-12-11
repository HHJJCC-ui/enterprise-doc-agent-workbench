from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime

"""创建文档的请求体 —— 客户端能传什么。"""


class DocumentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=100, description="文档标题")
    content: str = Field(min_length=1, description="文档正文")


"""创建文档的响应体 —— 服务端会返回什么。"""


class DocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    content: str
    created_at: datetime
    status: str = Field(
        description=(
            "索引状态：pending（待建立索引）/ ready（可检索）/ failed（失败）/ "
            "deleting（删除处理中，不可检索、不可更新、不可重新索引）"
        )
    )
    status_detail: str | None = Field(
        default=None,
        description="索引失败原因；成功时为 null",
    )
#更新文档的请求体 —— 客户端能传什么。
class DocumentUpdate(BaseModel):
    """更新文档的请求体（PUT = 全量替换，所以两个字段都必填）。"""
    title : str = Field(min_length=1, max_length=100, description="文档标题")
    content : str = Field(min_length=1, description="文档正文")