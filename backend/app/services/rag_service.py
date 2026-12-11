"""RAG 业务层 —— 检索-重排 → 组装上下文 → 调模型。

与 ChatService 的区别：
    本层需要检索（Task 11 的 vectorstore），但不碰数据库，
    所以同样不注入 Repository。

🔴 为什么用「分两步」而不是一条 LCEL 链：
    纯 LCEL 链 {"context": retriever|fmt, "question": RunnablePassthrough()}
    | QA_PROMPT | llm | StrOutputParser() 返回的是 str，sources 会丢。
    实测见 docs/后端架构说明.md「RAG 链的三种组装方式」。
    分两步让 sources 天然带分数，前端可直接展示相关度。
"""

import logging
import time

from langchain_core.documents import Document

from app.core.config import settings
from app.core.llm import get_llm
from app.api.request_id import new_request_id
from app.core.embeddings import get_embedding
from app.prompts.document_prompts import QA_PROMPT
from app.rag.reranker import rerank_documents
from app.rag import deletion_visibility
from app.rag.evidence_shadow import observe_rag_shadow
from app.rag.evidence_shadow import EVIDENCE_GATE, build_rag_evidence
from app.rag.evidence_hint import build_rag_hint
from app.rag.evidence_scope import build_answer_scope, check_answer_scope
from app.rag import evidence_enforce
from app.rag.evidence_enforce import ENFORCE_MODEL_TAG
from app.rag.evidence_snapshot import (
    EvidenceSnapshotStore,
    build_base_snapshot,
    build_evidence,
    get_default_store,
    safe_write,
)
from app.rag.untrusted_context import (
    format_docs as _format_docs_shared,
    new_nonce,
    wrap_untrusted_evidence,
)
from app.rag.retrieval_status import (
    REFUSE_TEXT,
    RetrievalError,
    RetrievalOutcome,
    RetrievalStatus,
    classify_exception,
    has_usable_evidence,
)
from app.schemas.rag import RagAnswer, SearchRequest, SearchResponse, SourceItem
from app.rag.hybrid import rrf_fuse_many
from app.rag.vectorstore import search as vector_search
from app.rag.vectorstore import search_sparse
from app.rag.query_rewrite import rewrite_query
from app.rag.mmr import mmr_select
from app.rag.vectorstore import fetch_vectors

logger = logging.getLogger(__name__)


def format_docs(docs: list[Document]) -> str:
    """把检索到的文档块拼成带来源标注的上下文（**不含定界符**）。

    标注来源是为了让模型在回答时能引用，也方便人在排查时看清
    「模型到底看到了什么」。

    🔴 RAG-03：实现委托给 `app.rag.untrusted_context.format_docs` ——
       `evidence_snapshot.build_evidence()` 必须用**同一个**逐条序列化函数，
       否则「重建文本 == 真实 context」的一致性校验会失效。
       来源标注（filename）在这里被清洗：它是用户可控字段。
    """
    return _format_docs_shared(docs)


def _slot_snapshot_fields(hint) -> dict:
    """阶段26：把答案槽位写进快照（只读、只增字段，不影响回答）。

    - 槽位由 `analyze_answer_slots` 用**本次请求的真实 EvidenceItem** 算出；
    - evidence_id 与 Gate 内部一致（同一个 item 对象）；
    - 不写证据正文，只写类型/状态/取值（截断）。
    """
    slots = tuple(getattr(hint, "answer_slots", ()) or ()) if hint else ()
    return {
        "answer_type": (getattr(hint, "answer_type", "") or None) if hint else None,
        "answer_slots": [
            {
                "slot_id": getattr(slot, "slot_id", ""),
                "slot_type": getattr(slot, "slot_type", ""),
                "required": bool(getattr(slot, "required", False)),
                "status": getattr(slot, "status", ""),
                "extracted_value": str(getattr(slot, "extracted_value", ""))[:120],
                "evidence_ids": list(getattr(slot, "evidence_ids", ()))[:3],
            }
            for slot in slots
        ],
        "slot_rule_version": (
            getattr(slots[0], "rule_version", None) if slots else None
        ),
    }


