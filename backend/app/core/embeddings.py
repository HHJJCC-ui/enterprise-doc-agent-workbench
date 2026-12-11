"""Embedding 工厂 —— 全项目唯一的嵌入模型创建入口。"""

from functools import lru_cache
from langchain_openai import OpenAIEmbeddings
from app.core.config import settings


@lru_cache(maxsize=1)
def get_embedding() -> OpenAIEmbeddings:
    """
        获取 Embedding 客户端。

        使用硅基流动提供的 BAAI/bge-m3 模型，
        将文本转换为 1024 维向量。

        相同配置下只创建一次客户端，后续调用复用该实例。
        """
    config = settings.embedding

    # 1. 检查 API Key
    if config.api_key is None:
        raise RuntimeError(
            "缺少 EMBEDDING_API_KEY 配置，请检查 backend/.env"
        )

    api_key = config.api_key.get_secret_value().strip()

    if not api_key:
        raise RuntimeError(
            "EMBEDDING_API_KEY 不能为空，请检查 backend/.env"
        )

    # 2.检查模型名称
    if not config.model.strip():
        raise RuntimeError(
            "EMBEDDING_MODEL 不能为空，请检查 backend/.env"
        )

    # 3. 检查 API 地址
    if not config.base_url.strip():
        raise RuntimeError(
            "EMBEDDING_BASE_URL 不能为空，请检查 backend/.env"
        )

    # 4. 创建客户端
    return OpenAIEmbeddings(
        model=config.model,
        api_key=api_key,
        base_url=config.base_url,
        chunk_size=config.batch_size,
        request_timeout=config.timeout,
        max_retries=config.max_retries,
        # 第三方 OpenAI 兼容服务：
        # 直接发送文本，不使用默认的 tiktoken 长度检查与切分流程。
        check_embedding_ctx_length=False,
    )
