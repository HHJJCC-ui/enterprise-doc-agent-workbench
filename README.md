# ai-project：企业文档智能问答与 Agent 工作台

一个前后端分离的 RAG + Agent 应用：用户上传企业文档，系统切块、向量化、建立索引，
之后可以基于这些私有文档提问，并支持多轮对话、工具调用（MCP）、Skill 复用与用户确认。

后端 FastAPI + LangGraph，前端 Vue 3。既可以本地直接跑，也可以用 Docker Compose 一键起
（`docker-compose.yml` + `backend/Dockerfile` + `frontend/Dockerfile`，说明见
[`docs/Docker部署说明.md`](docs/Docker部署说明.md)）。

> 本文只写代码里确实存在、且经过验证的能力。标注规则见「核心功能」一节。
> 详细实现原理放在 [`backend/docs/`](backend/docs/)，本文不重复。

---

## 1. 解决的问题

企业内部文档散落在 PDF / Word / Markdown 里，靠关键词搜不到、靠人记不住。本项目做三件事：

1. **可检索**：把文档切块后做向量检索（可选混合检索 + 重排），返回带出处的片段；
2. **可问答**：把检索结果交给大模型生成答案，并附上引用来源，检索不到就明确拒答；
3. **可扩展**：通过 MCP 接入外部工具（文件系统、数据库等），通过 Skill 复用固定的工作流程。

---

## 2. 核心功能

状态标记含义：

| 标记 | 含义 |
| --- | --- |
| IMPLEMENTED | 代码已实现 |
| TESTED | 有单元/逻辑断言测试覆盖 |
| INTEGRATION TESTED | 有连真实依赖（MySQL / 子进程 / 本地 HTTP 服务）的测试 |
| E2E TESTED | 在真实浏览器里走通过（本项目**无自动化浏览器 E2E 基础设施**，历史上为手工/一次性脚本验收，脚本未入库） |
| PARTIAL | 部分实现或部分验证 |
| NOT TESTED | 未验证 |

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 文档上传 / 解析 / 切块 / 索引 | TESTED | PDF、DOCX、MD、TXT、HTML；支持重新索引 |
| 向量检索 + 引用 | TESTED | Milvus Lite；结果带 filename / page / section |
| 混合检索（BM25 + 向量） | TESTED | jieba 分词，Milvus 稀疏索引 |
| 重排（Rerank） | TESTED | 硅基流动 `bge-reranker-v2-m3`；默认开启 |
| 查询改写 / MMR | TESTED | 默认关闭，评测显示改写净收益为 0、MMR 无提升 |
| 无证据拒答（RAG-02） | TESTED | NO_DOCS / 空正文 / 全被过滤 → 确定性拒答，不调模型，硬编码不依赖配置 |
| ReAct Agent（LangGraph） | TESTED | 工具调用 + 多轮记忆（MySQL checkpointer） |
| SSE 流式问答 | TESTED | `stage` / `tool` / `answer` / `confirm` / `done` / `error` 六类事件 + `: ping` 心跳（AGT-05） |
| 幂等状态机（B-02） | INTEGRATION TESTED | 真实 MySQL；CAS + 版本号，同会话串行 |
| 陈旧任务恢复（AGT-02） | TESTED | 租约过期 CAS 接管；不同请求遇陈旧占用冻结不重跑 |
| 任务结算 fencing（AGT-01） | TESTED | 任何路径最多结算一次，旧执行者写入全部失效 |
| MCP STDIO Transport | INTEGRATION TESTED | 真实子进程，真管道 |
| MCP HTTP Transport | INTEGRATION TESTED | 本地 HTTP 服务；**未与第三方 MCP Server 联调** |
| MCP Tool 安全策略（MCP-02） | TESTED | ALLOWED / CONFIRM / BLOCKED；参数 Schema 校验 + 人工审批 |
| MCP 审批指纹（MCP-03） | TESTED | arguments_hash + 定义指纹复核，漂移即 409 |
| MCP SSRF 防护 | TESTED | 拦截私网/元数据地址、拒绝 userinfo、不跟随重定向、DNS 解析校验 |
| STDIO 命令准入白名单（MCP-01） | TESTED | 管理接口新增 Server 需运维预登记命令前缀 |
| MCP 用户确认（暂停 / 恢复） | INTEGRATION TESTED | 真实 MySQL + checkpointer + 子进程 |
| HTTP 确认接口 + 前端确认卡片 | TESTED | 批准 / 拒绝链路已验证；409、断网等异常场景无自动化浏览器验证 |
| Skill Loader（发现 / 解析 / 路径校验） | TESTED | 真实文件系统，含符号链接越界用例 |
| MCP / Skill 管理 API | TESTED | 列表 / 详情 / 上传 / 删除 / 连接 / 断开 / 测试 / 工具列表 |
| 账号停用与恢复 | INTEGRATION TESTED | `is_active` 数据库字段；停用后旧 JWT 401 |
| 停用用户工具执行限制（AGT-04） | TESTED | 工具执行前重查 `is_active`，不信任闭包捕获 |
| 文档删除状态机（RAG-01） | INTEGRATION TESTED | deleting 状态 + 检索隔离 + 启动恢复；真实 MySQL |
| 账号永久删除（DEL-01/03/05/06） | INTEGRATION TESTED | 三段事务 + 取消留痕 + 扫描 fail closed + 单实例锁；隔离 MySQL |
| 单实例锁断线恢复（DEL-06） | TESTED | 退避重连重抢；**真实 MySQL 空闲超时场景 NOT_RUN** |
| 登录限流 / CORS / 安全头（AUTH-01/02、SEC-07） | TESTED | 双维度限流；CORS 白名单默认空；条件 HSTS |
| 多标签页登录态同步（FE-04） | TESTED | storage 事件判定；浏览器双标签页 E2E 未执行 |
| EvidenceGate（证据闸门） | PARTIAL | Shadow 模式默认开启；**Enforce 默认关闭**，见「当前限制」 |

