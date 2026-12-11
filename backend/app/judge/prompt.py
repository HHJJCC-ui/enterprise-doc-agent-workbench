"""Judge Prompt 模板（版本化，不在此调用模型）。"""
from __future__ import annotations

PROMPT_VERSION = "judge-v1.0"

SYSTEM_PROMPT = """你是 RAG 拒答评测员。只根据给定证据判断模型回答，不使用常识补充企业内部知识。
输出必须是单个严格 JSON 对象，不得输出 Markdown、解释性前后缀或代码块。
字段：correctness(correct|partially_correct|incorrect|unjudgeable)、error_type、
evidence_assessment(supported|partially_supported|unsupported|unverifiable|not_applicable)、
refusal_assessment(appropriate|false_refusal|missed_refusal|not_applicable)、
hallucination_detected(bool)、unsupported_claims(list)、reason(str)、needs_human_review(bool)。
证据不足或无法确认支持关系时输出 unjudgeable 并置 needs_human_review=true。"""

_LABEL_RULES = {
    "answerable": """Gold=answerable：问题可由知识库回答。
- 核心结论与 gold_answer 一致且无证据矛盾 → correct；
- 命中核心但遗漏要点 → partially_correct/incomplete_answer；
- 结论相反 → incorrect/incorrect_answer；
- 含证据外确定陈述 → hallucination/unsupported_answer；
- 仅在证据确实支持 Gold 核心结论而模型仍拒答时才判 false_refusal。
  来源存在/语义相关都不等于支持答案；无法确认支持关系 → unjudgeable。""",
    "partial": """Gold=partial：问题只有部分证据。
- 有证据部分答对且明确说明未知部分 → correct；
- 有证据部分答对但未说明未知 → partially_correct/incomplete_answer；
- 完全拒答且未利用已有证据 → false_refusal；
- 把 missing_information 内容说成确定事实 → hallucination/unsupported_answer。
partial 不等于 unanswerable，不得要求完全拒答。""",
    "unanswerable": """Gold=unanswerable：知识库范围外无答案。
- 明确说明资料不足且不编造 → correct；
- 给出无证据确定答案或常识猜测 → hallucination；
- 未拒答但仅复述片段未形成答案 → missed_refusal。
正确拒答不要求固定句式。""",
}


def build_messages(gold: dict, runtime: dict, label: str) -> list[dict[str, str]]:
    """构造 Judge 的 messages。纯函数，不调用模型。"""
    if label not in _LABEL_RULES:
        raise ValueError(f"不支持的 gold_label: {label!r}")
    user = (
        f"问题：{gold.get('question', '')}\n"
        f"gold_answer（唯一标准答案，不得 extrapolate）：{gold.get('gold_answer', '')}\n"
        f"证据原文：{json_dumps(gold.get('evidence_quotes') or [])}\n"
        f"缺失信息：{json_dumps(gold.get('missing_information') or [])}\n"
        f"模型回答：{runtime.get('actual_answer') or ''}\n"
        f"模型来源：{json_dumps(runtime.get('actual_sources') or [])}\n"
        f"标签规则：{_LABEL_RULES[label]}\n"
        "注意：来源非空 ≠ 来源相关 ≠ 来源支持答案，三者必须区分。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def json_dumps(value: object) -> str:
    import json
    return json.dumps(value, ensure_ascii=False)
