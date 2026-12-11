"""Judge 真实模型客户端（阶段16C 新增）。

设计：
    - 与业务 LLM 客户端**完全独立**：独立 Settings、独立实例、temperature=0；
    - 不复用业务模型的回答作为评分；
    - 返回原始文本供审计保存，解析失败不伪造结果；
    - 导入本模块不发起任何网络调用。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class JudgeModelConfig:
    """独立 Judge 配置：优先 JUDGE_* 环境变量，其次回退到业务 LLM 配置。"""

    model: str
    api_key: str
    base_url: str
    timeout: float
    temperature: float = 0.0
    max_retries: int = 0

    @classmethod
    def from_env(cls) -> "JudgeModelConfig":
        from app.core.config import settings

        model = (os.getenv("JUDGE_LLM_MODEL") or settings.llm.model or "").strip()
        base_url = (os.getenv("JUDGE_LLM_BASE_URL") or settings.llm.base_url or "").strip()
        raw_key = os.getenv("JUDGE_LLM_API_KEY")
        if raw_key:
            api_key = raw_key.strip()
        else:
            api_key = settings.llm.api_key.get_secret_value().strip() if settings.llm.api_key else ""
        timeout = float(os.getenv("JUDGE_LLM_TIMEOUT") or 60)
        if not model or not api_key or not base_url:
            raise RuntimeError("Judge 模型配置不完整（model/api_key/base_url）")
        return cls(model=model, api_key=api_key, base_url=base_url, timeout=timeout)


class JudgeClient:
    """真实 Judge 模型调用封装。"""

    def __init__(self, config: JudgeModelConfig | None = None) -> None:
        self.config = config or JudgeModelConfig.from_env()
        self._client = None

    def _ensure(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(
                api_key=self.config.api_key,
                base_url=self.config.base_url,
                timeout=self.config.timeout,
                max_retries=self.config.max_retries,
            )
        return self._client

    def complete(self, messages: list[dict[str, str]]) -> str:
        """返回模型原始文本（不解析）。"""
        resp = self._ensure().chat.completions.create(
            model=self.config.model,
            messages=messages,
            temperature=self.config.temperature,
        )
        return (resp.choices[0].message.content or "").strip()


def extract_json_object(text: str) -> dict:
    """从模型输出中提取 JSON 对象。

    允许模型误加 ```json 围栏；解析失败抛 ValueError，由调用方记为 parse_error。
    """
    import json

    cleaned = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("输出中找不到 JSON 对象")
        cleaned = cleaned[start:end + 1]
    value = json.loads(cleaned)
    if not isinstance(value, dict):
        raise ValueError("输出不是 JSON 对象")
    return value