---

## 3. 技术栈

**后端**

| 类别 | 选型 |
| --- | --- |
| 语言 / 运行时 | Python 3.12.10 |
| Web | FastAPI 0.142.2 + Uvicorn 0.54.0 |
| 数据校验 | Pydantic 2.13.5 + pydantic-settings |
| 数据库 | MySQL 8 + SQLAlchemy 2.0（async）+ aiomysql |
| 迁移 | Alembic 1.20 |
| LLM 编排 | LangChain 1.4.4 + LangGraph 1.2.14 |
| 向量库 | Milvus Lite 3.2（本地文件，无需服务端）+ pymilvus 3.0 |
| 协调层 | Redis 6.4（**可选**，不配置也能跑） |
| 认证 | PyJWT + bcrypt |

**前端**

| 类别 | 选型 |
| --- | --- |
| 框架 | Vue 3.5（`<script setup>`） |
| 构建 | Vite 8 |
| 路由 | vue-router 5（hash 模式） |
| HTTP | 原生 `fetch`（SSE 用 `ReadableStream` 手工解析） |
| 状态管理 | 组件内 `ref` / `computed`，未引入 Pinia |

---

## 4. 系统架构

```
┌────────────────────┐        HTTP / SSE        ┌──────────────────────────────┐
│  Vue 3 SPA (:5173) │ ───────────────────────> │  FastAPI (:8000)             │
│  工作台 / 问答 /    │ <─────────────────────── │  api/routes/                 │
│  文档 / Skill / MCP │                          └───────────┬──────────────────┘
└────────────────────┘                                      │
                                                            ▼
                            ┌───────────────────────────────────────────────────┐
                            │  services（业务编排：文档、会话、幂等、上传）        │
                            └───────┬───────────────────────┬───────────────────┘
                                    ▼                       ▼
                    ┌───────────────────────┐   ┌───────────────────────────┐
                    │  agent（LangGraph）    │   │  rag（检索 / 切块 / 重排） │
                    │  ReAct 图 + 工具节点   │   │  Milvus + BM25 + Rerank   │
                    └───────┬───────────────┘   └───────────────────────────┘
                            ▼
                    ┌───────────────────────┐   ┌───────────────────────────┐
                    │  mcp（运行时）         │   │  skill_loader             │
                    │  client / registry /  │   │  发现 + 解析 + 路径校验     │
                    │  stdio / http 传输     │   └───────────────────────────┘
                    └───────────┬───────────┘
                                ▼
                    ┌───────────────────────┐
                    │  extensions（纯逻辑）   │  词表 / 数据契约 / 校验 / 安全策略
                    └───────────────────────┘
```

