"""RAG 检索评估 CLI。

用法（在 backend/ 下）：
    python -m scripts.run_eval --testset data/eval/rag_testset_v2.json --k 3 --user-id 52
    python -m scripts.run_eval --testset data/eval/rag_testset.json --configs baseline,all

    # 也可以直接跑文件
    python scripts/run_eval.py --testset data/eval/rag_testset_v2.json

迁移说明（Task 14）：
    本文件原位于 app/eval/run_eval.py。评估是**离线 CLI**，不属于应用运行时，
    放在 app/ 里会让"app 是库"的边界变模糊。旧路径保留了一个转发模块
    （app/eval/run_eval.py），但已标记 Deprecation，请使用本文件。
"""

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# 让 `python scripts/run_eval.py` 也能 import app.*（不依赖当前工作目录）。
# 本文件位于 backend/scripts/，parent.parent 即 backend/。
# 用 `python -m scripts.run_eval` 时这行无害（backend/ 已在 sys.path）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app.core.config import settings
from app.eval import metrics
from app.rag.vectorstore import fetch_vectors
from app.services import rag_service as rs

# 六组配置：前五组各自只开一项，最后是组合。
# 不用「逐步累加」：那样 +mmr 就等于 all，会重复跑同一配置。

CONFIGS = (
    ("baseline", dict(rerank=False, hybrid=False, rewrite=False, mmr=False)),
    ("rerank_only", dict(rerank=True, hybrid=False, rewrite=False, mmr=False)),
    ("hybrid_only", dict(rerank=False, hybrid=True, rewrite=False, mmr=False)),
    ("rewrite_only", dict(rerank=False, hybrid=False, rewrite=True, mmr=False)),
    ("mmr_only", dict(rerank=False, hybrid=False, rewrite=False, mmr=True)),
    ("all", dict(rerank=True, hybrid=True, rewrite=True, mmr=True)),
)

# 评估指标
_PATCHED = (
    ("dense", "vector_search"),
    ("sparse", "search_sparse"),
    ("rewrite", "rewrite_query"),
    ("rerank", "rerank_documents"),
    ("mmr", "mmr_select"),
)


# ============================================================
# 外部测试资源（版权来源未确认的 PDF）
# ============================================================
# 评测集中引用的多页 PDF 样本版权来源未确认，**不随公开仓库发布**。
# 依赖该文件的用例必须由外部测试资源目录提供：
#   - 未配置 AI_PROJECT_AUDIT_DATA → 这些用例 SKIP（不计入通过数量）；
#   - 已配置但文件缺失 / 不是合法 PDF → FAIL（不得静默跳过）；
#   - 已配置且文件有效 → 执行原有验证逻辑。
# 🔴 刻意不回退到仓库内 data/sample/ 下被 Git 忽略的本地 PDF。
EXTERNAL_SOURCE_NAME = "rag-architecture.pdf"
EXTERNAL_DATA_ENV = "AI_PROJECT_AUDIT_DATA"


def split_external_cases(cases: list[dict]) -> tuple[list[dict], list[dict]]:
    """按是否依赖外部测试资源拆分用例，返回 ``(可运行, 依赖外部资源)``。"""
    runnable: list[dict] = []
    external: list[dict] = []
    for case in cases:
        if case.get("expect_source") == EXTERNAL_SOURCE_NAME:
            external.append(case)
        else:
            runnable.append(case)
    return runnable, external


