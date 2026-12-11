"""
查询改写 —— 检索前用 LLM 把问题扩写成多条不同表达。
职责边界：
    只做「问题 → 多条问题」。
    不检索、不碰 Milvus、不碰数据库、不融合结果。
    为什么失败要吞掉（返回空列表）：
   改写是**增强**，不是检索的前提。LLM 超时 / 鉴权失败 / 输出格式崩坏，
   都不应该让一次本来能成功的检索变成 500。
   代价是「改写的收益丢了」，但这个代价远小于「整个问答不可用」。

    为什么不缓存改写结果：
   实测 temperature=0 下两次调用给出的改写也不同（deepseek-flash 是推理模型）。
   缓存会把这个随机性固化成"正确答案"，反而误导后续调优。
"""
import re
from app.core.llm import get_llm
from app.prompts.document_prompts import QUERY_REWRITE_PROMPT

#行首编号 / 项目符号：`1. ` `2、` `- ` `* ` `• `
_LEADING_MARK = re.compile(r"^\s*(?:\d+\s*[.、)）]|[-*•])\s*")

#创建一个辅助函数把问题按空格分割并变成小写来进行判重
def _normalize(text: str) -> str:
    """用于判重：去空白、转小写。"""
    return "".join(text.split()).lower()

#创建一个辅助函数用于解析模型输出的改写结果，提取出不同的查询
def _parse(raw: str,question:str,max_queries: int) ->list[str]:
    """
    把模型输出解析成查询列表。
    解析要**宽容**：模型可能返回编号、项目符号、空行、重复行、甚至把原问题也写一遍。
    """
    #创建一个空列表用于存储原问题，防止重复添加
    seen = {_normalize(question)}
    #创建一个空列表用于存储结果
    out : list[str] = []
    #循环从raw取出每一行，判断是否是空行或重复行
    for line in (raw or "").splitlines():
        #用正则表达式匹配行首编号 /项目 、项目符号，去掉它们
        text = _LEADING_MARK.sub("", line).strip().strip('"').strip("'").strip()
        #如果text为空，跳过
        if not text:
            continue

        key = _normalize(text)
        #如果key在seen中，跳过
        if key in seen:
            continue

        #如果key不在seen中，添加到seen中
        seen.add(key)
        #把源数据添加到结果列表
        out.append(text)
        #如果结果列表的长度大于等于max_queries，跳出循环
        if len(out) >= max_queries:
            break
    return out
def rewrite_query(question: str,*,max_queries: int) -> list[str]:
    """返回额外的检索查询（不含原问题）。失败时返回空列表，**不抛异常**。"""
    if max_queries <= 0:
        return []
    try:
        # temperature=0：尽量减少随机性（但实测仍非完全确定，不能据此做缓存）
        llm = get_llm(temperature=0)
        prompt = QUERY_REWRITE_PROMPT.format(
            max_queries=max_queries,
            question=question,
        )
        # 调用模型改写查询
        messages = llm.invoke(prompt)
        # 解析模型输出
        return _parse(messages.content, question, max_queries)
    except Exception:
        # 不改写也要能检索 —— 这里绝不外抛异常
        return []



