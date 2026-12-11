"""Skill 管理接口的出参契约。

字段与前端 `frontend/src/utils/extensions.js::normalizeSkill` 一一对应：
    name / description / status / scenarios / source / updated_at / reason
多一个 `enabled` 都没加 —— 前端只有 status 缺失时才会读 enabled，
而后端永远给明确的 status，加了反而多一处可能矛盾的真相。

🔴 这里**只放对外可见的字段**：
    Skill 文件的绝对路径、解析异常的堆栈、原始 frontmatter 一律不出现在响应里。
"""

from pydantic import BaseModel, Field


class SkillSummaryOut(BaseModel):
    """列表里的一项。"""

    name: str = Field(description="Skill 名称（= 目录名）")
    description: str | None = Field(default=None, description="SKILL.md 里的描述")
    status: str = Field(description="available / unavailable / invalid / unknown")
    scenarios: list[str] = Field(default_factory=list, description="适用场景")
    # 相对路径（如 skills/rag-evaluation/SKILL.md）；绝对路径一律置 None
    source: str | None = Field(default=None, description="相对来源路径，不暴露绝对路径")
    updated_at: str | None = Field(default=None, description="最近更新时间")
    reason: str | None = Field(default=None, description="不可用/异常原因（可直接展示）")


class SkillListOut(BaseModel):
    """列表响应。

    🔴 total / available / unavailable 都是**按同一份 items 现场算出来的**，
       不是写死的数字，也不是另一次扫描的结果 —— 三处数字不可能对不上。
    """

    items: list[SkillSummaryOut] = Field(default_factory=list)
    total: int = Field(default=0, description="发现的 Skill 总数（含异常项）")
    available: int = Field(default=0, description="status=available 的数量")
    unavailable: int = Field(default=0, description="不可用或异常的数量")


class SkillDetailOut(SkillSummaryOut):
    """单个 Skill 详情：摘要 + 正文。"""

    content: str = Field(default="", description="SKILL.md 正文（不含 frontmatter）")


class SkillContentOut(BaseModel):
    """正文接口。"""

    name: str
    content: str = Field(default="")
