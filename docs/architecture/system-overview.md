# 系统总览

> 本文与当前代码同步（2026-12-10）。历史设计细节见 `backend/docs/后端架构说明.md`
> 与 `backend/docs/开发进度与验收记录.md`（历史文档，截止 2026-12-09）。

## 1. 项目是什么

「知枢 ZHISHU」—— 企业文档智能问答与 Agent 工作台（前后端分离）：

1. **可检索**：上传企业文档（PDF / DOCX / MD / TXT / HTML），切块、向量化、建立索引，
   支持混合检索（可选）+ 重排（可选），结果带出处；
2. **可问答**：基于检索结果生成答案并附引用；无证据时**确定性拒答**；
3. **可扩展**：MCP 接入外部工具（人工审批），Skill 复用固定工作流，ReAct Agent 多轮执行。

## 2. 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.12 / FastAPI 0.142 / Uvicorn / SQLAlchemy 2(async) / Alembic |
| 编排 | LangChain 1.4 / LangGraph 1.2（MySQL checkpointer） |
| 数据 | MySQL 8 / Milvus Lite（内嵌文件库）/ Redis 6（可选协调层） |
| 模型服务 | DeepSeek（对话）/ 硅基流动 bge-m3（嵌入）/ bge-reranker-v2-m3（重排） |
| 前端 | Vue 3.5 / Vite 8 / vue-router 5（hash）/ 原生 fetch + ReadableStream SSE |

## 3. 组件关系

```
frontend（Vue SPA）
   │  HTTP / SSE（同源或 VITE_API_BASE）
   ▼
backend/app/main.py（FastAPI）
   ├─ SecurityHeaders → RequestID → CORS → InstanceWriteGuard（中间件）
   ├─ api/routes（11 个路由模块，/api/v1）
   ├─ services（业务编排 / 幂等 / 删除 / 权限 / 单实例锁）
   ├─ repositories（数据访问，全部 CAS 条件更新）
   ├─ agent（LangGraph ReAct 图 + 工具 + 确认暂停 + SSE 输出）
   ├─ rag（加载/切块/向量库/混合检索/重排/证据闸门/检索隔离）
   ├─ mcp（协议客户端/双传输/注册表/SSRF/安全策略）+ extensions（纯逻辑）
   └─ core（配置/LLM/嵌入/重排/限流/Redis/安全头）
   │
   ├─ MySQL 8（业务表 + checkpoint 表）
   ├─ Milvus Lite（backend 进程内嵌，单进程独占目录）
   ├─ Redis（可选，执行协调加速；不配置自动降级）
   └─ 本地文件（uploads / evidence_snapshots / skills / mcp 配置）
```

## 4. 关键安全机制一览（详见 `docs/security/security-overview.md`）

| 域 | 机制 |
|---|---|
| 认证 | bcrypt + JWT；AUTH-01 登录限流（账号+IP 双维度）；AUTH-02 CORS 白名单；AUTH-05 注册时间差缓解 |
| 响应 | SEC-07 安全响应头（含条件 HSTS） |
| 检索 | RAG-01 删除状态机与检索隔离；RAG-02 无证据拒答；RAG-03 不可信上下文隔离 |
| MCP | MCP-01 STDIO 命令准入；MCP-02 参数 Schema 校验与人工审批；MCP-03 可信描述与审批指纹 |
| Agent | AGT-01 结算 fencing；AGT-02 陈旧任务租约接管；AGT-03 确认 thread 归属；AGT-04 停用用户执行限制；AGT-05 SSE 心跳 |
| 删除 | DEL-01 三段事务一致性；DEL-02 claim×gate 并发保护；DEL-03 取消留痕；DEL-04 锁定读；DEL-05 checkpoint 扫描 fail closed；DEL-06 单实例锁断线恢复 |
| 前端 | FE-01 Origin 白名单；FE-02 确认请求生命周期；FE-03 reindex 在途反馈；FE-04 多标签页同步 |

## 5. 部署形态

- 本地开发：uvicorn + Vite dev server（代理）；
- 生产推荐：Docker Compose（mysql → migrate → backend → frontend/Nginx），
  单副本，见 `docs/Docker部署说明.md` 与 `docs/deployment/deployment-guide.md`。

## 6. 文档索引

| 文档 | 内容 |
|---|---|
| [backend-architecture.md](backend-architecture.md) | 后端分层与关键状态机 |
| [frontend-architecture.md](frontend-architecture.md) | 前端模块与生命周期 |
| [../development/setup.md](../development/setup.md) | 安装与运行 |
| [../development/configuration.md](../development/configuration.md) | 环境变量全表 |
| [../development/database.md](../development/database.md) | 数据库与迁移 |
| [../development/testing.md](../development/testing.md) | 测试命令与结果 |
| [../security/security-overview.md](../security/security-overview.md) | 全部安全修复机制 |
| [../security/known-limitations.md](../security/known-limitations.md) | 已知限制与 NOT_RUN |
| ../../backend/docs/API接口规范.md | 接口契约（历史文档 + 状态注记） |