def _to_source_items(docs: list[Document]) -> list[SourceItem]:
    """把重排后的 Document 转成 SourceItem。

    两个分数都在 metadata 里：
        vector_score  向量召回相似度（_retrieve 写入）
        rerank_score  重排序相关性分数（rerank_documents 写入，未启用时不存在）
    """
    items: list[SourceItem] = []
    for doc in docs:  # ← 不再解包 tuple
        meta = doc.metadata
        page = meta.get("page")
        if not isinstance(page, int) or page < 0:
            page = None
        items.append(
            SourceItem(
                filename=meta.get("filename", ""),
                source=meta.get("source", ""),
                file_type=meta.get("file_type", ""),
                score=meta.get("vector_score"),
                bm25_score=meta.get("bm25_score"),
                rerank_score=meta.get("rerank_score"),
                page=page,
                h1=meta.get("h1"),
                h2=meta.get("h2"),
                h3=meta.get("h3"),
            )
        )
    return items


# 负责向量召回，并根据配置决定是否重排序
def _retrieve(
        question: str,
        k: int,
        *,
        user_id: int,
        use_rewrite: bool = False,
) -> list[Document]:
    """
    召回 →（可选）改写扩召回 →（可选）RRF →（可选）重排。
    返回 (docs, extra_queries)：
     extra_queries 只含**改写出来的**查询（不含原问题），用于对外展示。
    """
    # 调用配置文件
    rerank_config = settings.rerank
    history_config = settings.hybrid
    rewrite_config = settings.query_rewrite
    mmr_config = settings.mmr

    # 创建一个空列表来存储改写的问题
    extras: list[str] = []
    # 如果需要改写，就调用改写模型
    if use_rewrite and rewrite_config.enabled:
        # 调用改写模型
        extras = rewrite_query(
            question, max_queries=rewrite_config.max_queries,
        )
    # 把原问题和改写的问题都添加到queries中
    queries = [question, *extras]

    # ---- 召回 ----
    # 每个 query 各跑一次向量召回；Hybrid 时再对**原问题**补一路 BM25
    # （BM25 是字面匹配，对改写出来的表达收益低，刻意不跑）

    # 语言义似度召回, 对每个查询都跑一次向量召回
    dense_lists = [
        vector_search(
            q,
            k=history_config.dense_k if history_config.enabled else max(rerank_config.candidate_k, k),
            user_id=user_id)
        for q in queries
    ]
    # 开启混合召回
    if history_config.enabled:
        # 调用关键字检索
        sparse = search_sparse(
            question, k=history_config.sparse_k, user_id=user_id
        )
        # 合并向量召回和关键字召回
        fused = rrf_fuse_many(
            [*dense_lists, sparse],
            score_keys=["vector_score"] * len(queries) + ["bm25_score"],
            rrf_k=history_config.rrf_k,
        )
    # 关闭混合召回,开启多问题召回
    elif len(dense_lists) > 1:
        fused = rrf_fuse_many(
            dense_lists,
            score_keys=["vector_score"] * len(queries),
            rrf_k=history_config.rrf_k,
        )
    # 只有一个查询，直接返回向量召回结果
    else:
        # 单 query 且无 Hybrid
        fused = [
            Document(
                page_content=doc.page_content,
                metadata={
                    **doc.metadata,
                    "vector_score": score,
                }
            )
            for doc, score in dense_lists[0]
        ]

    # ---- MMR 去冗余（可选，默认关闭）----
    # 必须在 rerank 之前：MMR 用向量相似度判冗余，rerank 用交叉编码器判相关性。
    # 实测放在 rerank 之后，#6 从 hit 变 MISS（6/6 → 5/6）。
    # 关闭时这段不执行，fused 与 Task 12.3 逐字相同（回退干净）。
    # 开启去冗余筛选
    if mmr_config.enabled and len(fused) > 1:
        # 取出候选文档, 取前 mmr_config.pool_k 个
        pool = fused[:mmr_config.pool_k]
        # 取出向量的主键
        pool_pks = [
            int(doc.metadata["pk"]) for doc in pool if doc.metadata.get("pk") is not None
        ]
        # 文档相似性向量
        vector = fetch_vectors(pool_pks, user_id=user_id)
        # 问题向量
        query_vector = get_embedding().embed_query(question)
        # 调用MMR模型
        fused = mmr_select(
            pool,
            query_vector=query_vector,
            vectors=vector,
            k=max(rerank_config.candidate_k, k),
            lambda_mult=mmr_config.lambda_mult,
        )

    # 不开启重排序
    if not rerank_config.enabled:
        # 🔴 RAG-01：最终结果再过一遍删除隔离（Milvus 侧排除之外的兜底）。
        return deletion_visibility.filter_documents(fused[:k]), extras

    candidates = fused[: max(rerank_config.candidate_k, k)]
    # 调用重排序模型
    reranked = rerank_documents(question, candidates, k)
    # 🔴 RAG-01：重排之后仍可能混入删除中的块（候选在重排期间才被删除），
    #    必须在**最终返回**上过滤，而不是只依赖某个中间过滤函数。
    return deletion_visibility.filter_documents(reranked), extras


