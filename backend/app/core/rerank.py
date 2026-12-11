"""重排序服务客户端 —— 全项目唯一调用 rerank 的地方。

职责边界：
    只负责「把 query + 一批候选文本发给重排序服务，拿回 (原下标, 相关性分数)」。
    不碰 Document（那是 app/rag/reranker.py 的事）、不碰向量库、不生成回答。

与 app/core/embeddings.py 的分工：
    embeddings.py → 文本 → 向量      （用于**召回**，粗排）
    rerank.py     → (问题, 候选文本) → 相关性分数（用于**重排**，精排）
     两者是不同性质的模型，不能互相替代。
"""

import time

import httpx

from app.core.config import settings


class RerankError(RuntimeError):
    """重排序服务调用失败。

    单独定义异常类型，是为了让上层能**精确地**捕获它，
    而不是把 httpx / 网络的任何异常都当成 rerank 失败。
    """


def _sleep_backoff(attempt: int, max_retries: int) -> None:
    """退避等待。最后一次失败后不再等待。"""
    if attempt >= max_retries:
        return
    time.sleep(0.5 * (2 ** attempt))


def rerank(
        query: str,
        documents: list[str],
        top_n: int | None = None,
) -> list[tuple[int, float]]:
    """按 query 与候选文本的相关性重排。

    返回 `[(原候选下标, relevance_score), ...]`，**按分数降序**。

     为什么返回「原候选下标」而不是文本：
        接口返回的 index 是**原候选数组的下标**，这是把结果映射回原 Document 的
        **唯一可靠方式** —— 候选正文可能完全重复（同一段话出现在两个文件里很常见），
        靠文本匹配会串。
    """
    if not documents:
        #  实测：空数组会让接口返回 400（code=20015）。
        # 前置返回既省一次网络往返，也避免把一个正常的空结果冒成 500。
        return []

    config = settings.rerank

    if config.api_key is None:
        raise RerankError("缺少 RERANK_API_KEY 配置，请检查 backend/.env")

    api_key = config.api_key.get_secret_value().strip()
    if not api_key:
        raise RerankError("RERANK_API_KEY 不能为空，请检查 backend/.env")

    if not config.model.strip():
        raise RerankError("RERANK_MODEL 不能为空，请检查 backend/.env")

    payload = {
        "model": config.model,
        "query": query,
        "documents": documents,
        #  实测：return_documents 默认就是 False，且 document 字段**始终存在**、值为 null。
        # 显式传 False 是为了表明意图 —— 我们靠 index 映射，不需要它把正文回传一遍。
        "return_documents": False,
    }
    if top_n is not None:
        payload["top_n"] = top_n

    url = f"{config.base_url.rstrip('/')}/rerank"
    headers = {"Authorization": f"Bearer {api_key}"}
    last_error: Exception | None = None

    # 只重试「可能自己会好」的失败：超时 / 网络错误 / 5xx。
    # 4xx 是请求本身有问题（空候选、模型名错、Key 错），重试多少次都一样。
    for attempt in range(config.max_retries + 1):
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=config.timeout)
        except httpx.TimeoutException as exc:
            last_error = exc
            _sleep_backoff(attempt, config.max_retries)
            continue
        except httpx.HTTPError as exc:
            last_error = exc
            _sleep_backoff(attempt, config.max_retries)
            continue

        if resp.status_code == 200:
            results = resp.json().get("results") or []
            return [
                (int(item["index"]), float(item["relevance_score"]))
                for item in results
            ]

        if resp.status_code >= 500:
            last_error = RerankError(
                f"重排序服务返回 {resp.status_code}：{resp.text[:200]}"
            )
            _sleep_backoff(attempt, config.max_retries)
            continue

        # 4xx：立刻抛，不重试
        raise RerankError(f"重排序请求被拒绝（{resp.status_code}）：{resp.text[:200]}")

    raise RerankError(
        f"重排序服务调用失败（已重试 {config.max_retries} 次）：{last_error}"
    )
