"""索引结果的响应契约。

为什么单独一个文件：
    IngestService 的返回值需要一个明确形状，不能返回裸 dict
    （Step 4 要拿它当 response_model）。
    这层只描述数据，不含任何逻辑，也不访问数据库。
"""
from pydantic import BaseModel, Field


class IngestResult(BaseModel):
    """一次文档索引的结果。

    🔴 `vectors` 是「本次报告写入的条数」，不是「库里现有向量总数」。
       失败时 `chunks` / `vectors` 都为 0，只表示本次没有报告成功计数，
       **不证明**数据库或向量库中不存在部分写入的数据。
    """

    document_id: int = Field(description="被索引的文档 ID")

    # 只可能是 ready / failed。
    # 用 str 而不是 Literal：与 DocumentRead.status 保持一致，
    # 避免数据库里出现历史值时读取直接 500。
    status: str = Field(description="索引结果：ready（成功）/ failed（失败）")

    chunks: int = Field(default=0, description="本次切出的块数（失败时为 0）")
    vectors: int = Field(
        default=0,
        description="本次报告写入的向量条数（失败时为 0；不等于库中现有总数）",
    )

    elapsed_ms: int = Field(description="本次索引耗时（毫秒，含 DB 查询与提交）")

    detail: str | None = Field(
        default=None,
        description="失败原因（已脱敏并截断至 500 字符）；成功时为 null",
    )
