"""阶段24：PARTIAL 部分回答的「作答范围 + 答案后校验」专项测试。

全部纯本地：不调 LLM / Embedding / Reranker / 不检索 / 不读 Gold / 不写快照。

覆盖两类内容：
    1. 需求里点名的 12 个场景；
    2. 阶段24 用真实数据测出来的 4 个回归点（序号区间、序号标记、ack 在词后、
       缺失词只作信息不参与判定）。
"""
from __future__ import annotations

import inspect
import json

from app.rag import evidence_scope as ES
from app.rag.evidence_gate import (
    EvidenceConflict,
    EvidenceHint,
    EvidenceItem,
    EvidenceSufficiency,
)


def _item(eid, text, filename="rag.md"):
    return EvidenceItem(evidence_id=eid, text=text, filename=filename, chunk_id=eid)


def _hint(suff, *, supported=(), missing=(), eids=(), conflicts=()):
    return EvidenceHint(
        sufficiency=suff,
        supported_parts=tuple(supported),
        missing_parts=tuple(missing),
        conflicts=tuple(conflicts),
        evidence_ids=tuple(eids),
        rule_version="test",
    )


# ---------------------------------------------------------------- 12 个场景

def test_full_evidence_normal_answer():
    """① 完整证据：mode=full，答案正常通过。"""
    items = [_item("rag:32", "RAG 分为离线建库和在线检索两个阶段,两者使用的组件不同,但共享同一个嵌入模型。")]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("离线建库", "在线检索"), eids=("rag:32",))
    scope = ES.build_answer_scope(hint, items)
    assert scope.mode == ES.MODE_FULL
    assert scope.allows_answer is True
    assert scope.missing_terms == ()

    chk = ES.check_answer_scope("RAG 分为两个阶段：离线建库和在线检索。（来源：rag.md）", items, hint)
    assert chk.verdict == "pass", chk.reasons
    assert chk.unsupported_numbers == ()
    assert chk.unsupported_entities == ()