def plan_external_cases(cases: list[dict], env: str | None = None) -> dict:
    """判定外部测试资源状态并给出可运行用例。

    返回 ``{"status", "runnable", "skipped", "path", "message"}``，
    其中 status ∈ ``none`` / ``skip`` / ``fail`` / ``ready``。
    """
    runnable, external = split_external_cases(cases)
    if not external:
        return {
            "status": "none",
            "runnable": list(cases),
            "skipped": [],
            "path": None,
            "message": "评测集不依赖外部测试资源。",
        }

    root = (os.environ.get(EXTERNAL_DATA_ENV, "") if env is None else env).strip()
    if not root:
        return {
            "status": "skip",
            "runnable": runnable,
            "skipped": [
                {
                    "id": c.get("id"),
                    "expect_source": c.get("expect_source"),
                    "reason": f"未配置外部测试资源目录（{EXTERNAL_DATA_ENV}）",
                }
                for c in external
            ],
            "path": None,
            "message": (
                f"SKIP：{len(external)} 个用例依赖外部测试资源 {EXTERNAL_SOURCE_NAME}，"
                f"未配置环境变量 {EXTERNAL_DATA_ENV}；公开仓库不包含该 PDF"
                "（版权来源未确认）。这些用例已跳过，不计入通过数量。"
            ),
        }

    base = Path(root).expanduser()
    path = next(
        (p for p in (base / EXTERNAL_SOURCE_NAME, base / "sample" / EXTERNAL_SOURCE_NAME)
         if p.exists()),
        base / EXTERNAL_SOURCE_NAME,
    )
    if not path.exists():
        return {
            "status": "fail",
            "runnable": [],
            "skipped": [],
            "path": str(path),
            "message": (
                f"FAIL：已配置 {EXTERNAL_DATA_ENV}，但外部测试资源缺失：{path}"
            ),
        }
    if not path.read_bytes()[:5].startswith(b"%PDF"):
        return {
            "status": "fail",
            "runnable": [],
            "skipped": [],
            "path": str(path),
            "message": f"FAIL：外部测试资源不是合法的 PDF：{path}",
        }

    return {
        "status": "ready",
        "runnable": list(cases),
        "skipped": [],
        "path": str(path),
        "message": f"外部测试资源就绪：{path}",
    }


# 创建一个函数来临时开启或关闭 RAG 的 4 个功能，执行完测试后，无论是否发生异常，都恢复成原来的配置
@contextmanager
def switches(*, rerank: bool, hybrid: bool, rewrite: bool, mmr: bool):
    """临时开启或关闭 RAG 的 4 个功能，执行完测试后，无论是否发生异常，都恢复成原来的配置"""
    # 保存当前配置
    saved = (
        settings.rerank.enabled,
        settings.hybrid.enabled,
        settings.query_rewrite.enabled,
        settings.mmr.enabled,
    )

    # 临时开启或关闭 RAG 的 4 个功能
    settings.rerank.enabled = rerank
    settings.hybrid.enabled = hybrid
    settings.query_rewrite.enabled = rewrite
    settings.mmr.enabled = mmr

    # 执行测试
    try:
        yield
    finally:
        # 恢复原来的配置
        (
            settings.rerank.enabled,
            settings.hybrid.enabled,
            settings.query_rewrite.enabled,
            settings.mmr.enabled,
        ) = saved


# 创建一个函数来统计次数
@contextmanager
def counting():
    """
    统计逻辑调用次数。
    不 patch embedding 对象：vector_search 内部是 langchain 调的 embed_query，
    patch get_embedding() 会牵动 get_vector_store() 的 lru_cache。
    改用「vector_search 1 次 = embed_query 1 次」推导，稳定且不依赖第三方内部。
    """

    # 创建一个字典来统计次数
    # 🔴 必须解包 `for key, _ in _PATCHED`：直接 `for key in _PATCHED` 会让
    #    键变成 ("dense", "vector_search") 这样的元组，之后 calls["dense"] 全部 KeyError。
    calls = {key: 0 for key, _ in _PATCHED}
    # 把原来的函数保存起来，防止后面替换函数时找不回来
    originals = {key: getattr(rs, name) for key, name in _PATCHED}

    # 创建一个工厂函数来统计调用次数
    def make(key, fu):
        """统计调用次数的装饰器"""

        def inner(*args, **kwargs):
            calls[key] += 1
            return fu(*args, **kwargs)

        return inner

    # 用统计调用次数的装饰器替换原来的函数
    for key, name in _PATCHED:
        setattr(rs, name, make(key, originals[key]))

    # 执行测试
    try:
        # 🔴 必须 yield calls 本身：`with counting() as calls` 的 as 绑定的是
        #    yield 出来的值。只写 `yield` 会让 calls 变成 None，
        #    后续 `{**calls}` 会抛 TypeError: 'NoneType' object is not a mapping。
        yield calls
    finally:
        # 恢复原来的函数
        for key, name in _PATCHED:
            setattr(rs, name, originals[key])


