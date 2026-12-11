"""LLM 工厂 —— 全项目唯一的 ChatOpenAI 创建入口。"""

from functools import lru_cache

from langchain_openai import ChatOpenAI

from app.core.config import settings


def get_llm(temperature: float | None = None) -> ChatOpenAI:
    """
    获取 ChatOpenAI 实例。

    不传 temperature 时，使用配置文件中的默认温度。
    相同有效温度的调用会复用同一个缓存实例。
    """
    effective_temperature = (
        settings.llm.temperature
        if temperature is None
        else temperature
    )

    return _get_cached_llm(temperature=effective_temperature)


@lru_cache(maxsize=4)
def _get_cached_llm(*, temperature: float) -> ChatOpenAI:
    """创建并缓存 ChatOpenAI 实例，最多缓存四种温度。"""

    config = settings.llm

    # 检查 API Key
    if config.api_key is None:
        raise RuntimeError(
            "缺少 LLM_API_KEY 配置，请检查 backend/.env"
        )

    api_key = config.api_key.get_secret_value().strip()

    if not api_key:
        raise RuntimeError(
            "LLM_API_KEY 不能为空，请检查 backend/.env"
        )

    # 检查模型名称
    if not config.model.strip():
        raise RuntimeError(
            "LLM_MODEL 不能为空，请检查 backend/.env"
        )

    # 检查 API 地址
    if not config.base_url.strip():
        raise RuntimeError(
            "LLM_BASE_URL 不能为空，请检查 backend/.env"
        )

    # 创建模型客户端
    return ChatOpenAI(
        model=config.model,
        api_key=api_key,
        base_url=config.base_url,
        temperature=temperature,
        timeout=config.timeout,
        max_retries=config.max_retries,
    )