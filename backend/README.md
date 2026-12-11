# AI Project · 后端

企业文档智能问答 + Agent 工作台的后端服务。

技术栈：**FastAPI + SQLAlchemy(async) + MySQL + LangChain + LangGraph + RAG + Milvus Lite**

> 本文件只保留**环境、启动方式、配置、脚本、目录概览**这类「上手就要用」的信息。
> 接口契约、架构细节、验收记录：
> - 与代码同步的文档在 [`../docs/`](../docs/)（architecture / development / security / deployment）；
> - 历史文档在 [`docs/`](docs/)（API接口规范 / 后端架构说明 / 开发进度与验收记录 / MCP与Skill扩展说明）。
> 本文件不重复维护 API 清单。

---

## 一、环境要求

| 项 | 值 |
| --- | --- |
| Python | **3.12**（建议项目级虚拟环境，如仓库根目录的 `.venv`） |
| 数据库 | MySQL 8（默认 `127.0.0.1:3306`，库名 `ai_project`，`utf8mb4_0900_ai_ci`） |
| 向量库 | Milvus Lite（本地 `.db` 目录，**无需单独部署**，单进程独占） |
| Redis | 可选（5.0+；不配置自动降级为纯 MySQL 协调） |
| 后端端口 | `8000` |

> 依赖版本以 `requirements.txt` 为准（按真实安装版本固定，只列直接依赖）。

## 二、快速开始

```powershell
# 1. 进入后端目录
cd backend

# 2. 创建并激活虚拟环境（Windows 示例；Linux/macOS 用 bin/activate）
python -m venv ../.venv
../.venv/Scripts/activate

# 3. 安装依赖
pip install -r requirements.txt
pip install -r requirements-dev.txt   # 跑测试才需要

# 4. 配置环境变量
Copy-Item .env.example .env           # bash: cp .env.example .env
# 编辑 .env：至少填写 DB_PASSWORD / JWT_SECRET / LLM_API_KEY /
#   EMBEDDING_API_KEY / RERANK_API_KEY

# 5. 建表（head = 9d4e2f7a1c63）
python -m alembic upgrade head

# 6. 启动
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

访问 `http://127.0.0.1:8000/docs`（Swagger UI）/ `/redoc`（ReDoc）。

> 完整说明（含数据库创建 SQL、初始管理员、Docker）见
> [`../docs/development/setup.md`](../docs/development/setup.md)。

### 数据库迁移

```powershell
cd backend
python -m alembic current              # 当前版本
python -m alembic upgrade head         # 升级到最新
python -m alembic downgrade -1         # 回退一步（改迁移务必做往返测试）
python -m alembic check                # 模型与库结构一致性
```

> `alembic` 命令必须在 `backend/` 目录下执行（`alembic.ini` 按当前工作目录查找）。
> 迁移 head 为 `9d4e2f7a1c63`（documents 删除状态机）；`user_deletions` 表由
> `f3c8a91d6e24` 创建，未就绪时管理员「永久删除」返回 503 而非 500。
> 4 张 checkpoint 表由启动时 `AIOMySQLSaver.setup()` 幂等创建，不在 Alembic 范围。

### 初始管理员

```text
cd backend
python -m scripts.bootstrap_admin --user-id <users.id>
# 一次性迁移旧的 MCP_ADMIN_USER_IDS：
python -m scripts.bootstrap_admin --from-env
```

管理员身份唯一来源是数据库 `users.is_admin`；后续在「管理中心」页面授予/撤销。

## 三、目录结构