def retrieve_with_status(
        question: str,
        k: int,
        *,
        user_id: int,
        use_rewrite: bool = False,
) -> RetrievalOutcome:
    """在 `_retrieve` 外包一层状态，不改变检索算法本身。

    - 正常空结果 -> NO_DOCS（不抛异常）
    - 任何异常 -> ERROR（带 error_code / 安全文案 / 内部诊断）
    - 有结果 -> SUCCESS

    保留 `_retrieve` 的原始签名与返回值，避免影响既有调用方与测试。
    """
    try:
        docs, extras = _retrieve(
            question, k, user_id=user_id, use_rewrite=use_rewrite
        )
    except Exception as exc:
        code, public_message, http_status = classify_exception(exc)
        # 只记类型与错误码，不把异常原文（可能含连接串/密钥）写进日志
        logger.warning("检索失败 | code=%s type=%s", code, type(exc).__name__)
        return RetrievalOutcome(
            docs=[],
            extras=[],
            status=RetrievalStatus.ERROR,
            error_code=code,
            error_type=type(exc).__name__,
            public_message=public_message,
            http_status=http_status,
            internal_detail=str(exc)[:500],
        )

    if not docs:
        return RetrievalOutcome(docs=[], extras=extras, status=RetrievalStatus.NO_DOCS)

    return RetrievalOutcome(docs=docs, extras=extras, status=RetrievalStatus.SUCCESS)


def _outcome_or_raise(outcome: RetrievalOutcome) -> RetrievalOutcome:
    """RAG 服务用：ERROR 必须抛给路由映射成 5xx，不能返回成空结果。"""
    if outcome.status is RetrievalStatus.ERROR:
        raise RetrievalError(
            code=outcome.error_code or "retrieval_failed",
            public_message=outcome.public_message or "检索服务暂时不可用，请稍后重试",
            http_status=outcome.http_status or 503,
            error_type=outcome.error_type or "",
            internal_detail=outcome.internal_detail or "",
        )
    return outcome