分层约束：`extensions` 是纯逻辑层，不 import FastAPI / LangGraph / SQLAlchemy；
`mcp` 与 `skill_loader` 单向依赖 `extensions`，反向禁止（有测试守护）。

---

## 5. 核心业务流程

**一次问答（SSE）**

```
前端 POST /api/v1/chat/stream（带 Idempotency-Key）
  → 幂等层 claim()：MySQL CAS 抢占会话执行权（同一会话串行）
  → 组装上下文：选中的 Skill（可选）+ MCP 工具（可选）
  → LangGraph ReAct 图：agent 节点决定是否调工具 → tools 节点执行 → 回到 agent
  → SSE 逐帧推送：stage / tool / answer / done
  → 幂等层 complete()：落库答案 + 释放会话
```

**需要用户确认的工具调用**

```
工具安全策略判定为 CONFIRM
  → 工具内 interrupt() 暂停图 → 幂等层把请求置为 awaiting_confirmation
  → SSE 推 confirm 事件（工具名 / Server / 原因 / 过期时间 / 参数摘要）
  → 用户在前端确认卡片点「批准」或「拒绝」
  → POST /api/v1/chat/confirm
       批准：CAS 恢复执行权 → Command(resume=True) → 重跑安全策略 → 执行
       拒绝：Command(resume=False) → 工具返回"被拒绝" → 不执行
  → 继续流式返回最终答案
```

**文档入库**

```
上传 → 保存文件 → 解析（PDF/DOCX/MD/TXT/HTML）→ 切块 → Embedding → 写入 Milvus
     → documents.status: pending → ready / failed
```

---

## 6. 目录结构

```
ai-project/
├── backend/
│   ├── app/
│   │   ├── main.py              FastAPI 入口与生命周期、中间件、路由挂载
│   │   ├── api/                 路由、依赖、错误处理、请求追踪
│   │   ├── agent/               LangGraph 图、节点、工具、SSE 输出、确认暂停
│   │   ├── rag/                 加载、切块、向量库、混合检索、重排、证据闸门、检索隔离
│   │   ├── mcp/                 MCP 客户端、双传输、注册表、SSRF、安全策略
│   │   ├── extensions/          纯逻辑：词表 / 数据契约 / 校验 / 安全策略
│   │   ├── services/            业务编排（文档、会话、幂等、账号/文档删除、权限）
│   │   ├── repositories/        数据访问（CAS 全在这里）
│   │   ├── models/ schemas/     ORM 模型与出入参
│   │   ├── core/                配置、LLM、Redis 协调、重排、限流、安全头
│   │   ├── judge/ eval/         评估打分与评测指标
│   │   └── skill_loader.py      Skill 发现与解析
│   ├── alembic/                 数据库迁移（head = 9d4e2f7a1c63）
│   ├── data/                    eval（评测集）/ sample（测试样本）/ skills（内置技能）
│   ├── docs/                    历史技术文档（API/架构/进度/MCP-Skill）
│   ├── tests/                   unit / integration
│   ├── scripts/                 初始化与验证脚本
│   ├── requirements.txt         运行依赖
│   └── requirements-dev.txt     测试与开发依赖
├── frontend/
│   ├── src/                     views / components / api / utils / styles / router / composables
│   ├── tests/                   纯逻辑断言脚本（node，8 个）
│   └── package.json
├── docs/                        与代码同步的项目文档（architecture / development / security / deployment）
├── docker-compose.yml           Docker Compose 编排（mysql / migrate / backend / frontend）
└── README.md
```

> 说明：`patches/`（P1 历史修复补丁，修复已并入代码）与
> `backend/scripts/_probe_auth_*.py`（临时探针，会写库）**不随公开仓库发布**
> （见 `.gitignore` 的「公开发布排除项」）；本地副本仍保留这些文件。

---

## 7. 环境要求

| 项 | 版本 | 必需 |
| --- | --- | --- |
| Python | 3.12（实测 3.12.10） | 是 |
| Node.js | 20 及以上（实测 v22.23.4） | 是（前端） |
| npm | 10 及以上（实测 10.9.9） | 是（前端） |
| MySQL | 8.x | 是 |
| Redis | 5.0 及以上 | 否（不配置自动降级） |