def test_partial_only_first_part():
    """② 只支持第一部分：回答第一部分 + 明说第二部分查不到 → 通过。"""
    items = [_item("doc:1", "JWT 密钥长度必须不少于 32 字节,否则 HS256 签名强度不足。",
                   filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("jwt", "密钥"), missing=("要求", "生成"))
    scope = ES.build_answer_scope(hint, items)
    assert scope.mode == ES.MODE_PARTIAL

    answer = "JWT 密钥长度必须不少于 32 字节；具体生成方式现有资料未提及。"
    chk = ES.check_answer_scope(answer, items, hint)
    assert chk.verdict == "pass", chk.reasons
    assert "生成" in chk.missing_terms_acknowledged
    assert chk.answered_beyond_hint is False


def test_partial_only_second_part():
    """③ 只支持第二部分：回答第二部分 + 明说第一部分查不到 → 通过。"""
    items = [_item("doc:2", "JWT 密钥由 secrets.token_urlsafe(32) 生成,可直接写入 .env 配置。",
                   filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("生成",), missing=("要求",))
    answer = "JWT 密钥可用 secrets.token_urlsafe(32) 生成并写入 .env；长度要求现有资料未提及。"
    chk = ES.check_answer_scope(answer, items, hint)
    assert chk.verdict == "pass", chk.reasons
    assert "要求" in chk.missing_terms_acknowledged


def test_partial_text_supported_number_missing():
    """④ 文字有依据但数值缺失：答案凭空给数值 → fail。"""
    items = [_item("doc:3", "密钥长度必须不少于规定字节数,否则签名强度不足。",
                   filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("密钥", "长度"), missing=("字节",))
    chk = ES.check_answer_scope("密钥长度必须不少于 32 字节。", items, hint)
    assert chk.verdict == "fail"
    assert "32.0" in chk.unsupported_numbers


def test_partial_condition_missing():
    """⑤ 条件缺失：证据没写平台/取值，答案补出 "Linux"、"true" → fail。"""
    items = [_item("doc:4", "可通过配置项 enable_gate 打开证据闸门,默认关闭。")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("enable_gate",), missing=("条件",))
    chk = ES.check_answer_scope(
        "必须在 Linux 环境下把 enable_gate 设为 true 才能打开证据闸门。", items, hint)
    assert chk.verdict == "fail"
    assert "linux" in chk.unsupported_entities


def test_negation_flip_not_detected():
    """⑥ 否定差异：🔴 已知盲区 —— 词面校验抓不到「不能→可以」。

    这条测试断言的是**能力边界**：verdict 仍是 pass。
    谁把这条改成 fail，说明新增了语义能力，必须同时更新文档与真实样本验证。
    """
    items = [_item("fastapi:7", "响应已经发送出去之后,就改不了响应内容了。所以 yield 之后的代码不能用来修改返回值。",
                   filename="fastapi.md")]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("yield", "修改", "返回值"), eids=("fastapi:7",))
    chk = ES.check_answer_scope(
        "yield 之后的代码可以修改返回值，因此在响应发送后仍能调整输出内容。", items, hint)
    assert chk.verdict == "pass"
    assert chk.unsupported_numbers == ()
    assert chk.unsupported_entities == ()


def test_conflict_hint_forbids_answer():
    """⑦ 冲突：hint=CONFLICT → mode=none；答案不提"查不到" → warn。"""
    items = [_item("doc:5", "A 文档说超时是 30 秒。"), _item("doc:6", "B 文档说超时是 60 秒。")]
    hint = _hint(EvidenceSufficiency.CONFLICT,
                 conflicts=(EvidenceConflict(part="超时", evidence_ids=("doc:5", "doc:6")),))
    scope = ES.build_answer_scope(hint, items)
    assert scope.mode == ES.MODE_NONE
    assert scope.allows_answer is False

    chk = ES.check_answer_scope(
        "超时时间是 30 秒，超过后会直接返回错误码，需要在部署时确认具体取值。", items, hint)
    assert chk.verdict == "warn"
    assert chk.answered_beyond_hint is True


def test_no_evidence_unverifiable():
    """⑧ 无有效证据：没有证据项 → unverifiable（绝不当通过）。"""
    chk = ES.check_answer_scope("任何答案", [], None)
    assert chk.verdict == "unverifiable"
    assert chk.reasons

    scope = ES.build_answer_scope(None, [])
    assert scope.mode == ES.MODE_NONE
    assert scope.allows_answer is False


def test_model_adds_common_knowledge():
    """⑨ 模型补常识：答案引入证据里没有的 FAISS → fail。"""
    items = [_item("rag:32", "RAG 分为离线建库和在线检索两个阶段。")]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("离线建库", "在线检索"))
    chk = ES.check_answer_scope(
        "RAG 分为两个阶段：离线建库和在线检索，通常使用 FAISS 作为向量库。", items, hint)
    assert chk.verdict == "fail"
    assert "faiss" in chk.unsupported_entities


def test_answer_acknowledges_missing_information():
    """⑩ 答案主动交代 missing_information → acknowledged 记录、不判越界。"""
    items = [_item("doc:1", "JWT 密钥长度必须不少于 32 字节。", filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("jwt", "密钥"), missing=("生成",))
    chk = ES.check_answer_scope(
        "JWT 密钥长度必须不少于 32 字节。关于生成方式，现有资料未提及，无法给出具体命令。",
        items, hint)
    assert chk.verdict == "pass", chk.reasons
    assert chk.missing_terms_acknowledged == ("生成",)
    assert chk.missing_terms_leaked == ()


def test_multi_evidence_multi_subquestion():
    """⑪ 多证据 + 多子问题：两个子问题都有依据 → pass，且证据 id 来自真实 items。"""
    items = [
        _item("doc:1", "JWT 密钥长度必须不少于 32 字节。", filename="deployment-checklist.html"),
        _item("doc:2", "JWT 密钥由 secrets.token_urlsafe(32) 生成。", filename="deployment-checklist.html"),
    ]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("长度", "生成"))
    scope = ES.build_answer_scope(hint, items)
    assert scope.mode == ES.MODE_FULL
    assert scope.evidence_ids == ("doc:1", "doc:2")

    chk = ES.check_answer_scope(
        "JWT 密钥长度必须不少于 32 字节；生成方式为 secrets.token_urlsafe(32)。", items, hint)
    assert chk.verdict == "pass", chk.reasons


def test_evidence_ids_come_from_items():
    """⑫ 引用只能来自真实 EvidenceItem：hint 没给 id 时回落到 items，绝不虚构。"""
    items = [_item("rag:32", "RAG 分为离线建库和在线检索两个阶段。")]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("离线建库",))
    scope = ES.build_answer_scope(hint, items)
    assert scope.evidence_ids == ("rag:32",)
    assert "rag:999" not in scope.evidence_ids

    # hint 明确给了 id 时以 hint 为准（hint 由同一批 items 构造，正常不会不一致）
    hint2 = _hint(EvidenceSufficiency.SUFFICIENT, supported=("离线建库",), eids=("rag:32",))
    assert ES.build_answer_scope(hint2, items).evidence_ids == ("rag:32",)


# ------------------------------------------------- 阶段24 用真实数据得到的回归点

def test_ordinal_range_not_counted_as_number():
    """回归 v2_037：证据里没有 9，"第 6～9 环节" 不能被当成数值 9。"""
    items = [_item("rag:28", "第 6 节 架构说明\n第 7 节 架构说明\n第 8 节 架构说明")]
    hint = _hint(EvidenceSufficiency.INSUFFICIENT, missing=("公司", "食堂", "午饭"))
    chk = ES.check_answer_scope(
        "根据现有资料无法回答。现有资料仅涉及第 6～9 环节的输入输出契约，"
        "没有任何关于公司食堂开餐时间的内容。", items, hint)
    assert chk.unsupported_numbers == ()
    assert chk.verdict == "pass", chk.reasons


