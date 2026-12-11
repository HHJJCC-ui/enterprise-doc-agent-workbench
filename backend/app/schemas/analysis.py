"""
LLM 结构化输出模型。

用途：
    1. DocAnalysis：文档分析结果。
    2. QAResult：知识库问答结果。

注意：
    这里定义的是 LLM 输出的数据结构，
    不负责调用模型，也不负责解析模型输出。
"""
from pydantic import BaseModel, Field

#创建程序输出结构
class DocAnalysis(BaseModel):
    """文档分析结果 —— 用于验证大模型输出的数据结构。"""
    title: str = Field(description="文档标题,不超过三十个字",max_length=30)
    keywords : list[str] = Field(description="3-5个关键词",min_length=3,max_length=5)
    category : str = Field(description="分类，例如 技术/管理/产品/其他")
    summary : str = Field(description="一句话摘要，不超过 60 字",max_length=60)
    score :int = Field(description="文档重要性评分，0-10",ge=0,le=10)


#创建知识库回复结构模型
class QAResult(BaseModel):
    """知识库问答结果 —— 后续 RAG 阶段可以复用。"""
    answer : str = Field(description="模型回答内容")
    found : bool = Field(description="参考资料中是否有答案")
    confidence : float = Field(description="模型置信度，0-1",ge=0.0,le=1.0)
