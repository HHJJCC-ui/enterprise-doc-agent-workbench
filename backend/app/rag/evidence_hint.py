"""运行时 EvidenceHint 生成（阶段21）。

定位（务必先读）：
    这是一个**词面覆盖 + 结构约束**的保守启发式，**不是语义理解**。
    它能回答的问题是：「本次检索到的证据里，是否在**同一块**中覆盖了问题的主要词面？」；
    它**不能**回答：「这些证据在语义上是否真的支撑一个正确答案？」。

因此：
    - 只有高置信的窄条件才给 SUFFICIENT；
    - 其余给 PARTIAL / INSUFFICIENT / UNKNOWN；
    - 无法判断时给 UNKNOWN，由 EvidenceGate 保守拒答（不强行放行）。

约束：
    - 纯函数：不读文件、不读 Gold、不调 LLM/Embedding/Reranker、不检索；
    - 无跨请求缓存：每次调用只用传入的 docs；
    - 不使用 rerank 分数作为放行依据（仅记录在 reason 中供观察）。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from app.rag.evidence_gate import (
    EvidenceConflict,
    EvidenceHint,
    EvidenceItem,
    EvidenceSufficiency,
)
from app.rag.retrieval_status import RetrievalStatus

# 阶段26：答案槽位校验。answer_slot 只依赖 evidence_gate，不会形成循环导入。
from app.rag.answer_slot import analyze_answer_slots

HINT_RULE_VERSION = "hint-v2"

# 权重：ASCII/专名（RAG、JWT、yield、bge-m3）比中文词更能锚定主题
WEIGHT_ASCII = 2.0
WEIGHT_CJK = 1.0

# 判定阈值（保守）
SUFFICIENT_COVERAGE = 0.85
PARTIAL_COVERAGE = 0.50
MIN_CJK_TERMS_FOR_SUFFICIENT = 2

# 中文虚词/疑问词：不承载"问什么"的信息，参与匹配只会稀释覆盖率
_CJK_STOPWORDS = {
    "什么", "怎么", "怎样", "如何", "哪些", "哪个", "哪里", "多少", "是否", "为什么",
    "请问", "一下", "可以", "需要", "应该", "我们", "你们", "他们", "这个", "那个",
    "一个", "两个", "几个", "以及", "还是", "或者", "但是", "因为", "所以", "如果",
    "的", "了", "吗", "呢", "吧", "啊", "是", "有", "和", "与", "及", "在", "对",
    "从", "把", "被", "这", "那", "其", "里", "中", "上", "下", "之", "并", "而",
    "都", "也", "很", "会", "能", "要", "就", "才", "再", "又", "还",
}

_EN_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "on", "for",
    "and", "or", "how", "what", "which", "why", "when", "where", "do", "does",
    "did", "can", "could", "should", "would", "it", "this", "that", "with",
}

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{1,}")
# 数值声明：数字 + 单位（用于冲突检测）
# 只认真正的度量单位；刻意排除"个/个字"这类泛用量词——
# "第 8 个环节"是序号，不是数值声明，混进来会产生假冲突。
_NUM_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(字节|字符|天|小时|分钟|毫秒|秒|GB|MB|KB|TB|维|倍|%)"
)
# 序数标记：紧邻"第"的数字是编号，不是可比较的取值
_ORDINAL_RE = re.compile(r"第\s*$")

# ---- 阶段23：数值 / 否定 / 条件 ----
# 明确的"问数"词：出现这些词，答案里必须给出数字，否则不能判 SUFFICIENT
_QUANTITY_RE = re.compile(
    r"多少|几个|几条|几次|几天|几秒|几分|几时|阈值|上限|下限|比例|百分比|百分之|大小|长度|数量|条数|维度|时长|间隔|版本"
)
# 否定标记（刻意收窄，避免"不同/不仅"这类词误伤）
_NEGATION_RE = re.compile(
    r"不支持|不允许|不能|不可以|不应|不该|未启用|未开启|不存在|无需|不是|不会|无法|禁止|没有"
)
# 条件/限定标记
_CONDITION_RE = re.compile(r"默认|仅当|只有|必须|除非|情况下")
# 中文数字
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUM_CHARS = "".join(list(_CN_DIGITS) + list(_CN_UNITS))
_CN_SEQ_RE = re.compile(f"[{_CN_NUM_CHARS}]+")


def _cn_to_int(seq: str) -> int | None:
    """把"三"、"十五"、"二十"、"一百"这类中文数字转成整数（0~9999）。"""
    if not seq:
        return None
    total, current = 0, 0
    for ch in seq:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            total += (current or 1) * unit
            current = 0
        else:
            return None
    return total + current


# 中文数字后面跟这些符号时是"列表序号"（如"三、距离度量"），不是数值
_LIST_MARKER_TAIL = "、．.：:，,)）"


def normalize_cn_numbers(text: str) -> str:
    """把中文数字归一成阿拉伯数字，便于"三到五" vs "3~5" 对齐。

    刻意跳过两类：①列表序号（"三、"）；②序数（"第三节"）——
    它们不是"取值"，转成数字会污染数值检查。
    """
    src = text or ""

    def _rep(m):
        tail = src[m.end(): m.end() + 1]
        head = src[max(0, m.start() - 1): m.start()]
        if tail and tail in _LIST_MARKER_TAIL:
            return m.group(0)
        if head == "第":
            return m.group(0)
        if tail in ("节", "章", "条", "步", "个环节"):
            return m.group(0)
        value = _cn_to_int(m.group(0))
        return str(value) if value is not None else m.group(0)

    return _CN_SEQ_RE.sub(_rep, src)


def extract_numbers(text: str, *, skip_ordinal: bool = True) -> list[float]:
    """抽取数值；默认跳过"第 N 个"这类序号。"""
    norm = normalize_cn_numbers(text or "")
    out: list[float] = []
    for m in re.finditer(r"\d+(?:\.\d+)?", norm):
        if skip_ordinal:
            head = norm[max(0, m.start() - 2): m.start()]
            if "第" in head:
                continue
        # 标识符内的数字（TXT-7F3A / bge-m3 / v2_013）不是"数值"，跳过
        before = norm[m.start() - 1] if m.start() > 0 else ""
        after = norm[m.end()] if m.end() < len(norm) else ""
        if (before.isascii() and before.isalpha()) or (after.isascii() and after.isalpha()):
            continue
        if before == "_" or after == "_":
            continue
        try:
            out.append(float(m.group(0)))
        except ValueError:
            continue
    return out


def check_numeric(question: str, chunk_text: str) -> tuple[str, str]:
    """数值检查：返回 (status, reason)。

    status:
        not_applicable  问题不是在问数值
        satisfied       数值存在且对得上
        missing         问的是数值，但证据里没有任何数字
        mismatch        证据有数字，但没有问题指定的那个值
    """
    q = normalize_cn_numbers(question or "")
    asked = extract_numbers(q)
    asks_quantity = bool(_QUANTITY_RE.search(q))
    if not asked and not asks_quantity:
        return "not_applicable", ""

    evidence_numbers = set(extract_numbers(chunk_text))

    if asked:
        missing = [n for n in asked if n not in evidence_numbers]
        if missing:
            if not evidence_numbers:
                return "missing", f"问题指定数值 {missing}，但证据未给出任何数字"
            return "mismatch", f"问题指定数值 {missing}，证据中未出现"
        return "satisfied", f"问题数值 {asked} 全部命中"

    # 只问数量、没有指定具体值 → 证据至少要有数字
    if not evidence_numbers:
        return "missing", "问题在问数值，但证据未给出任何数字"
    return "satisfied", "证据含数值"


def check_polarity(question: str, chunk_text: str) -> tuple[str, str]:
    """否定极性检查：问题含否定、证据无否定 → 无法确认，返回 unverified。"""
    q_neg = bool(_NEGATION_RE.search(question or ""))
    c_neg = bool(_NEGATION_RE.search(chunk_text or ""))
    if q_neg and not c_neg:
        return "unverified", "问题含否定表述，但证据中未出现任何否定表述，无法确认极性"
    return "ok", ""


def check_condition(question: str, chunk_text: str) -> tuple[str, str]:
    """条件/默认值检查。"""
    q = question or ""
    text = chunk_text or ""
    if "默认" in q and "默认" not in text:
        return "default_unverified", "问题问默认值，但证据未出现“默认”相关表述"
    if re.search(r"仅当|只有|必须|除非", q) and not _CONDITION_RE.search(text):
        return "condition_unverified", "问题含条件限定，但证据未出现任何条件表述"
    return "ok", ""

_jieba = None


def _get_jieba():
    """惰性加载 jieba（项目既有依赖，用于 BM25 analyzer）。

    首次调用约 0.5~1s；之后毫秒级。加载失败则降级为字符级切分。
    """
    global _jieba
    if _jieba is None:
        try:
            import jieba

            jieba.setLogLevel(logging.WARNING)
            _jieba = jieba
        except Exception:  # noqa: BLE001 - 缺依赖时降级，不影响主流程
            _jieba = False
    return _jieba or None


@dataclass(frozen=True)
class Term:
    text: str
    weight: float
    is_ascii: bool


def _normalize(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    return s.replace("\u200b", "").replace("\ufeff", "")


def extract_terms(question: str) -> list[Term]:
    """从问题中抽取"内容词"：ASCII 专名 + 中文实词（去虚词/疑问词）。"""
    q = _normalize(question)
    if not q.strip():
        return []

    terms: list[Term] = []
    seen: set[str] = set()

    for token in _ASCII_TOKEN_RE.findall(q):
        low = token.lower()
        if low in _EN_STOPWORDS or low in seen:
            continue
        seen.add(low)
        terms.append(Term(text=low, weight=WEIGHT_ASCII, is_ascii=True))

    jieba = _get_jieba()
    if jieba is not None:
        words = [w.strip() for w in jieba.lcut(q)]
    else:
        # 降级：按非中文边界切分（精度更低，已在文档中声明）
        words = [w for w in re.split(r"[^\u4e00-\u9fff]+", q) if w]

    for word in words:
        if not word or not re.search(r"[\u4e00-\u9fff]", word):
            continue
        if word in _CJK_STOPWORDS or len(word) < 2 or word in seen:
            continue
        seen.add(word)
        terms.append(Term(text=word, weight=WEIGHT_CJK, is_ascii=False))

    return terms


def _chunks(items: Sequence[EvidenceItem]) -> list[tuple[str, str]]:
    """(evidence_id, 正文)。

    evidence_id 直接复用 EvidenceItem.evidence_id（`rag:<hash>`）——
    必须与 Gate 内部使用的 ID 完全一致，否则会被判 `unknown_evidence_id`。
    """
    return [(item.evidence_id, _normalize(item.text or "")) for item in items]


def _coverage(terms: list[Term], text: str) -> tuple[list[Term], list[Term], float]:
    found: list[Term] = []
    missing: list[Term] = []
    for term in terms:
        haystack = text.lower() if term.is_ascii else text
        if term.text in haystack:
            found.append(term)
        else:
            missing.append(term)
    total_w = sum(t.weight for t in terms)
    found_w = sum(t.weight for t in found)
    return found, missing, (found_w / total_w if total_w else 0.0)


def detect_conflicts(chunks: list[tuple[str, str]]) -> list[EvidenceConflict]:
    """窄口径冲突：同一"数值声明上下文"在不同证据里给出不同数值。

    例：A「块大小 500 字符」 vs B「块大小 800 字符」→ 冲突。
    只认"数字+单位"这种可判定的硬事实，不做语义否定判断。
    """
    claims: dict[str, dict[str, list[str]]] = {}
    for eid, text in chunks:
        for match in _NUM_UNIT_RE.finditer(text):
            number, unit = match.group(1), match.group(2)
            prefix = text[max(0, match.start() - 8): match.start()]
            # 序号（第 N 个）不是取值声明，跳过
            if _ORDINAL_RE.search(prefix):
                continue
            # 上下文太短（全是标点/空白）时无法判定"同一个声明"，跳过
            if len(re.findall(r"[\u4e00-\u9fffA-Za-z]", prefix)) < 2:
                continue
            key = f"{prefix}|{unit}"
            claims.setdefault(key, {}).setdefault(number, []).append(eid)

    conflicts: list[EvidenceConflict] = []
    for key, by_number in claims.items():
        if len(by_number) < 2:
            continue
        ids = tuple(sorted({eid for eids in by_number.values() for eid in eids if eid}))
        if len(ids) < 2:
            continue  # 同一块内部的数字差异不算跨证据冲突
        detail = "；".join(f"{num}={','.join(sorted(set(v)))}" for num, v in sorted(by_number.items()))
        conflicts.append(EvidenceConflict(
            part=key,
            evidence_ids=ids,
            description=f"同一数值声明出现不同取值：{detail}",
        ))
    return conflicts


def build_rag_hint(
        question: str,
        items: Sequence[EvidenceItem],
        *,
        retrieval_status: RetrievalStatus | None = None,
) -> EvidenceHint | None:
    """由**本次请求的最终证据项**生成 EvidenceHint。

    items 必须来自 `build_rag_evidence(outcome)`（与 Shadow/Gate 同一批对象），
    以保证 evidence_id 与 Gate 内部一致。

    返回 None 表示"不提供判定依据"（Gate 会保守拒答），用于检索异常等场景。
    """
    if retrieval_status is RetrievalStatus.ERROR:
        return None  # 系统异常由 Gate 的 error 分支处理，不能伪装成证据不足

    if retrieval_status is RetrievalStatus.NO_DOCS or not items:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.INSUFFICIENT,
            evidence_ids=(),
            reason="未检索到任何证据（no_docs）",
            rule_version=HINT_RULE_VERSION,
        )

    chunks = _chunks(items)
    if not any(text.strip() for _, text in chunks):
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.UNKNOWN,
            evidence_ids=tuple(eid for eid, _ in chunks if eid),
            reason="证据正文为空，无法判断证据是否支持问题",
            rule_version=HINT_RULE_VERSION,
        )

    terms = extract_terms(question)
    if not terms:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.UNKNOWN,
            evidence_ids=tuple(eid for eid, _ in chunks if eid),
            reason="问题中没有可匹配的内容词，无法判断",
            rule_version=HINT_RULE_VERSION,
        )

    # ---- 阶段26：答案槽位分析（独立于关键词覆盖率） ----
    # 只做"用户要的答案类型在不在证据里"的确定性校验；
    # 具体判定放在数值/否定/条件之后，避免改变既有检查的语义。
    slot_report = analyze_answer_slots(question, items)
    slot_kwargs = {
        "answer_type": slot_report.answer_types[0] if slot_report.answer_types else "",
        "answer_slots": slot_report.slots,
    }

    # 冲突优先：硬事实矛盾时不放行
    conflicts = detect_conflicts(chunks)
    if conflicts:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.CONFLICT,
            evidence_ids=tuple(eid for eid, _ in chunks if eid),
            conflicts=tuple(conflicts),
            reason=f"证据间存在 {len(conflicts)} 处数值矛盾",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    # 逐块计算覆盖，取"最好的那一块"——避免把多个 chunk 的词拼起来当成支持
    best_eid, best_found, best_missing, best_cov = "", [], list(terms), 0.0
    for eid, text in chunks:
        found, missing, cov = _coverage(terms, text)
        if cov > best_cov:
            best_eid, best_found, best_missing, best_cov = eid, found, missing, cov

    ascii_terms = [t for t in terms if t.is_ascii]
    ascii_found = [t for t in best_found if t.is_ascii]
    cjk_found = [t for t in best_found if not t.is_ascii]
    ascii_ok = len(ascii_found) == len(ascii_terms)

    supported = tuple(t.text for t in best_found)
    missing = tuple(t.text for t in best_missing)
    ids = (best_eid,) if best_eid else tuple(eid for eid, _ in chunks if eid)
    best_text = next((text for eid, text in chunks if eid == best_eid), "")

    # ---- 阶段23：关键要素检查（否定 / 数值 / 条件） ----
    # 顺序有意义：极性不明 → UNKNOWN（连"是否支持"都没法确认）；
    # 数值对不上 → INSUFFICIENT（问 150 却给 500，属于答错方向）。
    polarity, polarity_reason = check_polarity(question, best_text)
    if polarity != "ok":
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.UNKNOWN,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=polarity_reason,
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    numeric, numeric_reason = check_numeric(question, best_text)
    if numeric in ("missing", "mismatch"):
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.INSUFFICIENT,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=f"数值检查未通过：{numeric_reason}",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    condition, condition_reason = check_condition(question, best_text)
    condition_ok = condition == "ok"

    # 中文词数门槛：≥2，或"专名强命中 + 全覆盖 + 无缺失"时放宽（v2_013 类问题）
    cjk_ok = len(cjk_found) >= MIN_CJK_TERMS_FOR_SUFFICIENT
    ascii_strong = bool(ascii_found) and ascii_ok and best_cov >= 1.0 and not best_missing
    if not cjk_ok and ascii_strong:
        cjk_ok = True

    coverage_sufficient = bool(
        best_cov >= SUFFICIENT_COVERAGE
        and ascii_ok
        and cjk_ok
        and not best_missing
        and condition_ok
        and numeric in ("satisfied", "not_applicable")
    )

    # ---- 阶段26：答案槽位裁决 ----
    # 优先级：槽位冲突 > 必需槽位缺失 > 必需槽位无法核验 > 关键词覆盖。
    # 理由：高覆盖率只能说明"话题相关"，不能证明"答案存在"。
    if slot_report.conflicting:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.CONFLICT,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=f"答案槽位冲突：{slot_report.conflicting[0].reason}",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    if slot_report.blocking:
        blocked = slot_report.blocking[0]
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.INSUFFICIENT,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=f"答案槽位未满足（{blocked.slot_type}）：{blocked.reason}",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    # 必需槽位无法核验：只在"覆盖率本来会判充分"时才升级为 UNKNOWN。
    # 覆盖率本来就不够时继续走原逻辑——否则会把"证据不足"错标成"无法判断"。
    if slot_report.unverifiable_required and coverage_sufficient:
        unsure = slot_report.unverifiable_required[0]
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.UNKNOWN,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=f"必需答案槽位无法核验（{unsure.slot_type}）：{unsure.reason}",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    # 文件名这类"由可信 metadata 唯一确定"的答案：只要定位到，就不受关键词覆盖率影响。
    # 例：`v2_015` 问"TXT-7F3A 出现在哪份文档"，覆盖率被"标记/哪份/文档"稀释到 0.33，
    # 但答案（vector-db-notes.txt）是唯一且可核验的。
    if slot_report.provides_answer and condition_ok:
        answer_slot = next(
            s for s in slot_report.slots if s.provides_answer
        )
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            evidence_ids=answer_slot.evidence_ids or ids,
            supported_parts=supported,
            missing_parts=(),
            reason=(
                f"答案槽位已定位（{answer_slot.slot_type}={answer_slot.extracted_value}），"
                f"不依赖关键词覆盖率（{best_cov:.2f}）"
            ),
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    if coverage_sufficient:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.SUFFICIENT,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=(),
            reason=(
                f"单块覆盖 {best_cov:.2f}（阈值 {SUFFICIENT_COVERAGE}），专名全部命中，"
                f"缺失词 0，数值={numeric}，条件=ok"
            ),
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    if best_cov >= PARTIAL_COVERAGE and condition_ok:
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.PARTIAL,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=(
                f"单块覆盖 {best_cov:.2f}（partial 阈值 {PARTIAL_COVERAGE}），"
                f"缺失词：{'、'.join(missing) or '无'}，数值={numeric}"
            ),
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    if best_cov >= PARTIAL_COVERAGE and not condition_ok:
        # 覆盖够但"默认值/条件"无法确认 → 不给 PARTIAL，直接按不足处理
        return EvidenceHint(
            sufficiency=EvidenceSufficiency.INSUFFICIENT,
            evidence_ids=ids,
            supported_parts=supported,
            missing_parts=missing,
            reason=f"覆盖 {best_cov:.2f} 但条件无法确认：{condition_reason}",
            rule_version=HINT_RULE_VERSION,
            **slot_kwargs,
        )

    return EvidenceHint(
        sufficiency=EvidenceSufficiency.INSUFFICIENT,
        evidence_ids=tuple(eid for eid, _ in chunks if eid),
        supported_parts=supported,
        missing_parts=missing,
        reason=(
            f"最佳单块覆盖仅 {best_cov:.2f}（< {PARTIAL_COVERAGE}），"
            f"缺失词：{'、'.join(missing) or '无'}"
        ),
        rule_version=HINT_RULE_VERSION,
        **slot_kwargs,
    )
