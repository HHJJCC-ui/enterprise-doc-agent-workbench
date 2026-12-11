# 后端架构

> 当前代码同步版（2026-12-10）。逐行设计决策与踩坑记录见
> `backend/docs/后端架构说明.md`（历史文档）。

## 1. 分层与依赖方向

```
api/routes → schemas + services ─┐
services   → repositories + agent/rag/mcp/core
repositories → models + db（全部 CAS 条件更新在此）
agent      → rag / mcp / services(idempotency) / db.checkpointer
rag        → core(embeddings/rerank) / vectorstore
mcp        → extensions（单向）
extensions → 无框架依赖（纯逻辑）
core       → config（唯一配置入口）
```

硬约束：`extensions` 不 import FastAPI / LangGraph / SQLAlchemy；
`mcp`、`skill_loader` 单向依赖 `extensions`（有测试守护）。

## 2. 应用入口与生命周期（`app/main.py`）

启动（lifespan，顺序执行，失败即拒绝启动）：
1. 业务库连通探测（`DB_RETRY_*` 次数/总时长双上限）；
2. 删除中文档 → 检索隔离注册表同步（**fail closed**：同步失败拒绝启动，RAG-01）；
3. checkpointer 连接池 + 4 张 checkpoint 表幂等初始化；
4. Redis 可选初始化（未启用为 no-op）；
5. 单实例锁：`GET_LOCK deletion:single_instance:<db>`，**拿不到直接拒绝启动**；
6. MCP Server 登记（只登记不连接，配置错误仅记日志）；
7. 未完成文档删除恢复（失败不阻断启动，文档保持隔离）；
8. 未完成账号删除只读发现（仅日志；恢复必须管理员显式触发）。

中间件（由外到内）：SecurityHeadersMiddleware → RequestIDMiddleware →
CORSMiddleware → InstanceWriteGuard。
InstanceWriteGuard 用纯 ASGI 实现（不用 BaseHTTPMiddleware，避免改变取消/异常
传播语义）：非 GET/HEAD/OPTIONS 且未持锁 → 503。

## 3. 路由与关键接口

| 模块 | 路径 | 备注 |
|---|---|---|
| health | `/health` `/health/live` `/health/ready` | ready 以 MySQL 为门控 |
| auth | `/api/v1/auth/register|login|me` | 注册受 AUTH-05 限流 |
| chat | `/api/v1/chat/simple` | 单轮无 RAG |
| agent | `/api/v1/chat/agent` | 非流式 |
| stream | `/api/v1/chat/stream` `/api/v1/chat/confirm` | SSE；6 类业务事件 + 心跳注释帧 |
| rag | `/api/v1/search` `/api/v1/chat/rag` | 检索 / RAG 问答 |
| documents | `/api/v1/documents*`（含 `/upload`、`/{id}/reindex`） | 用户隔离；删除走 deleting 状态机 |
| conversations | `/api/v1/conversations*`（含 `/{id}/messages`） | — |
| mcp | `/api/v1/mcp/permissions|servers*` | 写操作管理员 |
| skills | `/api/v1/skills*` | 写操作管理员 |
| admin | `/api/v1/admin/users*`（停用/恢复/删除预览/永久删除） | 管理员 |

## 4. 关键状态机

### 4.1 Agent 请求（agent_requests）

```
processing ──complete──→ completed（释放会话）
    │  └──fail──→ failed
    │  └──租约过期 + 同 request_id 重试──→ CAS 接管（owner/version 变化，仍 processing，AGT-02）
    │  └──不同 request_id 遇陈旧占用──→ recovery_required（冻结，不自动重跑）
    └──interrupt（工具需确认）──→ awaiting_confirmation ──confirm/超时──→ processing / failed
```

- 结算 fencing（AGT-01）：`complete/fail/cancel_pending` 全部条件 UPDATE；
  旧 owner 或旧版本结算一律失败。
- 租约：`lease_expires_at` + 心跳续期；过期判定缺失/非法字段 fail closed（不接管）。
- 恢复前置：`ensure_user_active`（停用/删除中账号不恢复，AGT-04）。

### 4.2 文档删除（RAG-01）

```
ready ──删除请求（CAS：version+delete_token）──→ deleting
deleting ──向量确认清理──→ MySQL 删行
        └─中断/崩溃──→ 启动恢复流程继续（文档保持不可检索）
```

删除期间检索隔离：`deletion_visibility` 进程内注册表 + lifespan 从库同步 +
`_retrieve` 后置过滤。

### 4.3 账号永久删除（DEL-01/03/05/06）

```
start：校验单 Worker + 单实例锁 + 迁移就绪 → 锁行 → fence 注册 → write_gate 关闭
quiesce：等待在途请求退出（上限）
purge：A 隔离提交 → B evidence/milvus/files/redis/checkpoint 逐段提交 → C 物理删除提交
```

- 每段前：所有权复查（owner_token CAS）+ 领导权复查（`_ensure_instance_leader`）；
- 取消：shield + 5s 边界留痕后重新抛出（DEL-03）；未完成保持 fence/gate 关闭；
- checkpoint 扫描：`ThreadScanResult(ok, threads, error_type)`，`ok=False` 即
  `_CheckpointScanFailed`，不标 completed、不进 C 段（DEL-05）。

### 4.4 单实例锁（DEL-06）

`IS_USED_LOCK(name) == CONNECTION_ID()` 每次核对；断线即丢弃旧连接并按
1s→30s 指数退避重连重抢；释放前核对持有者；数据库不可用保持 fail closed。

## 5. SSE 协议（`api/routes/stream.py`）

- 业务事件：`stage` / `tool` / `answer` / `confirm` / `done` / `error`；
- 心跳：SSE 注释帧 `: ping\n\n`（`STREAM_HEARTBEAT_SECONDS`，默认 15s），
  只在业务事件间隔出现，不进入 event/data（AGT-05）；
- 生产者/消费者队列分离：超时只补心跳，不取消 `__anext__`（不吞 token）；
  结束/异常/客户端断开时清理后台任务。

## 6. RAG 检索链（`rag/`）

query → （可选改写）→ 混合检索（稠密 + BM25 稀疏 + RRF）→ （可选重排）→
不可信上下文隔离（RAG-03）→ 证据闸门（RAG-02 无证据确定性拒答；
EvidenceGate Enforce 默认关）→ 生成 → 证据引用与快照（Shadow 隐私加固）。

## 7. MCP 运行时（`mcp/`）

配置装配（bootstrap：env 优先、文件其次）→ registry（懒连接、单 Server 单连接、
并发释放）→ 双传输（stdio 子进程 / http SSE）→ tools/call 唯一入口 `call_tool`
（MCP-02 Schema 校验 + MCP-03 指纹复核 + 本地信任策略决策）→ 用户确认暂停/恢复。
SSRF 防护：私网/元数据拦截、拒绝 userinfo、不跟随重定向、DNS 解析校验（MCP-SSRF）。