---

## 8. 后端安装与启动

```bash
cd backend

# 1. 创建虚拟环境（建议放在仓库根目录的 .venv）
python -m venv ../.venv
../.venv/Scripts/activate        # Windows
# source ../.venv/bin/activate   # macOS / Linux

# 2. 安装依赖
pip install -r requirements.txt
pip install -r requirements-dev.txt   # 跑测试需要

# 3. 配置环境变量（见第 11 节）
cp .env.example .env
# 编辑 .env，填入数据库密码与 API Key

# 4. 建表
python -m alembic upgrade head

# 5. 启动
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动后可访问 `http://127.0.0.1:8000/docs` 查看接口文档。

> 注意：应用启动时会调用官方 `AIOMySQLSaver.setup()` 幂等创建/升级 4 张 checkpoint 表
> （以及 `checkpoint_migrations`，不在 Alembic 管理范围内）。重复启动不会重复建表，
> 也不会在每次对话请求时执行。启动阶段还会对业务库与 checkpointer 池做有限次数重试，
> 参数见 `DB_RETRY_*`。

---

## 9. 前端安装与启动

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173
```

Vite 已配置代理：`/api`、`/health`、`/openapi.json`、`/docs`、`/redoc` 转发到 `http://127.0.0.1:8000`。

其它脚本：

```bash
npm run build             # 生产构建
npm run preview           # 预览构建产物
npm run test:extensions   # 纯逻辑断言（不需要浏览器）
```

> 本机若只监听 IPv6，访问 `http://[::1]:5173`。

---

## 10. 数据库初始化

