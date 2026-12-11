"""部分回答的"范围"表达与答案后校验（阶段24）。

🔴 先说清楚这个模块**不是**什么：
    - 它**不能**从当前 Hint 里造出"语义级 supported_claims"。
      Hint 的 supported_parts / missing_parts 是**关键词命中结果**（如
      `yield / 依赖 / 注入 / 之后 / 代码`），不是"证据支持了哪些论断"。
    - 它**不能**保证模型不补全缺失信息。Prompt 约束是概率性的，不是硬保证。
    - 它**不是**第二个 LLM：全部是确定性字符串/数值比对。

它**能**做的是：
    1. 把"证据覆盖了哪些词、缺哪些词"翻译成一段**可读的作答范围说明**
       （未来可拼进 Prompt，本阶段不拼）；
    2. 对**已生成的答案**做轻量确定性校验：答案里的数字/专名是否来自本次证据、
       缺失项是否被"明确说明无法确认"而不是被悄悄编造；
    3. 把结论标成 pass / warn / fail / unverifiable，其中 unverifiable 表示
       "这条规则看不出来"，绝不当成通过。

依据类型统一标注为 `lexical_keyword_coverage`，避免被误读成语义判断。

🔴 阶段24 实测得到的**能力边界**（必须连同代码一起读）：
    - `missing_parts` 来自"问题关键词在最佳单块里没字面出现"，里面混着大量
      **问句框定词**（要求 / 限制 / 生成 / 完整 / 步骤 / 多长时间）。
      模型在答案里复述这些词（"JWT 密钥**要求**：…"、"有以下**限制**：…"）
      属于正常措辞，**不是编造**。因此 `missing_terms_leaked` 只能当
      **信息性信号**，不参与 pass/warn/fail 判定（阶段24 前把它当 warn 触发，
      在 4 条真实答案上误报 2 条）。
    - 真正的硬信号只有两个：**答案里的数字 / ASCII 专名不在本次证据里**。
      它覆盖"凭空编数值、编产品名"，但覆盖不了"用证据里的话推出错误结论"。
    - 数字侧还要排除"第 6～9 环节"这类**序号区间**：证据侧 `extract_numbers`
      只排除了紧邻"第"的那个数，区间尾数（9）会漏网，在 `v2_037` 上误报一次。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from app.rag.evidence_gate import EvidenceHint, EvidenceItem, EvidenceSufficiency
from app.rag.evidence_hint import extract_numbers

SCOPE_RULE_VERSION = "scope-v2"

MODE_FULL = "full"
MODE_PARTIAL = "partial"
MODE_NONE = "none"

BASIS = "lexical_keyword_coverage"

# 短于此长度的答案视为"一句话结论"，不判越界（避免把"是。""30 秒。"这类当成实质作答）
MIN_SUBSTANTIVE_LEN = 20

# 答案里"承认无法确认"的表达
_ACK_RE = re.compile(
    r"未提及|未说明|没有提及|没有说明|未给出|未提供|无法确认|无法回答|无法从|"
    r"资料不足|现有资料中没|未涉及|不包含|缺少|没有相关|暂无"
)

# 整段拒答的表达（用于"本该拒答却作答"的判断）
_REFUSAL_RE = re.compile(
    r"无法回答|无法确认|未提及|没有提及|资料不足|现有资料中没|未涉及|不包含|没有相关"
)

# 答案里的 ASCII 专名（长度≥2）
_ENTITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{1,}")
_EN_STOP = {
    "the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "on", "for",
    "and", "or", "not", "no", "yes", "it", "this", "that", "with", "by", "as",
}

# "第 6～9 环节" / "第 6-9 节" / "第 6 至 9 步"：整段是序号，不是数值
_ORDINAL_RANGE_RE = re.compile(
    r"第\s*\d+(?:\.\d+)?\s*(?:[～~\-—–]|至|到)\s*\d+(?:\.\d+)?"
)
# 单个序号："第 7 个环节" / "编号为 7" / "序号 11"——序数不是可核对的数值事实
_ORDINAL_MARK_RE = re.compile(r"(?:第|编号为|编号|序号为|序号)\s*\d+(?:\.\d+)?")

PARTIAL_ANSWER_INSTRUCTION = (
    "【作答范围约束】\n"
    "1. 只能使用【参考资料】中的内容作答，不得使用资料以外的知识补充。\n"
    "2. 只能回答与以下已覆盖要点相关的内容：{covered}。\n"
    "3. 对以下未能从资料中确认的内容：{missing}，必须明确说明「现有资料未提及」，"
    "不得推测、不得编造数值/条件/结论。\n"
    "4. 引用来源必须来自【参考资料】。"
)

FULL_ANSWER_INSTRUCTION = (
    "【作答范围约束】\n"
    "1. 只能使用【参考资料】中的内容作答，不得使用资料以外的知识补充。\n"
    "2. 引用来源必须来自【参考资料】。"
)


@dataclass(frozen=True)
class AnswerScope:
    """一次请求的"可作答范围"（词面口径）。"""

    mode: str
    covered_terms: tuple[str, ...] = ()
    missing_terms: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    instruction: str = ""
    basis: str = BASIS
    rule_version: str = SCOPE_RULE_VERSION

    @property
    def allows_answer(self) -> bool:
        return self.mode in (MODE_FULL, MODE_PARTIAL)

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "covered_terms": list(self.covered_terms),
            "missing_terms": list(self.missing_terms),
            "evidence_ids": list(self.evidence_ids),
            "basis": self.basis,
            "rule_version": self.rule_version,
        }


def build_answer_scope(
        hint: EvidenceHint | None,
        items: Sequence[EvidenceItem],
) -> AnswerScope:
    """由 Hint + 本次证据项构造作答范围。

    🔴 只做"词面范围"翻译；不推断论断。
    """
    evidence_ids = tuple(i.evidence_id for i in items)
    if hint is None:
        return AnswerScope(mode=MODE_NONE, evidence_ids=evidence_ids,
                           instruction="无判定依据，不得作答。")

    suff = hint.sufficiency
    if suff is EvidenceSufficiency.SUFFICIENT:
        return AnswerScope(
            mode=MODE_FULL,
            covered_terms=tuple(hint.supported_parts),
            missing_terms=(),
            evidence_ids=tuple(hint.evidence_ids) or evidence_ids,
            instruction=FULL_ANSWER_INSTRUCTION,
        )

    if suff is EvidenceSufficiency.PARTIAL:
        covered = "、".join(hint.supported_parts) or "（无）"
        missing = "、".join(hint.missing_parts) or "（无）"
        return AnswerScope(
            mode=MODE_PARTIAL,
            covered_terms=tuple(hint.supported_parts),
            missing_terms=tuple(hint.missing_parts),
            evidence_ids=tuple(hint.evidence_ids) or evidence_ids,
            instruction=PARTIAL_ANSWER_INSTRUCTION.format(covered=covered, missing=missing),
        )

    return AnswerScope(
        mode=MODE_NONE,
        missing_terms=tuple(hint.missing_parts),
        evidence_ids=tuple(hint.evidence_ids) or evidence_ids,
        instruction="证据不足或无法判断，不得作答。",
    )


@dataclass(frozen=True)
class ScopeCheck:
    """对已生成答案的确定性校验结果。"""

    verdict: str                     # pass / warn / fail / unverifiable
    unsupported_numbers: tuple[str, ...] = ()
    unsupported_entities: tuple[str, ...] = ()
    missing_terms_leaked: tuple[str, ...] = ()
    missing_terms_acknowledged: tuple[str, ...] = ()
    answered_beyond_hint: bool = False
    reasons: tuple[str, ...] = ()
    basis: str = BASIS
    rule_version: str = SCOPE_RULE_VERSION

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "unsupported_numbers": list(self.unsupported_numbers),
            "unsupported_entities": list(self.unsupported_entities),
            "missing_terms_leaked": list(self.missing_terms_leaked),
            "missing_terms_acknowledged": list(self.missing_terms_acknowledged),
            "answered_beyond_hint": self.answered_beyond_hint,
            "reasons": list(self.reasons),
            "basis": self.basis,
            "rule_version": self.rule_version,
        }


def _evidence_text(items: Sequence[EvidenceItem]) -> str:
    parts = []
    for item in items:
        parts.append(item.text or "")
        if item.filename:
            parts.append(item.filename)
    return "\n".join(parts)


def answer_numbers(text: str) -> list[float]:
    """答案侧数值抽取：先剔除"第 6～9 环节""编号为 7"这类序号。"""
    cleaned = _ORDINAL_RANGE_RE.sub("第X", text or "")
    cleaned = _ORDINAL_MARK_RE.sub("第X", cleaned)
    return extract_numbers(cleaned)


def _ack_near(text: str, term: str, before: int = 14, after: int = 24) -> bool:
    """term 前后窗口内是否有"无法确认"类表达。

    中文里承认"查不到"通常写在**后面**（"怎么生成：根据现有资料无法回答"），
    只往前看会漏，因此两侧都看。
    """
    start = 0
    while True:
        idx = text.find(term, start)
        if idx < 0:
            return False
        head = text[max(0, idx - before): idx]
        tail = text[idx + len(term): idx + len(term) + after]
        if _ACK_RE.search(head) or _ACK_RE.search(tail):
            return True
        start = idx + len(term)


def check_answer_scope(
        answer: str,
        items: Sequence[EvidenceItem],
        hint: EvidenceHint | None,
) -> ScopeCheck:
    """对答案做轻量确定性校验（不调用任何模型）。

    判定规则（scope-v2）：
        unverifiable : 没有证据项 / 答案为空
        fail         : 答案里出现本次证据没有的数字或 ASCII 专名
        warn         : hint 说"部分/不足"，但答案通篇没有"无法确认"的表达（不一致信号）
        pass         : 其余
    """
    text = answer or ""
    if not items or not text.strip():
        return ScopeCheck(verdict="unverifiable",
                          reasons=("无证据项或答案为空，无法校验",))

    ev_text = _evidence_text(items)
    ev_numbers = {str(n) for n in extract_numbers(ev_text)}
    ev_lower = ev_text.lower()

    # 1) 数字：答案里的数字必须出现在证据里
    bad_numbers = tuple(sorted({str(n) for n in answer_numbers(text)} - ev_numbers))

    # 2) 专名：答案里的 ASCII 专名必须出现在证据正文或来源文件名里
    entities = {e.lower() for e in _ENTITY_RE.findall(text) if e.lower() not in _EN_STOP}
    bad_entities = tuple(sorted(e for e in entities if e not in ev_lower))

    # 3) 缺失项：只作信息记录 —— missing_parts 混着问句框定词，不能当编造证据
    missing_terms = tuple(getattr(hint, "missing_parts", ()) or ()) if hint else ()
    leaked, acknowledged = [], []
    for term in missing_terms:
        if term and term in text:
            (acknowledged if _ack_near(text, term) else leaked).append(term)

    # 4) 答案超出 hint 声明的范围：hint 说"部分/不足"，但答案里完全没有"查不到"的表达。
    #    🔴 这是**不一致信号**，不是"模型编造"的证据：hint 也可能低估
    #    （v2_009 就是 hint 说 partial、但证据其实完整支持答案）。
    #    因此只进 warn，供人工抽样复核，不能直接当拒答依据。
    suff = getattr(hint, "sufficiency", None) if hint else None
    answered_beyond_hint = False
    if suff in (EvidenceSufficiency.PARTIAL,
                EvidenceSufficiency.INSUFFICIENT,
                EvidenceSufficiency.CONFLICT):
        if not _REFUSAL_RE.search(text) and len(text.strip()) >= MIN_SUBSTANTIVE_LEN:
            answered_beyond_hint = True

    reasons: list[str] = []
    if bad_numbers:
        reasons.append(f"答案中的数字未在证据中出现：{'、'.join(bad_numbers)}")
    if bad_entities:
        reasons.append(f"答案中的专名未在证据/来源中出现：{'、'.join(bad_entities)}")
    if answered_beyond_hint:
        reasons.append("hint 判定为部分/不足，但答案未说明任何「无法确认」的内容"
                       "（hint 可能低估，也可能答案越界，需人工判定）")
    if leaked:
        reasons.append(f"[信息]缺失词被提及（可能是问句框定词复述，不代表编造）：{'、'.join(leaked)}")

    if bad_numbers or bad_entities:
        verdict = "fail"
    elif answered_beyond_hint:
        verdict = "warn"
    else:
        verdict = "pass"

    return ScopeCheck(
        verdict=verdict,
        unsupported_numbers=bad_numbers,
        unsupported_entities=bad_entities,
        missing_terms_leaked=tuple(leaked),
        missing_terms_acknowledged=tuple(acknowledged),
        answered_beyond_hint=answered_beyond_hint,
        reasons=tuple(reasons),
    )
