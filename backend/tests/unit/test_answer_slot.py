"""阶段26：答案槽位（AnswerSlot）专项测试。

全部纯本地：不调 LLM / Embedding / Reranker / 不检索 / 不读 Gold / 不写快照。
证据正文取自项目真实语料（fastapi.md / langchain.md / vector-db-notes.txt 等），
保证测试用的就是线上会遇到的那批文本。
"""
from __future__ import annotations

import json

from app.rag import evidence_shadow as shadow
from app.rag.answer_slot import (
    SLOT_RULE_VERSION,
    AnswerType,
    SlotStatus,
    analyze_answer_slots,
    detect_answer_type,
    extract_identifier_tokens,
    split_atomic_questions,
)
from app.rag.evidence_gate import EvidenceHint, EvidenceItem, EvidenceSufficiency
from app.rag.evidence_hint import build_rag_hint
from app.rag.retrieval_status import RetrievalStatus

# ---- 真实语料节选（与 43 个 chunk 一致） ----

FASTAPI_DEF = (
    "FastAPI 是一个现代、快速的 Python Web 框架,基于 Starlette 和 Pydantic 构建。"
    "它的核心设计目标是:高性能、开发效率高、减少人为错误。"
    "Starlette 负责底层的 ASGI 网络与路由,Pydantic 负责数据校验与序列化。"
    "FastAPI 本身则是把两者粘合起来,并加上依赖注入、自动文档等能力。"
)
FASTAPI_LAYOUT = (
    "一个中等规模的 FastAPI 项目通常这样组织:\n"
    "- app/main.py 是应用入口,负责创建 FastAPI 实例\n"
    "- app/api/routes/ 是路由层,只负责 HTTP 语义\n"
)
LANGCHAIN_DEF = (
    "LangChain 是一个用于构建大模型应用的开源框架。"
    "它不训练模型,而是把「调用模型」这件事拆成一组可组合的标准组件。"
    "需要区分三个层次,它们的职责完全不同:"
    "- FastAPI 是 Web 与 HTTP 后端框架 - LangChain 是 LLM 应用组件与集成层 "
    "- LangGraph 是有状态的工作流编排层 "
    "把三者混为一谈是初学者最常见的认知错误。"
    "LangChain 不是 Web 框架,LangGraph 也不是向量数据库。"
)
FASTAPI_ASGI = "FastAPI 基于 ASGI 协议,可以直接使用 async 和 await 编写异步接口。"
VECTOR_DB = (
    "向量数据库选型笔记\n====================\n[SAMPLE-MARKER: TXT-7F3A]\n\n"
    "二、Milvus Lite 的定位\n\n"
    "Milvus Lite 是 Milvus 的轻量实现,纯 Python,无需 Docker,适合本地开发与教学演示。"
    "它的数据落在单个 .db 文件里。局限是不支持分布式与大规模并发,"
    "生产环境仍需部署完整的 Milvus 集群。\n\n"
    "三、距离度量的选择\n\nMilvus 的默认度量是 L2,不是 COSINE,建集合时必须显式指定。"
)
DEPLOY = (
    "部署检查清单\n\n一、环境准备\n\n确认服务器已安装 Python 3.12 与 Node 22,"
    "并准备好独立的虚拟环境。\n\nJWT 密钥长度必须不少于 32 字节,否则 HS256 签名强度不足。"
)


def item(eid: str, text: str, filename: str | None = "rag.md") -> EvidenceItem:
    return EvidenceItem(evidence_id=eid, text=text, filename=filename, chunk_id=1)


def hint_for(question: str, items: list[EvidenceItem]) -> EvidenceHint:
    result = build_rag_hint(question, items, retrieval_status=RetrievalStatus.SUCCESS)
    assert result is not None
    return result


def slot_of(question: str, items: list[EvidenceItem], slot_type: str):
    report = analyze_answer_slots(question, items)
    for slot in report.slots:
        if slot.slot_type == slot_type:
            return slot
    raise AssertionError(f"没有 {slot_type} 槽位：{[s.slot_type for s in report.slots]}")