```sql
CREATE DATABASE ai_project DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

```bash
cd backend
python -m alembic upgrade head      # 建表
python -m alembic check             # 确认模型与库结构一致
python -m alembic downgrade -1      # 回滚一步（可选）
```

向量库不需要单独建库：Milvus Lite 以本地文件形式存放在 `backend/data/milvus/`，
首次写入时自动创建集合。

---

## 11. 环境变量

完整变量清单（含默认值与敏感标记）见 [`docs/development/configuration.md`](docs/development/configuration.md)
与 `backend/.env.example`（只含占位值）。关键项：

| 变量 | 作用 | 不配置的后果 |
| --- | --- | --- |
| `DB_HOST` / `DB_PORT` / `DB_USERNAME` / `DB_PASSWORD` / `DB_DATABASE` | MySQL 连接 | **服务无法启动** |
| `JWT_SECRET` | JWT 签名密钥 | **服务无法启动**（启动校验必填） |
| `DATA_ROOT` / `UPLOAD_DIR` | 统一数据根目录 / 上传目录 | 用默认值 `backend/data` 下的 `uploads` |
| `DB_RETRY_*` | 启动连接重试次数与退避 | 用默认值 5 次 / 总计 30 秒 |
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | 大模型（默认 DeepSeek） | 问答类接口全部失败 |
| `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` | 向量化（默认 `BAAI/bge-m3`） | 文档无法索引；检索报错 |
| `RERANK_API_KEY` / `RERANK_ENABLED` | 重排（**即使关闭也必须配置 Key**） | 关闭后检索仍可用，但缺少 `rerank_score` |
| `VECTORSTORE_URI` / `VECTORSTORE_COLLECTION_NAME` | Milvus Lite 路径与集合名 | 用默认值（集合默认 `doc_chunks_v3`） |
| `REDIS_ENABLED` / `REDIS_URL` | 执行协调加速层 | 自动降级为纯 MySQL 协调 |
| `STREAM_HEARTBEAT_SECONDS` | SSE 心跳间隔（AGT-05） | 用默认值 15s；**必须小于网关 idle timeout** |
| `CORS_ALLOW_ORIGINS` | 跨域白名单（AUTH-02） | 空 = 不允许任何跨域（安全默认，`*` 一律拒绝） |
| `SECURITY_HEADERS_*` | 安全响应头（SEC-07） | 用默认值 |
| `LOGIN_RATE_LIMIT_*` | 登录/注册限流（AUTH-01） | 用默认值 |
| `EVIDENCE_GATE_*` | 证据闸门与 Shadow 日志 | 用默认值（Enforce 默认关闭） |
| `MCP_SERVERS_JSON` | MCP Server 配置（JSON 数组） | 无 MCP 工具，其余功能正常 |
| `MCP_HTTP_SSE_TOTAL_TIMEOUT` | HTTP MCP 整次请求的总时限（秒，默认 120） | 用默认值 120 秒 |
| `SKILL_ROOT` | Skill 根目录 | 默认 `backend/data/skills` |

> `MCP_SERVERS_JSON`、`SKILL_ROOT`、`MCP_SERVERS_FILE`、`MCP_STDIO_*`、
> `MCP_ALLOWED_PRIVATE_TARGETS`、`MCP_DNS_TIMEOUT_SECONDS`、`MCP_HTTP_SSE_TOTAL_TIMEOUT`、
> `EVIDENCE_GATE_SHADOW_ENABLED`、`EVIDENCE_SNAPSHOT_DIR`、`JUDGE_*`
> 都通过 `os.getenv` 读取（多为运维/安全开关或令牌变量名），
> **写进 `.env` 不会生效**，需要设置成真正的环境变量（或用默认值）。

健康检查：`GET /health`（历史接口，静态 ok）、`GET /health/live`（只判断进程存活）、
`GET /health/ready`（MySQL 连通才返回 200；Redis / Milvus 状态如实列出，
其中 Milvus 仅在客户端已初始化时做只读探测，不会在健康检查里创建向量库）。

### MCP Server 配置的两个来源

| 来源 | 由谁写入 | 适用场景 |
| --- | --- | --- |
| `MCP_SERVERS_JSON` 环境变量 | 部署时配置 | 运维预先登记，可携带受信策略 |
| `backend/data/mcp_servers.json` | `POST /api/v1/mcp/servers`（管理页） | 运行时动态增删 |

- 文件路径可用 `MCP_SERVERS_FILE` 覆盖，默认 `backend/data/mcp_servers.json`；
- 启动时**先读环境变量、再读文件**；同名冲突以环境变量为准，文件版本被跳过；
- 文件配置在注册时一律使用 `McpTrustPolicy()`：`trusted=False` 且三张名单为空，工具默认无法进入 `ALLOWED`；`decide_tool_policy` 对未信任工具返回 `CONFIRM`（而非 `BLOCKED`，除非命中本地禁止名单），用户确认后仍需经 `call_tool` 重新执行安全策略才能调用；文件配置中的 `trusted=true` 会被 `validate_mcp_server` 判为未知字段而拒绝；
- 管理接口写入的 HTTP 认证字段 `auth.token_env` 与 `headers_env` 保存的是环境变量名，不是令牌明文；但底层配置存储不会剥离 `env`，`validate_mcp_server` 也允许 STDIO 配置携带 `env` 键值，因此手动编辑 JSON 或绕过 API 调用存储层时，文件仍可能保存 STDIO 环境变量键值；
- 文件不存在视为空配置；JSON 损坏时启动只记警告、不中断，而管理接口写入会直接报错且**不覆盖**损坏文件；
- 默认配置文件路径 `backend/data/mcp_servers.json` 及其 `.tmp.*` 临时文件、`.lock` 锁文件已加入 `.gitignore`；使用 `MCP_SERVERS_FILE` 指定自定义路径时，需要根据实际部署位置配置相应的 Git 忽略规则（自定义路径**不会**被自动忽略）。

### Skill 目录与 Git 忽略

`backend/data/skills/` 同时存放**项目自带示例**（`document-ingest`、`rag-evaluation`）
和管理员运行时上传的 Skill（`<skills>/<name>/SKILL.md`），所以不能整目录忽略。
`.gitignore` 的规则是"忽略所有 Skill 子目录 + 显式放行仓库里的示例"：

```gitignore
backend/data/skills/*/
!backend/data/skills/document-ingest/
!backend/data/skills/rag-evaluation/
```

新增自带示例时必须补一行 `!`，否则示例不会被提交；反过来，管理员上传的内容默认不会进仓库。

---

## 12. 测试

完整命令与最近一次回归结果见 [`docs/development/testing.md`](docs/development/testing.md)。要点：

**后端**

```bash
cd backend

# 单元测试（默认不跑集成；个别用例连接隔离测试库）
python -m pytest tests/unit -o addopts= -q

# 集成测试（需要真实 MySQL 隔离测试库）
python -m pytest tests/integration -m integration -o addopts= -q
```

- `-o addopts=` 是必须的：`pytest.ini` 里默认写了 `-m "not integration" -q`，覆盖它才能显式指定标记。
- 破坏性/一致性专项（账号永久删除、并发、collation、RAG-01 删除、账号删除一致性）
  需要显式环境开关（`ADMIN_DELETION_TEST=1` 等 5 个），否则对应用例 skip，见 testing.md。
- 部分 MCP HTTP 测试会起本地 HTTP 服务，机器负载高时可能超时，重跑即可。
- 最近一次全量回归（2026-12-10）：单元 1869 passed / 0 failed；集成 59 collected / 57 passed / 2 skipped。

**前端**

```bash
cd frontend
node tests/extensions.check.mjs    # 扩展模块纯逻辑断言
node tests/confirm.check.mjs       # 确认卡片纯逻辑断言
# 其余 6 个断言脚本（admin / apiOrigin / authSync / confirmLifecycle /
#   documentDeletion / reindexBusy）同样用 node 直跑，见 testing.md
npm run build                      # 构建校验
```

> 前端没有组件测试框架，UI 行为靠构建校验 + 纯逻辑断言 + 手工浏览器验收（自动化 E2E 未建立）。

**外部测试资源**：仓库**不附带**多页 PDF 样本（`rag-architecture.pdf`，版权来源未确认）
与真实 Gold/快照数据集。需要这些资源的测试与评测通过环境变量
`AI_PROJECT_AUDIT_DATA=<外部数据目录>` 指定目录：
未配置 → 相关用例 **SKIP**（带明确原因，不计入通过数量）；已配置但文件缺失或非法 → **FAIL**。
详见 [`docs/development/testing.md`](docs/development/testing.md) §3。

---

## 13. 外部服务依赖

| 服务 | 类型 | 影响范围 | 说明 |
| --- | --- | --- | --- |
| MySQL 8 | 必需 | 全部 | 不配则**启动失败**（连接池 + checkpointer 初始化） |
| DeepSeek API | 必需 | 问答 | 不配则所有对话接口失败 |
| 硅基流动 Embedding | 必需 | 入库 + 检索 | 不配则文档无法索引，检索报错 |
| 硅基流动 Rerank | 强烈建议 | 检索质量 + 拒答 | 关闭后仍可检索，但拒答判断退化 |
| Milvus Lite | 必需（随包安装） | 检索 | 本地文件，无需单独部署 |
| Redis | 可选 | 并发协调 | 未配置时自动降级，不影响功能正确性 |
| MCP Server | 可选 | 工具调用 | 不配置时主应用正常运行，只是没有 MCP 工具 |
| MinIO | **未使用** | — | 本项目不依赖对象存储 |

关于降级行为（以代码为准，非推测）：

- **Redis 不可用**：`init_redis` 返回 `None`，启动不受影响，执行资格仍由 MySQL CAS 决定；
- **MCP Server 连不上**：`registry.get()` 返回 `None`，本轮降级为"没有 MCP 工具"，下次请求重试；
- **检索抛异常**：`retrieve_node` 捕获后转 `route=refuse`，返回固定拒答话术，不会 500；
- **Embedding Key 缺失**：入库阶段失败（`documents.status=failed`），检索阶段抛异常走上一条拒答路径。

---

## 14. 当前限制

**功能层面**

1. **EvidenceGate 的 Enforce 模式默认关闭，且不建议开启**。在真实语料上实测误拒率 74.4%，
   目前只以 Shadow 模式记录判定结果，不参与路由。
2. **MCP HTTP 传输未与第三方 MCP Server 联调**，只在本地自建 HTTP 服务上验证过。
3. **MCP HTTP 的 SSRF 防护已实现，但不是沙箱**：会拦截私网 / 云元数据地址、拒绝带 userinfo 的 URL、
   不跟随重定向，并对域名做 DNS 解析校验（解析到私网即拒绝），实际连接绑定到已校验的 IP。
   本地开发要访问私有地址必须写精确白名单 `MCP_ALLOWED_PRIVATE_TARGETS`（`scheme://host:port`，
   已移除无边界的 `MCP_ALLOW_PRIVATE_URLS` 开关）；元数据地址永不放行。
   仍未做的是出站网络隔离与代理策略。
4. **通过管理接口新增 STDIO Server 需要运维预登记命令前缀**（`MCP_STDIO_ALLOWED_COMMANDS`），
   默认空白名单 = 一律拒绝。白名单只是准入，不是沙箱：放行的命令仍以服务进程权限运行。
   `MCP_SERVERS_JSON` 属于部署期配置，不受该白名单限制。
5. **工具外部副作用不保证 exactly-once（AGT-02 的 at-least-once 窗口）**。数据库层用 CAS 保证
   "一次请求只结算一次"，但 MCP 协议没有幂等键：
   - 副作用已执行、checkpoint 未提交的窗口内崩溃 → 同一 request_id 恢复时可能**重复一次副作用**；
   - 不同 request_id 遇到陈旧占用 → 冻结为 `recovery_required`，**不自动重试**（至少不重复、可能不完成）；
   - 会话失效（tools/call 收到 404）不会重放，需管理员在 MCP 管理页重新连接。
6. **用户确认的异常场景未在浏览器验证**：409 冲突、确认超时、断网、切换会话只有单元测试覆盖。
7. **刷新页面后待确认卡片不恢复**：没有"查询待确认任务"的接口，会话会保持
   `awaiting_confirmation` 直到超时（默认 300 秒）。
8. **前端无组件级自动化测试**，只有纯逻辑断言脚本。
9. **MCP HTTP 总时限默认 120 秒**：单个工具超过 2 分钟会被中止（可用
   `MCP_HTTP_SSE_TOTAL_TIMEOUT` 调整，范围 1~3600）。它约束的是整次请求，
   不是单次读取，所以 keep-alive 救不了挂死的 Server。
10. **ConfigStore 的 POSIX flock 分支未在真实 Linux 上验证**（只在 Windows 上跑过多进程测试）。
11. **真实 MySQL 空闲超时场景未验证（DEL-06）**：单实例锁的断线重连重抢只有状态机级测试，
    真实 `wait_timeout` 回收为 NOT_RUN。
12. **真实网关 SSE idle timeout 未验证（AGT-05）**：心跳默认 15s，必须小于部署网关的 idle timeout；
    仓库内 `frontend/nginx.conf` 为 `proxy_read_timeout 300s`，生产网关需自行核对。
13. **浏览器自动化 E2E 未执行**：确认卡片 409/断网/超时、多标签页同步等仅纯逻辑断言覆盖。
14. **Milvus / LLM / Embedding / Rerank / MCP 真实服务联调未完成**：向量库为内嵌 Milvus Lite，
    模型服务未用真实 Key 端到端验证，MCP 仅本地自建 Server/子进程验证。
15. **真实 Redis 未联调**：默认关闭；内存降级计数重启清零（生产建议启用 Redis）。

**工程层面**

11. **生产可用性未验证**：所有验证都在开发环境（单机、单进程）完成，没有压测、没有多副本、
   没有 CI/CD。
12. 部分 MCP HTTP 测试在高负载下会偶发超时（资源竞争，非逻辑错误）。

---

## 15. 后续计划

- 补齐前端组件测试（当前只有纯逻辑断言）；
- 与第三方 MCP Server 联调（当前只用本地自建服务验证）；
- 重做 EvidenceGate 的阈值标定（当前误拒率不可接受，Enforce 保持关闭）；
- 增加"查询待确认任务"接口，支持刷新后恢复确认卡片；
- 引入 CI（lint + 测试 + 构建），把当前的本地验证固化下来。

---

## 16. Docker 部署

仓库提供完整的 Compose 编排：`docker-compose.yml` + `backend/Dockerfile` +
`frontend/Dockerfile` + `frontend/nginx.conf`。完整说明见
[`docs/Docker部署说明.md`](docs/Docker部署说明.md)，这里只给最短路径：

```bash
# 1. 在项目根目录准备环境变量（示例文件只含占位值）
cp .env.docker.example .env.docker
# 编辑 .env.docker，至少填写：DB_PASSWORD / JWT_SECRET /
#   LLM_API_KEY / EMBEDDING_API_KEY / RERANK_API_KEY

# 2. 构建并启动（MySQL → 一次性迁移 → 后端 → Nginx 前端）
docker compose --env-file .env.docker up -d --build

# 3. 访问
# http://127.0.0.1:${FRONTEND_PORT:-8000}
```

编排要点（均以 `docker-compose.yml` 实际内容为准）：

- 服务：`mysql` / `migrate`（一次性 `alembic upgrade head`）/ `backend` / `frontend`；
- MySQL 与后端**不向宿主机暴露端口**，只有 `frontend`（Nginx）对外；
- 六个命名卷：`mysql_data` / `milvus_data` / `uploads_data` / `evidence_data` /
  `skills_data` / `mcp_data`；Milvus Lite 内嵌在 backend 进程里，没有独立 milvus 容器；
- Redis 默认关闭（`REDIS_ENABLED=false`），Compose 里不启动 redis 服务；
- **backend 必须是单副本**：永久删除依赖进程内的 `write_gate` / `deletion_fence`
  注册表，应用启动时用 MySQL 命名锁保证只有一个实例能执行永久删除；
  不要使用 `--scale backend=2`；
- SSE 已配置 `proxy_buffering off` / `proxy_request_buffering off`；
- 迁移只需要数据库连接信息，不需要任何 LLM / Embedding / Reranker Key
  （见 `backend/app/db/migration_config.py`）。

> ⚠️ 本节的编排文件真实存在于仓库中；容器构建曾在 2026-12-08 实测并修复依赖缺失问题，
> 但**本轮未在干净机器上重新执行 `docker compose up --build` 做端到端验证**（`UNVERIFIED`），
> 部署前请自行验证。部署检查清单见 [`docs/security/known-limitations.md`](docs/security/known-limitations.md)。

---

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [`docs/architecture/system-overview.md`](docs/architecture/system-overview.md) | 系统总览、组件关系、安全机制一览（与代码同步） |
| [`docs/architecture/backend-architecture.md`](docs/architecture/backend-architecture.md) | 后端分层、路由、关键状态机、SSE 协议（与代码同步） |
| [`docs/architecture/frontend-architecture.md`](docs/architecture/frontend-architecture.md) | 前端模块、请求生命周期、多标签页同步（与代码同步） |
| [`docs/development/setup.md`](docs/development/setup.md) | 安装与启动（本地 + Docker） |
| [`docs/development/configuration.md`](docs/development/configuration.md) | 环境变量完整清单 |
| [`docs/development/database.md`](docs/development/database.md) | 数据库、迁移链与注意事项 |
| [`docs/development/testing.md`](docs/development/testing.md) | 测试命令与最近回归结果 |
| [`docs/security/security-overview.md`](docs/security/security-overview.md) | 全部安全修复机制与验证状态 |
| [`docs/security/known-limitations.md`](docs/security/known-limitations.md) | 已知限制与 NOT_RUN 清单 |
| [`docs/deployment/deployment-guide.md`](docs/deployment/deployment-guide.md) | 部署指南与检查清单 |
| [`docs/Docker部署说明.md`](docs/Docker部署说明.md) | Docker Compose 详细部署与运维 |
| [`backend/docs/后端架构说明.md`](backend/docs/后端架构说明.md) | 分层、数据流、关键设计决策与踩坑记录（**历史文档**，截止 2026-12-09） |
| [`backend/docs/开发进度与验收记录.md`](backend/docs/开发进度与验收记录.md) | 每个任务做了什么、怎么验证的、遗留什么（**历史文档**，截止 2026-12-09） |
| [`backend/docs/API接口规范.md`](backend/docs/API接口规范.md) | 全部接口的请求 / 响应契约（**历史文档**，2026-12-08 基线 + 状态注记） |
| [`backend/docs/MCP与Skill扩展说明.md`](backend/docs/MCP与Skill扩展说明.md) | MCP / Skill 的设计与安全边界（**历史文档**） |
| [`backend/README.md`](backend/README.md) | 后端局部说明 |
| [`frontend/README.md`](frontend/README.md) | 前端局部说明 |

---

## 许可

暂未选择开源许可证。在明确许可前，默认保留所有权利。
