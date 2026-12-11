"""文档相关的提示词模板 —— 集中管理，业务代码只引用不硬编码。

🔴 RAG-03：`QA_PROMPT` 的 **System Message 只放可信指令**。
   旧实现把检索到的文档正文（`{context}`）直接拼进 system 消息，
   让用户上传的文档获得了系统指令级权威。本模板改为：
     * system  = `QA_SYSTEM_RULES`（固定规则，不含任何检索内容）；
     * human   = 不可信参考资料（带 nonce 定界，由调用方包装后传入）；
     * human   = 用户问题。
   文档标题 / 文件名 / metadata 同样不可信，只出现在 human 消息里，
   且已由 `untrusted_context.sanitize_source_label()` 清洗。
"""

from langchain_core.prompts import ChatPromptTemplate

from app.rag.untrusted_context import EVIDENCE_HUMAN_TEMPLATE, QA_SYSTEM_RULES

# 1. 文档摘要提示词模板

SUMMARY_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "你是一个企业文档分析助手。"
            "请用不超过{max_points}个总结下面文档,"
            "每个要点一句话，不要臆造文档中没有的信息。",
        ),
        (
            "human",
            "文档标题: {title}\n\n"
            "文档内容: \n{content}",
        ),
    ]
)

# 2. 基于上下文的回答问题模板
#
# 🔴 三条消息的角色分工（缺一不可）：
#   system —— 只有程序定义的可信规则，不含任何检索内容 / 用户可控字段；
#   human  —— 不可信参考资料（调用方已用 nonce 定界包装）；
#   human  —— 用户问题。
# 检索内容**绝不**出现在 system 消息里。

QA_PROMPT = ChatPromptTemplate.from_messages(
    [
        ("system", QA_SYSTEM_RULES),
        ("human", EVIDENCE_HUMAN_TEMPLATE),
        (
            "human",
            "问题: {question}\n\n"
        ),
    ]
)

# 3. 查询问题改写提示词模板
QUERY_REWRITE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "你是检索查询改写助手。用户会给你一个问题，请把它改写成 {max_queries} 条"
            "不同的检索查询，用于向量检索。\n"
            "要求：\n"
            "1. 每条一行，只输出查询本身，不要编号、不要解释、不要引号。\n"
            "2. 用同义词、上位词、或拆解专业术语的方式改写，保持原意不变。\n"
            "3. 不要输出原问题本身。\n"
            "4. 不要编造原问题里没有的信息。",
        ),
        ("human", "问题: {question}"),
    ]
)