```text
backend/
├── app/
│   ├── main.py                  FastAPI 入口：lifespan、中间件、路由挂载
│   ├── api/
│   │   ├── dependencies.py      Depends 注入（仓储/服务/当前用户/管理员）
│   │   ├── error_handlers.py    422 脱敏与 LLM 异常映射
│   │   ├── request_id.py        X-Request-ID 中间件
│   │   └── routes/              health / auth / documents / chat / rag / stream /
│   │                            conversations / agent / skills / mcp / admin
│   ├── agent/                   LangGraph 图、节点、工具、SSE 输出、确认暂停
│   ├── rag/                     加载、切块、向量库、混合检索、重排、证据闸门、
│   │                            检索隔离（RAG-01/02/03 主体）
│   ├── mcp/                     MCP 运行时：client / registry / 双传输 / SSRF /
│   │                            安全策略（MCP-01/02/03 主体）
│   ├── extensions/              纯逻辑层（不依赖任何框架）
│   ├── services/                业务编排：文档/会话/幂等/账号与文档删除/权限/
│   │                            单实例锁/写入许可
│   ├── repositories/            数据访问（CAS 条件更新全在这里）
│   ├── models/                  User / Document / Conversation / AgentRequest /
│   │                            ThreadExecution / UserDeletion
│   ├── schemas/                 各路由出入参
│   ├── core/                    config / llm / embeddings / rerank / security /
│   │                            security_headers / login_rate_limit /
│   │                            redis_coordinator / storage / files
│   ├── judge/ eval/             评估打分与评测指标
│   └── skill_loader.py          Skill 发现与解析
├── alembic/                     迁移环境与 versions/（12 个迁移）
├── data/
│   ├── sample/                  测试样本 7 份（4 MD + TXT/HTML/DOCX 各 1）
│   │                            （多页 PDF 样本 rag-architecture.pdf 版权来源未确认，
│   │                              不随公开仓库发布；见根 .gitignore 与 §五 scripts.check_split）
│   ├── eval/                    评测集 JSON
│   ├── skills/                  内置技能（document-ingest / rag-evaluation，运行时资源）
│   ├── uploads/                 ⚙️ 运行时生成（.gitignore）
│   └── milvus/                  ⚙️ 运行时生成（Milvus Lite 目录，.gitignore）
├── docs/                        历史技术文档（API/架构/进度/MCP-Skill）
├── scripts/                     初始化与验证脚本（见 §五）
├── tests/                       unit（124 文件）/ integration（12 文件）/ support
├── .env.example                 环境变量示例（仅占位值；真实 .env 不入库）
├── alembic.ini / pytest.ini
├── Dockerfile                   镜像（Build Context = 项目根目录）
├── requirements.txt / requirements-dev.txt
└── README.md                    本文件
```

## 四、配置说明

配置唯一入口 `app/core/config.py` 的 `Settings`，来源 `backend/.env`：

- 分组嵌套：`settings.llm.*` / `settings.db.*` / `settings.jwt.*` 等（共 17 组）；
- `SecretStr`：密钥打印自动打码；
- `extra="forbid"`：环境变量拼错**启动即报错**；
- 分组规则：`LLM_API_KEY` → `llm` 组 + `api_key` 字段（`env_nested_max_split=1`）。

完整变量表（含默认值与敏感标记）见 [`../docs/development/configuration.md`](../docs/development/configuration.md)。

**必填项**（缺失启动失败）：`DB_PASSWORD`、`JWT_SECRET`、`LLM_API_KEY`、
`EMBEDDING_API_KEY`、`RERANK_API_KEY`（即使 `RERANK_ENABLED=false` 也必填）。

**进程级环境变量**（`os.getenv` 读取，写进 `backend/.env` 无效）：

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `MCP_SERVERS_JSON` | 运维配置的 MCP Server（JSON 数组，可携带信任策略） | 空 |
| `MCP_SERVERS_FILE` | 管理页写入的动态配置路径 | `DATA_ROOT/mcp_servers.json` |
| `MCP_STDIO_ALLOWED_COMMANDS` | STDIO 命令完整 argv 前缀白名单 | 空（拒绝所有 STDIO） |
| `MCP_STDIO_PASSTHROUGH_ENV` | 允许传给子进程的父进程变量名 | 空 |
| `MCP_ALLOWED_PRIVATE_TARGETS` | 精确放行的私有目标（`scheme://host:port`） | 空 |
| `MCP_DNS_TIMEOUT_SECONDS` | DNS 解析超时 | `3.0` |
| `MCP_HTTP_SSE_TOTAL_TIMEOUT` | HTTP MCP 整次请求总时限 | `120` 秒 |
| `SKILL_ROOT` | Skill 根目录 | `DATA_ROOT/skills` |
| `EVIDENCE_GATE_SHADOW_ENABLED` | Shadow 观测日志开关 | `1` |
| `EVIDENCE_SNAPSHOT_DIR` | 证据快照目录 | `DATA_ROOT/evidence_snapshots` |

