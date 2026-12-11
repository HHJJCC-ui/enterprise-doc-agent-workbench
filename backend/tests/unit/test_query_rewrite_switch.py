"""QueryRewrite 双开关语义测试（Task 14 Step 5）。

背景：改写在 12.6 的 42 例上没有 hit@k 净收益、却带来约 20 倍延迟，
      因此**默认关闭**（`QueryRewriteSettings.enabled = False`）。

双开关的分工（这是设计，不是 bug）：
    use_rewrite（调用方）  表示"这个接口允许改写"  —— /chat/rag 传 True，/search 传 False
    config.enabled（全局） 表示"改写功能是否开启"  —— 默认 False

    两者都 True 才真正调用 rewrite_query。

本文件用 monkeypatch 隔离 Milvus / LLM，只验证开关判断，不碰外部服务。
"""
from langchain_core.documents import Document

from app.core.config import settings
from app.services import rag_service as rs


def _doc(pk: int = 1) -> Document:
    return Document(page_content=f"chunk-{pk}", metadata={"pk": pk, "filename": "f.md"})


def _patch_pipeline(monkeypatch, *, rewrite_calls: list, dense_calls: list) -> None:
    """把检索链路替换成纯内存实现，只记录调用次数。"""
    # 最简分支：单 query + hybrid 关 + rerank 关 -> _retrieve 直接构造 fused
    monkeypatch.setattr(settings.hybrid, "enabled", False)
    monkeypatch.setattr(settings.rerank, "enabled", False)
    monkeypatch.setattr(settings.mmr, "enabled", False)

    def fake_rewrite(question, *, max_queries):
        rewrite_calls.append(question)
        return ["改写后的查询"]

    def fake_vector_search(query, k, *, user_id):
        dense_calls.append(query)
        return [(_doc(), 0.9)]

    monkeypatch.setattr(rs, "rewrite_query", fake_rewrite)
    monkeypatch.setattr(rs, "vector_search", fake_vector_search)


# ---------- 配置默认值 ----------

def test_config_default_is_disabled() -> None:
    # Task 14 Step 5 的核心断言：默认关闭
    assert settings.query_rewrite.enabled is False


def test_env_can_enable(monkeypatch) -> None:
    from app.core.config import Settings
    monkeypatch.setenv("QUERY_REWRITE_ENABLED", "true")
    assert Settings().query_rewrite.enabled is True


# ---------- 双开关语义 ----------

def test_disabled_config_skips_rewrite_even_if_caller_requests_it(monkeypatch) -> None:
    """默认配置下，即使 /chat/rag 传 use_rewrite=True，也不调改写模型。"""
    calls: list = []
    dense: list = []
    _patch_pipeline(monkeypatch, rewrite_calls=calls, dense_calls=dense)
    monkeypatch.setattr(settings.query_rewrite, "enabled", False)

    docs, extras = rs._retrieve("问题", 3, user_id=1, use_rewrite=True)

    assert calls == []                 # 没有调用改写
    assert extras == []                # 没有额外查询
    assert len(dense) == 1             # 只用原问题检索了一次
    assert len(docs) == 1


def test_enabled_config_and_caller_triggers_rewrite(monkeypatch) -> None:
    """两个开关都打开时，才会真正改写，并用多路检索。"""
    calls: list = []
    dense: list = []
    _patch_pipeline(monkeypatch, rewrite_calls=calls, dense_calls=dense)
    monkeypatch.setattr(settings.query_rewrite, "enabled", True)

    docs, extras = rs._retrieve("问题", 3, user_id=1, use_rewrite=True)

    assert calls == ["问题"]           # 调用了改写
    assert extras == ["改写后的查询"]
    assert len(dense) == 2             # 原问 + 1 条改写
    assert "改写后的查询" in dense


def test_search_endpoint_never_rewrites(monkeypatch) -> None:
    """/search 传 use_rewrite=False，即使配置开启也不改写。"""
    calls: list = []
    dense: list = []
    _patch_pipeline(monkeypatch, rewrite_calls=calls, dense_calls=dense)
    monkeypatch.setattr(settings.query_rewrite, "enabled", True)

    docs, extras = rs._retrieve("问题", 3, user_id=1, use_rewrite=False)

    assert calls == []
    assert extras == []
    assert len(dense) == 1