# 取回 top-k 的向量算冗余度
def redundancy_of(docs, *, user_id: int):
    """取回 top-k 的向量算冗余度；拿不到向量时返回 None（不填 0）。"""
    # 取出所有主键
    pks = [int(doc.metadata.get("pk")) for doc in docs if doc.metadata.get("pk") is not None]
    # 如果主键数量小于2
    if len(pks) < 2:
        return None
    # 调用 fetch_vectors 函数获取向量
    # 🔴 user_id 在 fetch_vectors 的签名里是 keyword-only（`*, user_id`），
    #    位置传参会抛 TypeError: takes 1 positional argument but 2 were given。
    vectors = fetch_vectors(pks, user_id=user_id)

    # 只保留实际存在的向量值
    picked = [vectors[pk] for pk in pks if pk in vectors]
    # 如果向量数量小于2
    if len(picked) < 2:
        return None

    # 计算冗余度，调用 metrics.redundancy 函数
    return round(metrics.redundancy(picked), 4)


# 对测试集中的一道题，重复执行 RAG 检索，并收集每次运行的结果
def run_case(case: dict, *, k: int, user_id: int, rounds: int, rewrite_on: bool):
    """跑一道题 N 轮，返回原始记录列表（不做任何汇总）。"""
    # 初始化一个空列表来存储每次运行的结果
    records = []
    # 遍历 N 轮
    for _ in range(rounds):
        # 记录当前轮的开始时间
        start_time = time.perf_counter()
        # 调用 rag_service 检索函数，获取结果
        try:
            docs, extras = rs._retrieve(
                case["question"], k, user_id=user_id, use_rewrite=rewrite_on
            )
        except Exception as exc:
            # 如果发生异常，记录异常信息
            records.append({
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - start_time) * 1000, 1)
            })
            # 继续下一轮
            continue
        # 记录当前轮的结束时间
        latency = round((time.perf_counter() - start_time) * 1000, 1)
        # 记录当前轮的结果
        record = {
            "returned": [doc.metadata.get("filename") for doc in docs],
            "latency_ms": latency,
        }

        # 如果有正确答案，则记录返回原始记录列表
        if case["expect_answerable"]:
            # 冻结集（rag_testset.json）是 12.0 时代建的，没有 expect_evidence。
            # 🔴 向后兼容：缺省成空列表 —— metrics._matched 里是 all(...)，
            #    空列表恒为 True，所以块级判定自然退化成「文件名对即命中」，
            #    与 hit_doc 等价。这不是打补丁，是正确的语义降级。
            evidence = case.get("expect_evidence", [])
            # 进行更新
            record.update(
                {
                    "hit": metrics.hit_at_k(docs, expect_source=case["expect_source"],
                                            expect_evidence=evidence),
                    "hit_doc": metrics.hit_doc_at_k(docs, expect_source=case["expect_source"]),
                    "rank": metrics.first_hit_rank(docs, expect_source=case["expect_source"],
                                                   expect_evidence=evidence),
                    # 🔴 没有证据点时 recall 无定义，必须记 None 而不是 0.0 ——
                    #    0.0 会被 _mean 算进均值，把冻结集的 recall 拉到 0。
                    "recall": (
                        round(metrics.recall_at_k(
                            docs,
                            expect_source=case["expect_source"],
                            expect_evidence=evidence,
                        ), 4)
                        if evidence else None
                    ),
                    "redundancy": redundancy_of(docs, user_id=user_id),
                    "doc_coverage": metrics.doc_coverage(docs),
                    "rewritten_queries": extras,
                })
        else:
            scores = [
                d.metadata.get("rerank_score")
                for d in docs
                if d.metadata.get("rerank_score") is not None
            ]
            record.update({
                "top1": docs[0].metadata.get("filename") if docs else None,
                "max_rerank": round(max(scores), 4) if scores else None,
                "rerank_scores": [round(s, 4) for s in scores],
            })

        records.append(record)
    return records


def _mean(values):
    picked = [v for v in values if v is not None]
    return round(float(np.mean(picked)), 4) if picked else None


def _std(values):
    picked = [v for v in values if v is not None]
    return round(float(np.std(picked)), 4) if picked else None