# ---------------------------------------------------------------- 1~5 许可证 / 人名

def test_license_missing_for_open_source_framework():
    """① “开源框架”不能证明许可证：license 槽位必须 missing，Hint 必须拒答。"""
    items = [item("e1", LANGCHAIN_DEF, "langchain.md")]
    slot = slot_of("LangChain 的开源许可证是什么？", items, AnswerType.LICENSE.value)
    assert slot.required is True
    assert slot.status == SlotStatus.MISSING.value
    assert slot.extracted_value == ""
    assert "开源" in slot.reason or "许可证" in slot.reason

    hint = hint_for("LangChain 的开源许可证是什么？", items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert hint.answer_type == AnswerType.LICENSE.value


def test_license_not_proved_by_protocol_word():
    """② ASGI 协议 / OpenAI 协议是 protocol，不是软件许可证。"""
    items = [item("e1", FASTAPI_ASGI, "fastapi.md")]
    slot = slot_of("FastAPI 使用什么许可证？", items, AnswerType.LICENSE.value)
    assert slot.status == SlotStatus.MISSING.value

    # "协议"本身甚至不该被识别成许可证问题
    assert detect_answer_type("FastAPI 基于什么协议") != AnswerType.LICENSE.value


def test_license_satisfied_only_by_explicit_name():
    """反向保证：真的出现协议名时必须能识别（否则规则就是"永远 missing"的空壳）。"""
    items = [item("e1", "本项目以 MIT 许可证发布。", "readme.md")]
    slot = slot_of("这个项目使用什么许可证？", items, AnswerType.LICENSE.value)
    assert slot.status == SlotStatus.SATISFIED.value
    assert slot.extracted_value == "MIT"


def test_person_missing_for_founder_question():
    """③ FastAPI 创始人：证据通篇讲"是什么"，没有人物声明 → missing → 拒答。"""
    items = [item("e1", FASTAPI_DEF, "fastapi.md")]
    slot = slot_of("FastAPI 的创始人是谁？", items, AnswerType.PERSON.value)
    assert slot.required is True
    assert slot.status == SlotStatus.MISSING.value

    hint = hint_for("FastAPI 的创始人是谁？", items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT


def test_tech_names_are_not_persons():
    """④ Starlette / Pydantic / FastAPI 不能被当成人名。"""
    items = [item("e1", FASTAPI_DEF, "fastapi.md")]
    report = analyze_answer_slots("FastAPI 的创始人是谁？", items)
    # 槽位结论里不允许出现任何技术名词作为 extracted_value
    for slot in report.slots:
        assert slot.extracted_value not in {"Starlette", "Pydantic", "FastAPI"}
        assert slot.status != SlotStatus.SATISFIED.value

    # 没有人物名词的问题不应被识别成 person
    assert detect_answer_type("Starlette 和 Pydantic 有什么区别") != AnswerType.PERSON.value


def test_creation_verb_is_not_founder():
    """⑤ “负责创建 FastAPI 实例”不是创始人声明（阶段25 发现的近失陷阱）。"""
    items = [item("e1", FASTAPI_LAYOUT, "fastapi.md")]
    slot = slot_of("FastAPI 的创始人是谁？", items, AnswerType.PERSON.value)
    assert slot.status == SlotStatus.MISSING.value
    assert "创建" not in slot.extracted_value


def test_person_noun_must_match_question():
    """⑥ 问"创始人"，证据写"负责人是张三" → 不能算满足（名词必须一致）。"""
    items = [item("e1", "本项目负责人是张三,负责日常维护。", "ops.md")]
    slot = slot_of("FastAPI 的创始人是谁？", items, AnswerType.PERSON.value)
    assert slot.status == SlotStatus.MISSING.value
    assert slot.extracted_value == ""

    # 问负责人时则应当满足
    ok = slot_of("这个项目的负责人是谁？", items, AnswerType.PERSON.value)
    assert ok.status == SlotStatus.SATISFIED.value
    assert ok.extracted_value == "张三"


def test_person_satisfied_by_explicit_declaration():
    """反向保证：真有人物声明时要能识别。"""
    items = [item("e1", "FastAPI 的创始人是 Sebastián Ramírez。", "fastapi.md")]
    slot = slot_of("FastAPI 的创始人是谁？", items, AnswerType.PERSON.value)
    assert slot.status == SlotStatus.SATISFIED.value
    assert "Sebastián" in slot.extracted_value


# ---------------------------------------------------------------- 6~9 文件名

def test_filename_satisfied_with_trusted_metadata():
    """⑥ 标识符 + 可信文件名 → satisfied，且能独立支撑作答（v2_015）。"""
    items = [item("e1", VECTOR_DB, "vector-db-notes.txt")]
    slot = slot_of("TXT-7F3A 这个标记出现在哪份文档", items, AnswerType.FILENAME.value)
    assert slot.status == SlotStatus.SATISFIED.value
    assert slot.extracted_value == "vector-db-notes.txt"
    assert slot.provides_answer is True
    assert slot.evidence_ids == ("e1",)


def test_filename_override_ignores_low_coverage():
    """⑦ 文件名槽位已定位时，不被关键词覆盖率（0.33）拖成拒答。"""
    items = [item("e1", VECTOR_DB, "vector-db-notes.txt")]
    hint = hint_for("TXT-7F3A 这个标记出现在哪份文档", items)
    assert hint.sufficiency is EvidenceSufficiency.SUFFICIENT
    assert "答案槽位已定位" in hint.reason


def test_filename_unverifiable_without_metadata():
    """⑧ 标识符存在但文件名 metadata 缺失 → unverifiable（不能推断文件名）。"""
    items = [item("e1", VECTOR_DB, None)]
    slot = slot_of("TXT-7F3A 这个标记出现在哪份文档", items, AnswerType.FILENAME.value)
    assert slot.status == SlotStatus.UNVERIFIABLE.value
    assert slot.required is False          # 我们看不懂 ≠ 资料没有
    assert slot.provides_answer is False


def test_filename_rejects_untrusted_metadata():
    """⑨ 纯数字 / db:// 路径 / "未知" 都不是可信文件名。"""
    for bad in ("12345", "db://documents/42", "未知", ""):
        items = [item("e1", VECTOR_DB, bad)]
        slot = slot_of("TXT-7F3A 这个标记出现在哪份文档", items, AnswerType.FILENAME.value)
        assert slot.status == SlotStatus.UNVERIFIABLE.value, bad
        assert slot.provides_answer is False


def test_filename_conflicting_across_files():
    """⑩ 同一标识符出现在两份文件里 → conflicting，不能挑一个。"""
    items = [
        item("e1", VECTOR_DB, "vector-db-notes.txt"),
        item("e2", "附录：再次出现 [SAMPLE-MARKER: TXT-7F3A] 标记。", "appendix.md"),
    ]
    slot = slot_of("TXT-7F3A 这个标记出现在哪份文档", items, AnswerType.FILENAME.value)
    assert slot.status == SlotStatus.CONFLICTING.value
    assert slot.provides_answer is False

    hint = hint_for("TXT-7F3A 这个标记出现在哪份文档", items)
    assert hint.sufficiency is EvidenceSufficiency.CONFLICT


# ---------------------------------------------------------------- 10~13 版本/数值/日期

def test_version_missing():
    """⑪ 问 Redis 版本，证据里只有 Python 3.12 → missing（不能拿依赖版本充数）。"""
    items = [item("e1", DEPLOY, "deployment-checklist.html")]
    slot = slot_of("项目使用的 Redis 版本是多少", items, AnswerType.VERSION.value)
    assert slot.status == SlotStatus.MISSING.value
    assert slot.extracted_value == ""


def test_version_satisfied_near_anchor():
    items = [item("e1", "Redis 版本为 7.2.4,用于本地缓存。", "deploy.md")]
    slot = slot_of("项目使用的 Redis 版本是多少", items, AnswerType.VERSION.value)
    assert slot.status == SlotStatus.SATISFIED.value
    assert slot.extracted_value == "7.2.4"


def test_numeric_missing():
    """⑫ 问副本数，证据里没有任何数字 → missing（v2_041 回归）。"""
    items = [item("e1", VECTOR_DB, "vector-db-notes.txt")]
    slot = slot_of("生产环境的 Milvus 集群应该配几个副本", items, AnswerType.NUMERIC.value)
    assert slot.status == SlotStatus.MISSING.value

    hint = hint_for("生产环境的 Milvus 集群应该配几个副本", items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT


def test_numeric_conflict():
    """⑬ 同一数值声明在两个证据里不同 → CONFLICT。"""
    items = [
        item("e1", "请求超时时间是 30 秒,超过后直接报错。", "a.md"),
        item("e2", "请求超时时间是 60 秒,超过后直接报错。", "b.md"),
    ]
    hint = hint_for("请求超时时间是多少", items)
    assert hint.sufficiency is EvidenceSufficiency.CONFLICT


def test_date_time_missing():
    """⑭ 问几点，证据里没有任何时间表达 → missing。"""
    items = [item("e1", DEPLOY, "deployment-checklist.html")]
    slot = slot_of("公司食堂午饭几点开", items, AnswerType.DATE_TIME.value)
    assert slot.status == SlotStatus.MISSING.value


# ---------------------------------------------------------------- 15~17 多槽位 / 开集

def test_multiple_slots_partially_satisfied():
    """⑮ 多个必需槽位只满足一个 → 必须拒答（不能因为一个满足就放行）。"""
    items = [item("e1", VECTOR_DB, "vector-db-notes.txt")]
    question = "TXT-7F3A 出现在哪份文档？Milvus 集群应该配几个副本？"
    report = analyze_answer_slots(question, items)
    types = [s.slot_type for s in report.slots]
    assert AnswerType.FILENAME.value in types and AnswerType.NUMERIC.value in types

    assert report.blocking, "numeric 缺失必须进 blocking"
    hint = hint_for(question, items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT


def test_multi_evidence_joint_support():
    """⑯ 两个 EvidenceItem 分别支撑两个槽位：槽位层必须都认。"""
    items = [
        item("e1", VECTOR_DB, "vector-db-notes.txt"),
        item("e2", "生产集群建议配 3 个副本,并按可用区打散。", "ops.md"),
    ]
    question = "TXT-7F3A 出现在哪份文档？Milvus 集群应该配几个副本？"
    report = analyze_answer_slots(question, items)
    required = [s for s in report.slots if s.required]
    assert {s.slot_type for s in required} == {
        AnswerType.FILENAME.value, AnswerType.NUMERIC.value}
    assert all(s.status == SlotStatus.SATISFIED.value for s in required), [
        (s.slot_type, s.status) for s in required]
    assert report.blocking == ()
    assert report.provides_answer is True
    # 两个槽位引用了**不同**的证据项 —— 这才是"联合支持"
    ids = {i for s in required for i in s.evidence_ids}
    assert ids == {"e1", "e2"}


def test_numeric_check_stays_single_chunk_conservative():
    """⑯b 已知保守限制：阶段23 的数值检查只看"最佳单块"。

    多块联合时，如果最佳块没有数字，Hint 仍会拒答——这是**刻意保留**的保守行为：
    若改成"任意一块有数字就算通过"，`v2_041`（问副本数）会被别的块里的数字救活，
    重新变成 PARTIAL 放行。这里把限制固化成断言，防止有人"顺手优化"。
    """
    items = [
        item("e1", VECTOR_DB, "vector-db-notes.txt"),
        item("e2", "生产集群建议配 3 个副本,并按可用区打散。", "ops.md"),
    ]
    hint = hint_for("TXT-7F3A 出现在哪份文档？Milvus 集群应该配几个副本？", items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert "数值" in hint.reason


def test_relationship_is_non_blocking():
    """⑰ 关系类问题规则层没有能力 → 非必需，不据此拒答（避免误杀）。"""
    items = [item("e1", LANGCHAIN_DEF, "langchain.md")]
    report = analyze_answer_slots("LangChain 和 LangGraph 是什么关系？", items)
    slot = report.slots[0]
    assert slot.slot_type == AnswerType.RELATIONSHIP.value
    assert slot.required is False
    assert slot.status == SlotStatus.UNVERIFIABLE.value
    assert report.blocking == ()


def test_open_ended_is_non_blocking():
    """⑱ 开放式问题返回 open_ended，不做判断、不阻塞。"""
    items = [item("e1", FASTAPI_DEF, "fastapi.md")]
    report = analyze_answer_slots("为什么说切块是 RAG 里最容易做错的一步", items)
    assert report.answer_types == (AnswerType.OPEN_ENDED.value,)
    assert report.slots[0].required is False
    assert report.slots[0].status == SlotStatus.UNVERIFIABLE.value


def test_unknown_type_does_not_block():
    items = [item("e1", FASTAPI_DEF, "fastapi.md")]
    report = analyze_answer_slots("RAG 分为哪两个阶段", items)
    assert report.answer_types == (AnswerType.UNKNOWN.value,)
    assert report.blocking == ()


# ---------------------------------------------------------------- 18~22 安全与兼容

def test_high_coverage_cannot_override_missing_slot():
    """⑲ 覆盖率 1.0 也不能覆盖槽位失败（安全性质）。"""
    # 证据原样复述了问题，覆盖率必然 1.0，但依然没有许可证名
    echo = "LangChain 的开源许可证是什么"
    items = [item("e1", echo, "langchain.md")]
    hint = hint_for(echo, items)
    assert hint.sufficiency is EvidenceSufficiency.INSUFFICIENT
    assert "license" in hint.reason


def test_no_cross_request_slot_reuse():
    """⑳ 槽位不跨请求复用：两次分析互不影响，也不带 request 级信息。"""
    items_a = [item("e1", LANGCHAIN_DEF, "langchain.md")]
    items_b = [item("e1", FASTAPI_DEF, "fastapi.md")]

    first = analyze_answer_slots("LangChain 的开源许可证是什么？", items_a)
    second = analyze_answer_slots("FastAPI 的创始人是谁？", items_b)
    assert first.slots[0].slot_type == AnswerType.LICENSE.value
    assert second.slots[0].slot_type == AnswerType.PERSON.value
    assert first.slots is not second.slots

    again = analyze_answer_slots("LangChain 的开源许可证是什么？", items_a)
    assert again.as_dict() == first.as_dict()      # 纯函数，无隐藏状态
    assert not hasattr(first.slots[0], "request_id")


def test_slot_evidence_ids_match_real_items():
    """㉑ 槽位引用的 evidence_id 必须来自传入的真实 EvidenceItem，不得虚构。"""
    items = [
        item("rag:aaa", "无关内容。", "x.md"),
        item("rag:bbb", VECTOR_DB, "vector-db-notes.txt"),
    ]
    slot = slot_of("TXT-7F3A 这个标记出现在哪份文档", items, AnswerType.FILENAME.value)
    assert slot.evidence_ids == ("rag:bbb",)
    assert set(slot.evidence_ids) <= {i.evidence_id for i in items}


def test_identifier_requires_literal_match():
    """㉒ 标识符必须字面匹配：enable_gate ≠ enable-gate。"""
    q = "配置项 enable_gate 的默认值是什么"
    ok = slot_of(q, [item("e1", "可通过配置项 enable_gate 打开闸门。")], AnswerType.IDENTIFIER.value)
    assert ok.status == SlotStatus.SATISFIED.value
    assert ok.extracted_value == "enable_gate"

    bad = slot_of(q, [item("e1", "可通过配置项 enable-gate 打开闸门。")], AnswerType.IDENTIFIER.value)
    assert bad.status == SlotStatus.MISSING.value


def test_evidence_hint_backward_compatible():
    """㉓ 旧接口兼容：不传新字段也能构造；旧代码读 hint 不会崩。"""
    old = EvidenceHint(sufficiency=EvidenceSufficiency.PARTIAL)
    assert old.answer_type == ""
    assert old.answer_slots == ()

    payload = json.dumps({"suff": old.sufficiency.value}, ensure_ascii=False)
    assert "partial" in payload


def test_shadow_records_slot_fields(monkeypatch):
    """㉔ Shadow 日志记录槽位字段，且旧字段不丢。"""
    captured: list[dict] = []

    class _Stub:
        @staticmethod
        def info(message: str) -> None:
            captured.append(json.loads(message))

    monkeypatch.setattr(shadow, "logger", _Stub())

    items = [item("e1", LANGCHAIN_DEF, "langchain.md")]
    hint = hint_for("LangChain 的开源许可证是什么？", items)
    decision = shadow.EVIDENCE_GATE.evaluate(RetrievalStatus.SUCCESS, items, hint=hint)

    shadow.record_shadow(
        path="rag",
        request_id="req-stage26",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="test",
        decision=decision,
        query="q",
        user_id=1,
        hint_sufficiency=hint.sufficiency.value,
        hint_rule_version=hint.rule_version,
        answer_type=hint.answer_type,
        answer_slots=shadow._slot_summary(hint),
        slot_rule_version=shadow._slot_rule_version(hint),
    )

    assert captured, "Shadow 没有输出日志"
    row = captured[-1]
    assert row["request_id"] == "req-stage26"
    assert row["answer_type"] == AnswerType.LICENSE.value
    assert row["slot_rule_version"] == SLOT_RULE_VERSION
    assert row["answer_slots"][0]["slot_type"] == AnswerType.LICENSE.value
    assert row["answer_slots"][0]["status"] == SlotStatus.MISSING.value
    assert row["answer_slots"][0]["required"] is True
    # 旧字段仍在
    assert row["hint_sufficiency"] == hint.sufficiency.value
    assert row["sufficiency"] == decision.sufficiency.value


def test_shadow_without_slot_fields_is_compatible(monkeypatch):
    """㉕ 不传槽位字段时，日志里是 None / []，不报错（旧调用方兼容）。"""
    captured: list[dict] = []

    class _Stub:
        @staticmethod
        def info(message: str) -> None:
            captured.append(json.loads(message))

    monkeypatch.setattr(shadow, "logger", _Stub())
    shadow.record_shadow(
        path="rag",
        request_id="req-old",
        retrieval_status=RetrievalStatus.SUCCESS,
        reason="legacy",
    )
    assert captured[-1]["answer_type"] is None
    assert captured[-1]["answer_slots"] == []
    assert captured[-1]["slot_rule_version"] is None


# ---------------------------------------------------------------- 工具函数

def test_split_atomic_questions():
    assert split_atomic_questions("JWT 密钥有什么要求？怎么生成？") == [
        "JWT 密钥有什么要求", "怎么生成"]
    assert split_atomic_questions("只有一个问题") == ["只有一个问题"]
    assert split_atomic_questions("") == []


def test_extract_identifier_tokens_filters_product_names():
    assert extract_identifier_tokens("TXT-7F3A 出现在哪份文档") == ["TXT-7F3A"]
    assert extract_identifier_tokens("配置项 enable_gate 是什么") == ["enable_gate"]
    # 普通产品名不是标识符（不能用来定位文件）
    assert extract_identifier_tokens("FastAPI 的创始人是谁") == []


def test_empty_items_returns_empty_report():
    report = analyze_answer_slots("TXT-7F3A 出现在哪份文档", [])
    assert report.slots == ()
    assert report.answer_types == ()