**运行时数据与 Git**：`backend/data/mcp_servers.json`（及 `.tmp.*`/`.lock`）、
`data/milvus/`、`data/uploads/`、`data/evidence_snapshots/`、`logs/`、`*.log` 均已忽略；
`data/skills/` 只放行两个内置示例子目录，管理员上传内容默认不入库。

## 五、脚本

所有脚本必须在 `backend/` 目录下以 `python -m scripts.<脚本名>` 运行：

| 脚本 | 用途 | 调用外部服务 |
| --- | --- | --- |
| `scripts.init_db` | 按 ORM 建表（**已被 Alembic 取代，不建议使用**） | 是（MySQL） |
| `scripts.bootstrap_admin` | 指定/迁移初始管理员 | 是（MySQL） |
| `scripts.check_llm` | ChatOpenAI 连通与流式 | 是（DeepSeek） |
| `scripts.check_prompt` | 模板填充与链 | 是（DeepSeek） |
| `scripts.check_parser` | Output Parser 校验 | 是（DeepSeek） |
| `scripts.check_repository` | Repository 分层与依赖方向 | 是（MySQL） |
| `scripts.check_split` | 文档加载/清洗/切块。第 7 项 PDF 专项检查需要多页 PDF：公开发布内容不含 `rag-architecture.pdf`，缺失时该项标记 **SKIP**（不计入通过数量，跳过不代表验证成功）；可用 `--pdf <路径>` 指定自有合法使用权的 PDF 执行 | 否 |
| `scripts.run_eval` / `run_judge` / `run_judge_once` / `collect_gold_snapshots` | 检索评估与打分。`run_eval` 中依赖多页 PDF 样本（`rag-architecture.pdf`，**不随公开仓库发布**）的用例需通过环境变量 `AI_PROJECT_AUDIT_DATA` 提供外部文件：未配置 → 这些用例 SKIP（不计入指标）；已配置但缺失/非法 → FAIL。详见 `docs/development/testing.md` §3 | 视配置（LLM） |
| `scripts._probe_auth_service` / `_probe_auth_route` | 认证层临时探测脚本（历史调试用；**会写库，不随公开仓库发布**，见根 `.gitignore`） | 否 |
| `scripts._probe_auth_schema` | 认证 Schema 只读探测（不连数据库、不写文件、无网络副作用；随仓库公开） | 否 |

## 六、环境适配注意（实测）

- **DeepSeek** 是推理模型：`output_tokens` 含推理 token；Tool Calling 支持
  `tool_choice="auto"/"none"`，不支持 `"required"`/强制指定函数；
  Structured Output 只有 `method="json_mode"` 可用。
- **硅基流动** `base_url` 需要 `/v1` 后缀；DeepSeek 不需要。
- **Milvus Lite**：Windows 必须显式安装 `milvus-lite`；`.db` 目录**单进程独占**
  （服务运行时不可用脚本直开）；客户端必须复用（lru_cache），否则累积 gRPC
  通道约 2 分钟后全部请求 500。
- **集合默认 `doc_chunks_v3`**；历史集合 `doc_chunks` / `doc_chunks_v2` 保留只读。
- **写入必须走 metadata 白名单 + 身份强制注入**（`add_documents(document_id=..., user_id=...)`）。
- **Rerank**：`return_documents=False` 时 `document` 字段为 null（只检查键会误判）；
  空 documents 会被 400；`RERANK_API_KEY` 必须是纯 ASCII。
- 本机 shell 的 `http_proxy` 会让本地 curl 返回假 502，调试加 `--noproxy '*'`。

## 七、相关文档

| 文档 | 位置 | 内容 |
| --- | --- | --- |
| 系统总览 / 后端架构 / 前端架构 | `../docs/architecture/` | 与代码同步 |
| 安装运行 / 配置 / 数据库 / 测试 | `../docs/development/` | 与代码同步 |
| 安全机制 / 已知限制 | `../docs/security/` | 与代码同步 |
| API 接口规范 | `docs/API接口规范.md` | 历史文档（2026-12-08 基线 + 状态注记） |
| 后端架构说明 | `docs/后端架构说明.md` | 历史文档（截止 2026-12-09） |
| 开发进度与验收记录 | `docs/开发进度与验收记录.md` | 历史文档（截止 2026-12-09） |
| MCP/Skill 扩展说明 | `docs/MCP与Skill扩展说明.md` | 历史文档 |

**接口定义以代码为准**；历史文档与代码冲突时以代码为准。