def summarize(case_results: list[dict]) -> dict:
    """把逐题逐轮记录汇总成指标。二元用多数投票，连续用均值 + 标准差。"""
    answerable = [r for r in case_results if r["expect_answerable"]]
    no_answer = [r for r in case_results if not r["expect_answerable"]]

    total = len(answerable)
    hit_flags = [r["hit_majority"] for r in answerable]
    doc_flags = [r["hit_doc_majority"] for r in answerable]

    # MRR：先按轮算「该轮的 MRR」，再看三轮的均值与波动
    rounds = max((len(r["rounds"]) for r in answerable), default=1)
    mrr_by_round = []
    for index in range(rounds):
        values = []
        for record in answerable:
            if index < len(record["rounds"]) and "rank" in record["rounds"][index]:
                values.append(metrics.reciprocal_rank(record["rounds"][index]["rank"]))
        mrr_by_round.append(round(float(np.mean(values)), 4) if values else 0.0)

    latencies = [
        rec["latency_ms"]
        for record in case_results
        for rec in record["rounds"]
        if "latency_ms" in rec
    ]

    # 🔴 连续指标只在「正常完成的轮次」上统计。
    #    检索抛异常的轮次只写了 error + latency_ms，没有 recall / redundancy / doc_coverage。
    #    用 rec["recall"] 会直接 KeyError（实测踩过），必须过滤 + .get()。
    valid = [
        rec
        for record in answerable
        for rec in record["rounds"]
        if "error" not in rec
    ]

    return {
        "hit_at_k": {
            "count": f"{sum(1 for f in hit_flags if f)}/{total}",
            "value": round(sum(1 for f in hit_flags if f) / total, 4) if total else None,
        },
        "hit_doc_at_k": {
            "count": f"{sum(1 for f in doc_flags if f)}/{total}",
            "value": round(sum(1 for f in doc_flags if f) / total, 4) if total else None,
            "block_level_miss": sum(1 for d, h in zip(doc_flags, hit_flags) if d and not h),
        },
        "mrr": {
            "by_round": mrr_by_round,
            "mean": _mean(mrr_by_round),
            "std": _std(mrr_by_round),
        },
        "recall_at_k": {
            "mean": _mean([rec.get("recall") for rec in valid]),
        },
        "redundancy": {
            "mean": _mean([rec.get("redundancy") for rec in valid]),
            "std": _std([rec.get("redundancy") for rec in valid]),
        },
        "doc_coverage": {
            "mean": _mean([rec.get("doc_coverage") for rec in valid]),
        },
        "latency_ms": {
            "p50": round(metrics.percentile(latencies, 50), 1),
            "p95": round(metrics.percentile(latencies, 95), 1),
            "samples": len(latencies),
        },
        "error_rounds": sum(
            1 for record in case_results for rec in record["rounds"] if "error" in rec
        ),
        "no_answer_cases": len(no_answer),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="RAG 检索评估")
    parser.add_argument("--testset", default="data/eval/rag_testset_v2.json")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--user-id", type=int, default=52)
    parser.add_argument("--configs", default="", help="逗号分隔；留空 = 全部 6 组")
    parser.add_argument("--rounds", type=int, default=0,
                        help="覆盖轮次；0 = 含 rewrite 的组 3 轮，其他 1 轮")
    parser.add_argument("--out", default="", help="输出路径；留空自动按时间戳命名")
    args = parser.parse_args()

    testset = json.loads(Path(args.testset).read_text(encoding="utf-8"))
    all_cases = testset["cases"]
    for case in all_cases:
        if case["expect_answerable"] and not case.get("expect_source"):
            raise ValueError(f"{case['id']} 可答案但缺 expect_source")

    # 🔴 外部测试资源判定：依赖版权来源未确认 PDF 的用例，
    #    未配置 → SKIP（不计入通过）；已配置但缺失/非法 → FAIL（不得静默跳过）。
    plan = plan_external_cases(all_cases)
    print(f"\n{plan['message']}", flush=True)
    if plan["status"] == "fail":
        return 1
    cases = plan["runnable"]

    wanted = [name for name in args.configs.split(",") if name] or [n for n, _ in CONFIGS]
    unknown = set(wanted) - {n for n, _ in CONFIGS}
    if unknown:
        raise ValueError(f"未知配置: {sorted(unknown)}")

    started_at = datetime.now()
    result = {
        "task": "Task 12.6 RAG 检索评估",
        "date": started_at.strftime("%Y-%m-%d %H:%M:%S"),
        "testset": args.testset,
        "testset_frozen": bool(testset.get("frozen")),
        # 🔴 口径标注：同一 hit@k 在两套测试集里含义不同。
        #    doc_only = 只有文件名判定（冻结集，无 expect_evidence）
        #    block    = 文件名 + 块内证据（扩展集）
        #    不加这个标注，将来「冻结集 6/6」和「v2 33/36」会被误认为可直接比较。
        "evidence_level": (
            "block"
            if all(c.get("expect_evidence") for c in cases if c["expect_answerable"])
            else "doc_only"
        ),
        "cases_total_in_testset": len(all_cases),
        "cases_total": len(cases),
        "cases_answerable": sum(1 for c in cases if c["expect_answerable"]),
        # 🔴 外部测试资源状态：被跳过的用例不得计入通过数量。
        "external_resource": {
            "name": EXTERNAL_SOURCE_NAME,
            "env": EXTERNAL_DATA_ENV,
            "status": plan["status"],
            "path": plan["path"],
            "skipped_count": len(plan["skipped"]),
            "skipped_cases": plan["skipped"],
        },
        "k": args.k,
        "user_id": args.user_id,
        "env": {
            "collection": settings.vectorstore.collection_name,
            "candidate_k": settings.rerank.candidate_k,
            "dense_k": settings.hybrid.dense_k,
            "sparse_k": settings.hybrid.sparse_k,
            "rrf_k": settings.hybrid.rrf_k,
            "max_queries": settings.query_rewrite.max_queries,
            "mmr_lambda": settings.mmr.lambda_mult,
            "mmr_pool_k": settings.mmr.pool_k,
        },
        "configs": [],
    }

    if not cases:
        print("\n没有可评估的用例（全部依赖未配置的外部测试资源，已跳过）。", flush=True)

    # 全部用例都被跳过时不再跑配置循环，避免对空结果做指标汇总。
    for name, flags in (CONFIGS if cases else ()):
        if name not in wanted:
            continue
        rounds = args.rounds or (3 if flags["rewrite"] else 1)
        print(f"\n[{name}] rounds={rounds} switches={flags}", flush=True)

        case_results = []
        with switches(**flags), counting() as calls:
            for case in cases:
                records = run_case(
                    case,
                    k=args.k,
                    user_id=args.user_id,
                    rounds=rounds,
                    rewrite_on=flags["rewrite"],
                )
                entry = {
                    "id": case["id"],
                    "category": case["category"],
                    "expect_answerable": case["expect_answerable"],
                    "rounds": records,
                }
                if case["expect_answerable"]:
                    hits = [r.get("hit", False) for r in records]
                    docs_hit = [r.get("hit_doc", False) for r in records]
                    entry["hit_majority"] = metrics.majority(hits)
                    entry["hit_doc_majority"] = metrics.majority(docs_hit)
                    entry["hit_by_round"] = hits
                case_results.append(entry)

        summary = summarize(case_results)
        summary["cost"] = {
            **calls,
            "embedding_calls": calls["dense"] + calls["mmr"],
            "llm_calls": calls["rewrite"],
        }
        print(
            f"  hit@k {summary['hit_at_k']['count']} | "
            f"mrr {summary['mrr']['mean']} | "
            f"redundancy {summary['redundancy']['mean']} | "
            f"p50 {summary['latency_ms']['p50']}ms",
            flush=True,
        )

        result["configs"].append({
            "name": name,
            "switches": flags,
            "rounds": rounds,
            "metrics": summary,
            "cases": case_results,
        })

    baseline = next((c for c in result["configs"] if c["name"] == "baseline"), None)
    if baseline:
        result["comparison_vs_baseline"] = {
            c["name"]: {
                "hit_delta": round(
                    (c["metrics"]["hit_at_k"]["value"] or 0)
                    - (baseline["metrics"]["hit_at_k"]["value"] or 0), 4
                ),
                "mrr_delta": round(
                    (c["metrics"]["mrr"]["mean"] or 0)
                    - (baseline["metrics"]["mrr"]["mean"] or 0), 4
                ),
                "redundancy_delta": round(
                    (c["metrics"]["redundancy"]["mean"] or 0)
                    - (baseline["metrics"]["redundancy"]["mean"] or 0), 4
                ),
            }
            for c in result["configs"] if c["name"] != "baseline"
        }

    out = args.out or f"data/eval/eval-12.6-{started_at:%Y%m%d-%H%M%S}.json"
    Path(out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