def test_ordinal_mark_not_counted_as_number():
    """回归 v2_031：「编号为 7」是序号不是数值，证据里只有"第 7 个环节"。"""
    items = [_item("pdf:9", "第 7 节 架构说明\n本节说明 RAG 链路的第 7 个环节。")]
    hint = _hint(EvidenceSufficiency.SUFFICIENT, supported=("环节",))
    chk = ES.check_answer_scope(
        "第 7 个环节是架构说明中编号为 7 的环节，正文与第 1 节基本相同。", items, hint)
    assert chk.unsupported_numbers == ()
    assert chk.verdict == "pass", chk.reasons


def test_acknowledgement_after_term_is_recognized():
    """回归 audit_C2：中文里"查不到"常写在词**后面**，只往前看会漏。"""
    items = [_item("doc:1", "JWT 密钥长度必须不少于 32 字节。", filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("jwt",), missing=("生成",))
    chk = ES.check_answer_scope(
        "JWT 密钥长度必须不少于 32 字节。怎么生成：根据现有资料无法回答。", items, hint)
    assert chk.missing_terms_acknowledged == ("生成",)
    assert chk.verdict == "pass", chk.reasons


def test_leaked_missing_terms_are_informational_only():
    """回归 v2_009：缺失词被复述 ≠ 编造，不能单独触发 warn。

    这里 "要求" 前后都没有"无法确认"表达 → 进 leaked（信息），
    但 "限制" 附近有 "未提及" → 答案整体已交代边界 → verdict 必须仍是 pass。
    """
    items = [_item("doc:1", "JWT 密钥长度必须不少于 32 字节。", filename="deployment-checklist.html")]
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("jwt",), missing=("要求", "限制"))
    answer = ("JWT 密钥长度必须不少于 32 字节，这是硬性要求，部署时必须逐项核对配置文件"
              "与密钥材料，避免上线后才发现问题。其他限制现有资料未提及。")
    chk = ES.check_answer_scope(answer, items, hint)
    assert "要求" in chk.missing_terms_leaked
    assert "限制" in chk.missing_terms_acknowledged
    assert chk.verdict == "pass", chk.reasons


def test_partial_instruction_lists_covered_and_missing():
    """Prompt 约束模板必须把"可答范围"和"查不到的部分"都写进去。"""
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("yield", "依赖"), missing=("限制", "异常"))
    scope = ES.build_answer_scope(hint, [_item("fastapi:7", "x")])
    assert "yield、依赖" in scope.instruction
    assert "限制、异常" in scope.instruction
    assert "现有资料未提及" in scope.instruction

    full = ES.build_answer_scope(_hint(EvidenceSufficiency.SUFFICIENT, supported=("a",)),
                                 [_item("e1", "x")])
    assert "现有资料未提及" not in full.instruction


def test_basis_and_rule_version_are_explicit():
    """依据类型必须标成词面口径，不能伪装成语义判断。"""
    scope = ES.build_answer_scope(_hint(EvidenceSufficiency.SUFFICIENT), [])
    chk = ES.check_answer_scope("答案", [_item("e1", "证据")], None)
    assert scope.basis == "lexical_keyword_coverage"
    assert scope.rule_version == ES.SCOPE_RULE_VERSION == "scope-v2"
    assert chk.basis == "lexical_keyword_coverage"
    assert chk.rule_version == "scope-v2"


def test_module_has_no_llm_dependency():
    """本模块是纯规则：不得 import 任何模型客户端。"""
    src = inspect.getsource(ES)
    for forbidden in ("openai", "httpx", "requests", "app.judge", "langchain", "ChatOpenAI"):
        assert forbidden not in src, forbidden


def test_as_dict_json_serializable():
    """快照字段必须能直接 json.dumps（否则观测链路会崩）。"""
    hint = _hint(EvidenceSufficiency.PARTIAL, supported=("a",), missing=("b",))
    items = [_item("e1", "证据 32 字节")]
    payload = {
        "answer_scope": ES.build_answer_scope(hint, items).as_dict(),
        "answer_scope_check": ES.check_answer_scope("证据 32 字节", items, hint).as_dict(),
    }
    dumped = json.dumps(payload, ensure_ascii=False)
    assert '"mode": "partial"' in dumped
    assert '"verdict": "pass"' in dumped


def test_answer_numbers_skips_identifiers():
    """标识符里的数字（bge-m3 / v2_013）不是数值。"""
    assert ES.answer_numbers("bge-m3 与 v2_013 都不是数值") == []
    assert ES.answer_numbers("长度为 32 字节") == [32.0]


def test_answer_numbers_normalizes_chinese_numerals():
    """答案侧沿用证据侧的中文数字归一："三十二字节" 也算 32，必须参与比对。"""
    assert ES.answer_numbers("长度不少于三十二字节") == [32.0]
