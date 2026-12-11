---
name: rag-evaluation
description: 用冻结测试集跑 RAG 效果回归，判断改动是否真的提升了检索质量
scenarios:
  - 改了切块、embedding 或 rerank 之后要判断有没有变差
  - 需要给出 hit / MRR 这类可对比的数字，而不是"感觉好像好了"
  - 上线前做一次基线复核
---

# RAG 效果评测

## 什么时候用

只要动了检索链路（切块参数、向量模型、rerank 开关、hybrid 权重），
就必须用同一份冻结测试集复跑，**不允许用"抽几条看看"代替评测**。

## 步骤

1. 确认测试集没有被改过：`backend/data/eval/rag_testset.json`（7 类）或 `rag_testset_v2.json`（42 例）。
   测试集一改，历史基线就失去可比性。
2. 跑评测 CLI：
   `python scripts/run_eval.py --testset data/eval/rag_testset_v2.json`
3. 记录三组数字：`hit_rate`、`mrr`、平均 `top1 rerank_score`。
4. 与基线对比。**只报告数字，不下"更好"的结论**——除非差距明显大于样本波动。
5. 如果命中率下降，先查这三处再怀疑模型：
   - 切块是否变了（chunk_index 连续性）
   - rerank 是否被关掉（关掉后没有 rerank_score，阈值判断会退化）
   - 用户过滤是否生效（user_id 没传会检索到别人的文档）

## 约束

- 不要为了让指标好看去改测试集或删掉答不出来的题。
- 单次结果波动不代表回归，至少跑两轮。
- 评测结果只写进报告，不写回测试集文件。