class RagService:
    """RAG 服务：检索与带引用的回答。

    本层不处理 HTTP，所以不 import FastAPI。
    """

    def __init__(self, snapshot_store: EvidenceSnapshotStore | None = None) -> None:
        # 证据快照存储：默认走进程内单例（路径由 EVIDENCE_SNAPSHOT_DIR 决定）；
        # 测试可注入独立路径的 store。
        self._snapshot_store = snapshot_store or get_default_store()

    # 纯检索：不调用模型，可缓存、可限流、不花钱。
    def search(
            self,
            payload: SearchRequest,
            *,
            user_id: int,
            request_id: str | None = None,
    ) -> SearchResponse:
        """按语义相似度检索文档块，返回来源列表。

        request_id 由路由层从请求追踪中间件取出后显式传入；
        直接调用（测试/脚本）时可为 None。
        """
        t0 = time.perf_counter()
        outcome = _outcome_or_raise(
            retrieve_with_status(payload.question, k=payload.k, user_id=user_id)
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        return SearchResponse(
            question=payload.question,
            sources=_to_source_items(outcome.docs),
            elapsed_ms=elapsed_ms,
            rewritten_queries=None,
            status=outcome.status.value,
        )

    # 检索 + 生成：花钱，所以要认证。
    def answer(
            self,
            payload: SearchRequest,
            *,
            user_id: int,
            request_id: str | None = None,
    ) -> RagAnswer:
        """检索相关资料，交给模型生成带来源的回答。

        如果资料里没有答案，QA_PROMPT 的指令会让模型回答
        「根据现有资料无法回答」而不是编造。

        request_id 由路由层传入；直接调用（测试/脚本）时可为 None，
        此时在 Service 边界生成一个，保证 Shadow 与业务使用同一个值。
        """
        t0 = time.perf_counter()

        # Shadow 需要一个确定的 request_id：优先用路由传入的，
        # 非 HTTP 入口（测试/脚本）才在 Service 边界生成，Shadow 自身不再生成。
        trace_id = request_id or new_request_id()

        # 证据快照骨架：request_id 与业务/Shadow 完全一致（复用 16E-1 链路）。
        # 🔴 user_id 来自认证上下文（本方法入参），是快照归属的唯一来源。
        snapshot = build_base_snapshot(
            request_id=trace_id, user_id=user_id,
            question=payload.question, query=payload.question,
        )

        # 第一步：检索（异常 -> RetrievalError；正常空结果 -> NO_DOCS）
        outcome = retrieve_with_status(
            payload.question, k=payload.k, user_id=user_id, use_rewrite=True
        )
        # 阶段21：用**本次请求的最终证据项**生成 EvidenceHint。
        # 纯函数：不读 Gold、不检索、不调任何模型；items 与 Shadow/Gate 同源。
        gate_items = build_rag_evidence(outcome)
        hint = build_rag_hint(
            payload.question, gate_items, retrieval_status=outcome.status,
        )
        # Shadow：只观察/记录，不改变 outcome、context、sources、answer 或异常处理
        observe_rag_shadow(
            outcome, user_id=user_id, question=payload.question,
            request_id=trace_id, hint=hint,
        )
        try:
            outcome = _outcome_or_raise(outcome)
        except RetrievalError:
            # 检索异常：记录 error 状态，绝不记成"知识库没有答案"。
            snapshot.update(
                status="error",
                error_code=outcome.error_code or "retrieval_failed",
                generation_status="not_attempted",
            )
            safe_write(self._snapshot_store, snapshot)
            raise

        docs, extras = outcome.docs, outcome.extras
        sources = _to_source_items(docs)

        # 第二步：组装上下文
        context = format_docs(docs)

        # 证据快照：采集**最终传给 LLM 的 docs**（rerank 后 top-k），
        # 并校验 prompt 片段与真实 context 是否逐字一致。
        evidences, consistency = build_evidence(docs, context)
        snapshot.update(
            status=outcome.status.value,
            rewritten_queries=list(extras or []),
            executed_queries=[payload.question, *(extras or [])],
            evidences=evidences,
            evidence_count=len(evidences),
            prompt_consistency=consistency,
        )

        # 🔴 RAG-02：无有效证据时**确定性拒答**。
        #   这是硬性安全不变量，**不依赖** `enforce_rag` 开关 —— 运维可以关掉
        #   EvidenceGate 的相关性裁决，但不能关掉"没有证据就不许生成答案"。
        #
        #   覆盖三种情况（`docs` 非空不等于有证据）：
        #     * 检索状态 NO_DOCS（Retriever 返回空列表 / 用户隔离后无权限范围内文档）；
        #     * Document 列表非空但正文全部为空或纯空白；
        #     * 所有结果在现有安全过滤后都被排除。
        #
        #   满足：最终答案生成 LLM 调用次数为 0、不伪造 sources、不生成虚假引用、
        #   返回与现有契约兼容的固定拒答结果（status="no_docs"）。
        if not has_usable_evidence(docs):
            snapshot.update(
                generation_status="refused_no_evidence",
                answer=REFUSE_TEXT,
                model=ENFORCE_MODEL_TAG,
            )
            safe_write(self._snapshot_store, snapshot)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return RagAnswer(
                question=payload.question,
                answer=REFUSE_TEXT,
                # 拒答不引用任何文档，避免"看起来有依据"
                sources=[],
                model=ENFORCE_MODEL_TAG,
                elapsed_ms=elapsed_ms,
                rewritten_queries=extras or None,
                status="no_docs",
            )

        # Enforce（默认关闭）：用本次已检索到的证据做最终裁决。
        # 不重复检索、不额外调 LLM、不改证据、不改 request_id。
        if evidence_enforce.is_enabled("rag"):
            gate_decision = EVIDENCE_GATE.evaluate(
                outcome.status, gate_items, hint=hint
            )
            verdict = evidence_enforce.decide(outcome, gate_decision, path="rag")
            if verdict.refused:
                scope = build_answer_scope(hint, gate_items)
                snapshot.update(
                    generation_status="success",
                    answer=verdict.answer,
                    model=ENFORCE_MODEL_TAG,
                    enforce=verdict.as_metadata(),
                    # 阶段24：观察用——记录"本可作答的范围"（不影响回答）
                    answer_scope=scope.as_dict(),
                    # 阶段26：答案槽位（同样只观测）
                    **_slot_snapshot_fields(hint),
                )
                safe_write(self._snapshot_store, snapshot)
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                return RagAnswer(
                    question=payload.question,
                    answer=verdict.answer,
                    # 拒答不引用任何文档，避免"看起来有依据"
                    sources=[],
                    model=ENFORCE_MODEL_TAG,
                    elapsed_ms=elapsed_ms,
                    rewritten_queries=extras or None,
                    status=outcome.status.value,
                )

        # 第三步：交给模型
        # 🔴 RAG-03：检索内容**绝不**进 System Message。
        #   `QA_PROMPT` 的 system 只含可信规则；这里把 context 用
        #   **本次调用专属的 nonce** 包装成受控数据块，再交给 human 消息。
        #
        #   🔴 nonce 必须用 `new_nonce()`（CSPRNG），**不能**用 request_id 派生：
        #   `X-Request-ID` 只要匹配 `^[A-Za-z0-9._:-]{8,128}$` 就会被直接采用，
        #   恶意客户端可以固定它，从而固定 nonce 并复用伪造的定界符。
        #
        #   `build_evidence(docs, context)` 用的仍是未包装的 context，
        #   所以证据快照的一致性校验不受影响。
        evidence_block = wrap_untrusted_evidence(context, nonce=new_nonce())
        messages = QA_PROMPT.format_messages(
            context=evidence_block,
            question=payload.question,
        )
        try:
            msg = get_llm().invoke(messages)
        except Exception:
            # 生成失败：保留已获得的检索证据，记录 generation_status=error。
            snapshot.update(generation_status="error")
            safe_write(self._snapshot_store, snapshot)
            raise

        answer = str(msg.content)
        model_name = (msg.response_metadata or {}).get("model_name") or settings.llm.model
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        # 阶段24：观察用——作答范围 + 答案后校验（只写快照，不改回答/不改API）
        scope = build_answer_scope(hint, gate_items)
        scope_check = check_answer_scope(answer, gate_items, hint)
        snapshot.update(
            generation_status="success",
            answer=answer,
            model=model_name,
            answer_scope=scope.as_dict(),
            answer_scope_check=scope_check.as_dict(),
            # 阶段26：答案槽位（同样只观测，不改回答）
            **_slot_snapshot_fields(hint),
        )
        safe_write(self._snapshot_store, snapshot)

        return RagAnswer(
            question=payload.question,
            answer=answer,
            sources=sources,
            # 优先用上游回的真实模型名，拿不到才退回配置里的名字。
            model=model_name,
            elapsed_ms=elapsed_ms,
            rewritten_queries=extras or None,
            status=outcome.status.value,
        )
