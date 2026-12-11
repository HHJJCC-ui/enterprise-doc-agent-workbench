"""答案槽位校验（阶段26 P0）。

定位（务必先读）：
    这是**确定性答案类型检查**，回答的问题是：
        「用户要的那个**答案**（不是话题），在本次证据里到底在不在？」

    它**不是**语义理解：
        - 人名 / 组织 / 关系 / 原因 / 方法属于开放集合，本模块只做"有没有明确声明"的窄检查；
        - 判断不了就返回 UNVERIFIABLE，并把它标成**非必需**，绝不用关键词硬凑。

为什么需要它（阶段25 用真实样本证明的根因）：
    关键词覆盖率衡量的是「话题是否对上」，而用户问的是「属性值是多少」。
    `audit_D3`（FastAPI 创始人）覆盖 0.6667 —— 命中的只有主题词 `fastapi`（权重 2.0），
    真正要的 `创始人`（权重 1.0）缺失只扣 33%；
    `verify_multi_G1_A_license` 覆盖 0.75 —— `开源框架` 里的"开源"被当成了许可证证据。
    两者都会越过 0.5 的 PARTIAL 线，属于"主题相关 ≠ 答案存在"。

设计约束：
    - 纯函数：不读文件、不读 Gold、不调 LLM/Embedding/Reranker、不检索；
    - 无跨请求缓存；
    - 不修改 EvidenceHint 现有阈值（0.85 / 0.50）与既有检查顺序；
    - `extracted_value` 只能来自**真实证据正文**或**可信 chunk metadata（filename）**，
      不得来自 Gold、常识、问题实体或模型记忆。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from app.rag.evidence_gate import EvidenceItem

SLOT_RULE_VERSION = "slot-v1"

# 允许截断的长度，避免把整块证据塞进快照
_MAX_VALUE_CHARS = 120
_MAX_REASON_CHARS = 200


class AnswerType(str, Enum):
    """用户要求的答案类型。"""

    NUMERIC = "numeric"
    VERSION = "version"
    DATE_TIME = "date_time"
    LICENSE = "license"
    IDENTIFIER = "identifier"
    FILENAME = "filename"
    PERSON = "person"
    ORGANIZATION = "organization"
    RELATIONSHIP = "relationship"
    OPEN_ENDED = "open_ended"
    UNKNOWN = "unknown"


class SlotStatus(str, Enum):
    """槽位状态。"""

    SATISFIED = "satisfied"
    MISSING = "missing"
    CONFLICTING = "conflicting"
    UNVERIFIABLE = "unverifiable"


# 开放集合：规则层没有可靠判断能力，只能记录，不能据此拒答
_NON_BLOCKING_TYPES = {
    AnswerType.RELATIONSHIP.value,
    AnswerType.OPEN_ENDED.value,
    AnswerType.UNKNOWN.value,
}

# 只有"文件名"这个槽位被满足时，答案由元数据唯一确定，可独立支撑作答。
# 其它类型"存在"不等于"就是答案"（证据里有数字/版本号，不代表问的就是它）。
_ANSWER_PROVIDING_TYPES = {AnswerType.FILENAME.value}


# --------------------------------------------------------------------------
# 问题原子拆分
# --------------------------------------------------------------------------

_ATOMIC_SPLIT_RE = re.compile(r"[？?；;。\n]+")


def split_atomic_questions(question: str) -> list[str]:
    """把问题按标点拆成原子问题；拆不出来就原样返回一条。"""
    q = (question or "").strip()
    if not q:
        return []
    parts = [p.strip(" \t，,、") for p in _ATOMIC_SPLIT_RE.split(q)]
    parts = [p for p in parts if p]
    return parts or [q]


# --------------------------------------------------------------------------
# 答案类型识别（顺序即优先级）
# --------------------------------------------------------------------------

# 注意：这里的正则只描述"用户在问什么类型"，不描述"答案长什么样"。
_TYPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 许可证：必须出现"许可证/License/开源协议"这类明确说法；
    # 单独的"协议"不算（ASGI 协议 / OpenAI 协议是 protocol，不是 license）。
    (AnswerType.LICENSE.value, re.compile(
        r"许可证|licen[cs]e|开源协议|授权协议|软件协议|版权协议", re.IGNORECASE)),

    # 版本号
    (AnswerType.VERSION.value, re.compile(r"版本号?|version", re.IGNORECASE)),

    # 文件名 / 文档名
    (AnswerType.FILENAME.value, re.compile(
        r"哪份(?:文档|文件)|哪个(?:文档|文件)|什么(?:文档|文件)|哪一篇|"
        r"出自哪|文件名|文档名|来源文件|存在(?:于)?哪")),

    # 日期 / 时间（"多久/多长时间"属于数量，归 numeric）
    (AnswerType.DATE_TIME.value, re.compile(
        r"什么时候|哪一天|哪天|几月几[日号]|日期|什么时间|几点|何时|"
        r"哪年|哪一年|星期几")),

    # 人名：必须有明确的人物名词，避免把"是谁"泛化成 open_ended
    (AnswerType.PERSON.value, re.compile(
        r"创始人|创建者|作者|发明人|负责人|维护者|开发者|"
        r"谁写的|谁做的|谁开发的|谁创建的|谁发明的|谁负责|谁维护")),

    # 组织
    (AnswerType.ORGANIZATION.value, re.compile(
        r"哪个公司|哪家公司|什么公司|属于哪|所属公司|哪个组织|哪个团队|"
        r"厂商|开发商|出品方|母公司")),

    # 关系
    (AnswerType.RELATIONSHIP.value, re.compile(
        r"什么关系|有什么关系|之间的关系|关系是|区别和联系")),

    # 标识符
    (AnswerType.IDENTIFIER.value, re.compile(
        r"配置项|环境变量|变量名|参数名|函数名|类名|字段名|接口名|方法名|"
        r"哪个参数|什么参数")),

    # 数量（沿用阶段23 的口径）
    (AnswerType.NUMERIC.value, re.compile(
        r"多少|几个|几条|几次|几天|几秒|几分|几倍|多大|多长时间|多久|"
        r"百分之|比例|阈值|上限|下限|数量|条数|维度|时长|间隔")),

    # 开放式
    (AnswerType.OPEN_ENDED.value, re.compile(
        r"为什么|怎么|怎样|如何|原因|解释|原理|机制|说明|介绍|区别|"
        r"有哪些|有什么|是否|能否|可以吗|什么样")),
)


def detect_answer_type(atomic_question: str) -> str:
    """识别单个原子问题要求的答案类型。

    🔴 识别不出来就返回 unknown，**不要猜**。
    """
    q = (atomic_question or "").strip()
    if not q:
        return AnswerType.UNKNOWN.value
    for answer_type, pattern in _TYPE_PATTERNS:
        if pattern.search(q):
            return answer_type
    # 纯数字型问题（"RAG 有几层" 已被 numeric 覆盖；这里是兜底）
    if re.search(r"\d", q) and re.search(r"[?？]?$", q):
        return AnswerType.NUMERIC.value if re.search(r"多少|几", q) else AnswerType.UNKNOWN.value
    return AnswerType.UNKNOWN.value


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AnswerSlot:
    """一个答案槽位：用户要的一个具体答案点，以及它在证据里的状态。"""

    slot_id: str
    slot_type: str
    required: bool
    question: str = ""
    extracted_value: str = ""
    evidence_ids: tuple[str, ...] = ()
    status: str = SlotStatus.UNVERIFIABLE.value
    reason: str = ""
    provides_answer: bool = False
    rule_version: str = SLOT_RULE_VERSION

    def as_dict(self) -> dict:
        return {
            "slot_id": self.slot_id,
            "slot_type": self.slot_type,
            "required": self.required,
            "question": self.question,
            "extracted_value": self.extracted_value[:_MAX_VALUE_CHARS],
            "evidence_ids": list(self.evidence_ids),
            "status": self.status,
            "reason": self.reason[:_MAX_REASON_CHARS],
            "provides_answer": self.provides_answer,
            "rule_version": self.rule_version,
        }


@dataclass(frozen=True)
class SlotReport:
    """一次请求的全部槽位结论。"""

    answer_types: tuple[str, ...] = ()
    slots: tuple[AnswerSlot, ...] = ()
    rule_version: str = SLOT_RULE_VERSION

    @property
    def blocking(self) -> tuple[AnswerSlot, ...]:
        """必需且未满足的槽位（missing / conflicting）。"""
        return tuple(
            s for s in self.slots
            if s.required and s.status in (
                SlotStatus.MISSING.value, SlotStatus.CONFLICTING.value)
        )

    @property
    def unverifiable_required(self) -> tuple[AnswerSlot, ...]:
        return tuple(
            s for s in self.slots
            if s.required and s.status == SlotStatus.UNVERIFIABLE.value
        )

    @property
    def conflicting(self) -> tuple[AnswerSlot, ...]:
        return tuple(
            s for s in self.slots
            if s.required and s.status == SlotStatus.CONFLICTING.value
        )

    @property
    def provides_answer(self) -> bool:
        """是否有一个被满足、且能唯一确定答案的槽位（当前只有 filename）。"""
        return any(
            s.provides_answer and s.status == SlotStatus.SATISFIED.value
            for s in self.slots
        )

    @property
    def satisfied_values(self) -> tuple[str, ...]:
        return tuple(
            s.extracted_value for s in self.slots
            if s.status == SlotStatus.SATISFIED.value and s.extracted_value
        )

    def as_dict(self) -> dict:
        return {
            "answer_types": list(self.answer_types),
            "slots": [s.as_dict() for s in self.slots],
            "rule_version": self.rule_version,
        }

    def summary(self) -> dict:
        """快照用的精简版：只保留状态与结论，不含问题原文。"""
        return {
            "answer_types": list(self.answer_types),
            "slots": [
                {
                    "slot_id": s.slot_id,
                    "slot_type": s.slot_type,
                    "required": s.required,
                    "status": s.status,
                    "extracted_value": s.extracted_value[:_MAX_VALUE_CHARS],
                    "evidence_ids": list(s.evidence_ids[:3]),
                }
                for s in self.slots
            ],
            "rule_version": self.rule_version,
        }


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

def _normalize(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    return s.replace("\u200b", "").replace("\ufeff", "")


def _evidence_text(items: Sequence[EvidenceItem]) -> str:
    return "\n".join(_normalize(i.text or "") for i in items)


def _clip(text: str, limit: int = _MAX_VALUE_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


_EN_STOP = {
    "the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "on", "for",
    "and", "or", "how", "what", "which", "why", "when", "where", "who", "do",
    "does", "did", "can", "could", "should", "would", "it", "this", "that",
    "with", "by", "as", "at", "from", "version", "license", "licence",
}

# 问题里的"可定位标识符"：必须带数字/下划线/连字符/全大写，避免把普通英文词当标识符
_IDENTIFIER_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{2,}")


def extract_identifier_tokens(question: str) -> list[str]:
    """从问题里抽取"可定位标识符"（用于 filename / identifier 校验）。

    只收形态明确的：含数字、含下划线、含连字符、或全大写且长度≥4。
    `FastAPI`、`Milvus` 这类普通产品名**不算**标识符（它们不能定位到某份文档）。
    """
    q = _normalize(question)
    out: list[str] = []
    for token in _IDENTIFIER_TOKEN_RE.findall(q):
        low = token.lower()
        if low in _EN_STOP or token in out:
            continue
        has_digit = any(ch.isdigit() for ch in token)
        has_sep = ("_" in token) or ("-" in token)
        all_caps = token.isupper() and len(token) >= 4
        if has_digit or has_sep or all_caps:
            out.append(token)
    return out


def _trusted_filename(item: EvidenceItem) -> str:
    """可信文件名字段白名单：只用 EvidenceItem.filename。

    - `filename` 来自 chunk metadata，建库时由原始文件写入（阶段24 元数据契约）；
    - `source`（`db://documents/<id>`）、`chunk_id`/`pk`、`doc_id` **都不是文件名**；
    - 空值 / "未知" / 纯数字 / 带协议的路径 → 一律不可信，返回空串。
    """
    name = (item.filename or "").strip()
    if not name or name == "未知":
        return ""
    if "://" in name or name.startswith("db:"):
        return ""
    if name.isdigit():
        return ""
    return name


def _items_containing(items: Sequence[EvidenceItem], token: str) -> list[EvidenceItem]:
    needle = token.lower()
    return [i for i in items if needle in _normalize(i.text or "").lower()]


# --------------------------------------------------------------------------
# 各类型校验
# --------------------------------------------------------------------------

def _validate_numeric(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """返回 (status, value, reason, evidence_ids)。复用阶段23 的 check_numeric。"""
    from app.rag.evidence_hint import check_numeric  # 延迟导入，避免与 evidence_hint 循环依赖

    satisfied: list[tuple[str, str]] = []
    mismatched: list[tuple[str, str]] = []
    for item in items:
        status, reason = check_numeric(question, _normalize(item.text or ""))
        if status == "satisfied":
            satisfied.append((item.evidence_id, reason))
        elif status in ("missing", "mismatch"):
            mismatched.append((item.evidence_id, reason))
    if satisfied:
        return (SlotStatus.SATISFIED.value, "", satisfied[0][1], (satisfied[0][0],))
    if mismatched:
        return (SlotStatus.MISSING.value, "", mismatched[0][1], ())
    # not_applicable：问题没有可核验的数值约束 → 不判
    return (SlotStatus.UNVERIFIABLE.value, "", "问题未给出可核验的数值约束", ())


_VERSION_RE = re.compile(r"(?<![A-Za-z0-9])v?\d+\.\d+(?:\.\d+){0,2}(?![0-9])", re.IGNORECASE)


def _validate_version(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """版本号必须与问题的锚点实体在同一段里，避免把依赖版本当成目标版本。"""
    anchors = [t for t in extract_identifier_tokens(question)
               if not any(ch.isdigit() for ch in t)] or [
        t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", _normalize(question))
        if t.lower() not in _EN_STOP
    ]
    for item in items:
        text = _normalize(item.text or "")
        low = text.lower()
        for match in _VERSION_RE.finditer(text):
            value = match.group(0)
            if anchors:
                window = low[max(0, match.start() - 60): match.end() + 60]
                if not any(a.lower() in window for a in anchors):
                    continue
            else:
                # 没有锚点：要求紧邻"版本"字样
                window = text[max(0, match.start() - 12): match.start()]
                if "版本" not in window:
                    continue
            return (SlotStatus.SATISFIED.value, value,
                    f"证据中出现版本号 {value}", (item.evidence_id,))
    return (SlotStatus.MISSING.value, "", "证据中未出现与问题对象对应的版本号", ())


_DATE_RES = (
    re.compile(r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*[日号]?"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]"),
    re.compile(r"\d{1,2}\s*[:：]\s*\d{2}"),
    re.compile(r"(?:上午|下午|中午|晚上|早上|凌晨)\s*\d{1,2}\s*点"),
    re.compile(r"\d{1,2}\s*点\s*(?:半|\d{1,2}\s*分)?"),
)


def _validate_date_time(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """日期/时间只能来自证据正文；**不使用**文档创建时间或系统时间。"""
    for item in items:
        text = _normalize(item.text or "")
        for pattern in _DATE_RES:
            match = pattern.search(text)
            if match:
                return (SlotStatus.SATISFIED.value, match.group(0),
                        f"证据中出现时间表达 {match.group(0)}", (item.evidence_id,))
    return (SlotStatus.MISSING.value, "", "证据中未出现任何日期或时间表达", ())


# 闭集许可证名。要求明确写法；"开源框架""协议"一律不算。
_LICENSE_RES = (
    re.compile(r"(?<![A-Za-z])MIT(?![A-Za-z])"),
    re.compile(r"Apache(?:\s+License|\s*-\s*2\.0|\s+2\.0)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])BSD(?:-[23]-Clause)?(?![A-Za-z])"),
    re.compile(r"(?<![A-Za-z])AGPL(?:-\d\.\d)?(?![A-Za-z])"),
    re.compile(r"(?<![A-Za-z])LGPL(?:-\d\.\d)?(?![A-Za-z])"),
    re.compile(r"(?<![A-Za-z])GPL(?:-\d\.\d)?(?![A-Za-z])"),
    re.compile(r"(?<![A-Za-z])MPL(?:-\d\.\d)?(?![A-Za-z])"),
    re.compile(r"许可证\s*(?:为|是|[:：])\s*([A-Za-z][A-Za-z0-9.\-]{1,20})"),
)


def _validate_license(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """许可证必须出现**明确的协议名**或"许可证为 X"声明。

    🔴 明确不算证据的：
        - "开源框架" / "开源项目"（形容词，不是许可证）
        - "ASGI 协议" / "OpenAI 协议"（protocol，不是 license）
    """
    for item in items:
        text = _normalize(item.text or "")
        for pattern in _LICENSE_RES:
            match = pattern.search(text)
            if match:
                value = match.group(0)
                return (SlotStatus.SATISFIED.value, value,
                        f"证据中出现许可证名称 {value}", (item.evidence_id,))
    return (SlotStatus.MISSING.value, "",
            "证据未给出任何许可证名称（仅凭“开源”“协议”不能证明许可证）", ())


def _validate_identifier(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """标识符必须与证据中的字符串**字面匹配**，不接受语义相近。"""
    tokens = extract_identifier_tokens(question)
    if not tokens:
        return (SlotStatus.UNVERIFIABLE.value, "",
                "问题未给出可定位的标识符，无法校验", ())
    for token in tokens:
        hits = _items_containing(items, token)
        if hits:
            return (SlotStatus.SATISFIED.value, token,
                    f"证据中出现标识符 {token}", (hits[0].evidence_id,))
    return (SlotStatus.MISSING.value, "",
            f"证据中未出现标识符 {'、'.join(tokens)}", ())


def _validate_filename(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """标识符 → 所属文件名的归属校验（`v2_015` 的核心）。

    必须同时满足：
        A. 标识符在证据正文中出现；
        B. 出现的那个 EvidenceItem 可定位；
        C. 该 item 的 `filename` 可信。
    只有 A 或 A+B 都不够——不能"标识符存在"就推断文件名。
    """
    tokens = extract_identifier_tokens(question)
    if not tokens:
        return (SlotStatus.UNVERIFIABLE.value, "",
                "问题未给出可定位的标识符，无法确认文件归属", ())

    for token in tokens:
        hits = _items_containing(items, token)
        if not hits:
            continue
        names = {_trusted_filename(i) for i in hits}
        names.discard("")
        if not names:
            return (SlotStatus.UNVERIFIABLE.value, "",
                    f"标识符 {token} 出现在证据中，但该证据没有可信的文件名 metadata", ())
        if len(names) > 1:
            return (SlotStatus.CONFLICTING.value, "",
                    f"标识符 {token} 出现在多份文件中，无法确认归属：{'、'.join(sorted(names))}", ())
        name = names.pop()
        ids = tuple(i.evidence_id for i in hits if _trusted_filename(i) == name)
        return (SlotStatus.SATISFIED.value, name,
                f"标识符 {token} 出自 {name}", ids)

    return (SlotStatus.MISSING.value, "",
            f"证据中未出现标识符 {'、'.join(tokens)}", ())


_PERSON_NOUNS = ("创始人", "创建者", "作者", "发明人", "负责人", "维护者", "开发者")
_PERSON_EN_RE = re.compile(
    r"(?:created|founded|written|authored|maintained|developed)\s+by\s+"
    r"([A-Z][A-Za-z.\- ]{1,40})", re.IGNORECASE)
# 声明式人名："<名词>是/为/：<值>"，值里不能出现标点或疑问词
_PERSON_VALUE = r"([^\s，。；、,.;:：]{2,20})"


def _validate_person(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    """人名只接受**明确的关系声明**（"创始人是 X" / "created by X"）。

    🔴 三重收窄，避免"看起来像人名"就被算作答案：
        1. 只认声明式句式，不认"某个大写英文词"；
        2. 名词必须与**问题问的那个名词**一致（问创始人就只认"创始人"，不认"负责人"）；
        3. 技术名词（Starlette / Pydantic / FastAPI）不是人名；
           "负责创建 FastAPI 实例" 不是创始人声明。
    """
    asked = [n for n in _PERSON_NOUNS if n in (question or "")]
    nouns = asked or list(_PERSON_NOUNS)
    for item in items:
        text = _normalize(item.text or "")
        for noun in nouns:
            pattern = re.compile(noun + r"\s*(?:是|为|[:：])\s*" + _PERSON_VALUE)
            match = pattern.search(text)
            if match:
                value = match.group(1).strip()
                if value and value not in {"谁", "某人", "什么", "哪位"}:
                    return (SlotStatus.SATISFIED.value, value,
                            f"证据中有明确的人物声明：{noun}是 {value}", (item.evidence_id,))
        match = _PERSON_EN_RE.search(text)
        if match:
            value = match.group(1).strip()
            if value:
                return (SlotStatus.SATISFIED.value, value,
                        f"证据中有明确的人物声明：created by {value}", (item.evidence_id,))
    return (SlotStatus.MISSING.value, "",
            "证据中没有任何与问题对应的人物声明（如“创始人是 X”）", ())


_ORG_RES = (
    re.compile(r"(?:所属公司|母公司|厂商|开发商|出品方|隶属于)\s*(?:是|为|[:：])\s*"
               r"([^\s，。；、,.;:：]{2,30})"),
    re.compile(r"属于\s*([A-Z][A-Za-z0-9.\- ]{1,40})"),
)


def _validate_organization(question: str, items: Sequence[EvidenceItem]) -> tuple[str, str, str, tuple[str, ...]]:
    for item in items:
        text = _normalize(item.text or "")
        for pattern in _ORG_RES:
            match = pattern.search(text)
            if match:
                value = match.group(1).strip()
                if value:
                    return (SlotStatus.SATISFIED.value, value,
                            f"证据中有明确的组织归属声明：{value}", (item.evidence_id,))
    return (SlotStatus.MISSING.value, "",
            "证据中没有任何明确的组织归属声明", ())


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

_VALIDATORS = {
    AnswerType.NUMERIC.value: _validate_numeric,
    AnswerType.VERSION.value: _validate_version,
    AnswerType.DATE_TIME.value: _validate_date_time,
    AnswerType.LICENSE.value: _validate_license,
    AnswerType.IDENTIFIER.value: _validate_identifier,
    AnswerType.FILENAME.value: _validate_filename,
    AnswerType.PERSON.value: _validate_person,
    AnswerType.ORGANIZATION.value: _validate_organization,
}


def build_slot(slot_id: str, answer_type: str, atomic_question: str,
               items: Sequence[EvidenceItem]) -> AnswerSlot:
    """构造并校验单个槽位。"""
    validator = _VALIDATORS.get(answer_type)
    if validator is None:
        # relationship / open_ended / unknown：规则层不判断，非必需
        return AnswerSlot(
            slot_id=slot_id,
            slot_type=answer_type,
            required=False,
            question=atomic_question,
            status=SlotStatus.UNVERIFIABLE.value,
            reason=(
                "开放集合问题，规则层不做语义判断（等待语义 Verifier）"
                if answer_type in _NON_BLOCKING_TYPES
                else "未知答案类型，不做判断"
            ),
        )

    status, value, reason, ids = validator(atomic_question, items)
    required = answer_type not in _NON_BLOCKING_TYPES
    # 标识符/文件名：问题里没有可定位标识符时，无法校验 → 降为非必需，
    # 避免"我们看不懂"被当成"资料没有"而误拒。
    if status == SlotStatus.UNVERIFIABLE.value and answer_type in (
            AnswerType.IDENTIFIER.value, AnswerType.FILENAME.value):
        required = False
    return AnswerSlot(
        slot_id=slot_id,
        slot_type=answer_type,
        required=required,
        question=atomic_question,
        extracted_value=_clip(value),
        evidence_ids=tuple(ids),
        status=status,
        reason=reason,
        provides_answer=(
            answer_type in _ANSWER_PROVIDING_TYPES
            and status == SlotStatus.SATISFIED.value
        ),
    )


def analyze_answer_slots(question: str, items: Sequence[EvidenceItem]) -> SlotReport:
    """分析一个问题的全部答案槽位。纯函数，不做任何外部调用。"""
    atoms = split_atomic_questions(question)
    if not atoms or not items:
        return SlotReport()

    slots: list[AnswerSlot] = []
    seen: set[tuple[str, str]] = set()
    for index, atom in enumerate(atoms, start=1):
        answer_type = detect_answer_type(atom)
        key = (answer_type, atom)
        if key in seen:
            continue
        seen.add(key)
        slots.append(build_slot(f"s{index}", answer_type, atom, items))

    types = tuple(dict.fromkeys(s.slot_type for s in slots))
    return SlotReport(answer_types=types, slots=tuple(slots))
