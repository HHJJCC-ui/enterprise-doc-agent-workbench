# 配置说明（环境变量完整清单）

> 唯一事实来源：`backend/app/core/config.py` 的 `Settings`（分组嵌套，
> `env_nested_delimiter="_"`，`extra="forbid"` —— 拼错的变量名会**启动即报错**）。
> 示例文件：`backend/.env.example`（本地）、`.env.docker.example`（Docker）。
> 本文不包含任何真实密钥；所有示例值均为占位文本。

## 1. 读取规则

1. `.env` 固定位于 `backend/.env`（按代码位置解析，与启动目录无关）。
2. 环境变量**不区分大小写**；空字符串视为未配置（取字段默认值）。
3. 密钥字段使用 `SecretStr`，日志/打印自动打码。
4. 下表「进程级」变量由 `os.getenv` 直接读取，**写进 `backend/.env` 不会生效**，
   必须设置为真正的进程环境变量（或使用默认值）。

## 2. 完整变量表

### 数据库（DB_）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| DB_HOST | 是 | 127.0.0.1 | MySQL 主机 | 否 |
| DB_PORT | 否 | 3306 | 端口 | 否 |
| DB_USERNAME | 是 | root | 用户名（Docker 内不得为 root） | 否 |
| DB_PASSWORD | 是 | 无 | 密码 | **是** |
| DB_DATABASE | 否 | ai_project | 库名 | 否 |
| DB_CHARSET | 否 | utf8mb4 | 字符集 | 否 |
| DB_ECHO | 否 | false | SQL 日志（排查用） | 否 |
| DB_RETRY_ATTEMPTS | 否 | 5 | 启动连接重试次数（1~30） | 否 |
| DB_RETRY_INITIAL_DELAY | 否 | 0.5 | 重试初始间隔（秒） | 否 |
| DB_RETRY_MAX_DELAY | 否 | 8 | 重试最大间隔（秒） | 否 |
| DB_RETRY_TOTAL_TIMEOUT | 否 | 30 | 重试总时长上限（秒） | 否 |

### 认证（JWT_）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| JWT_SECRET | 是 | 无 | 签名密钥（缺失启动失败） | **是** |
| JWT_ALGORITHM | 否 | HS256 | 算法 | 否 |
| JWT_EXPIRE_MINUTES | 否 | 1440 | 有效期（24h） | 否 |

### LLM（LLM_，DeepSeek）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| LLM_PROVIDER | 否 | deepseek | 服务商 | 否 |
| LLM_API_KEY | 是 | 无 | API Key | **是** |
| LLM_BASE_URL | 否 | https://api.deepseek.com | 基础地址 | 否 |
| LLM_MODEL | 否 | deepseek-flash | 模型 | 否 |
| LLM_TEMPERATURE | 否 | 0.7 | 温度 | 否 |
| LLM_TIMEOUT | 否 | 60 | 超时（秒） | 否 |
| LLM_MAX_RETRIES | 否 | 2 | 重试次数 | 否 |

### Embedding（EMBEDDING_，硅基流动）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| EMBEDDING_PROVIDER | 否 | siliconflow | 服务商 | 否 |
| EMBEDDING_API_KEY | 是 | 无 | API Key | **是** |
| EMBEDDING_BASE_URL | 否 | https://api.siliconflow.cn/v1 | 基础地址（需 /v1） | 否 |
| EMBEDDING_MODEL | 否 | BAAI/bge-m3 | 模型 | 否 |
| EMBEDDING_DIMENSION | 否 | 1024 | 向量维度 | 否 |
| EMBEDDING_BATCH_SIZE | 否 | 32 | 批量大小 | 否 |
| EMBEDDING_TIMEOUT | 否 | 60 | 超时（秒） | 否 |
| EMBEDDING_MAX_RETRIES | 否 | 2 | 重试次数 | 否 |

### Rerank（RERANK_，硅基流动）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| RERANK_PROVIDER | 否 | siliconflow | 服务商 | 否 |
| RERANK_API_KEY | **是**（即使 RERANK_ENABLED=false 也必填） | 无 | API Key | **是** |
| RERANK_BASE_URL | 否 | https://api.siliconflow.cn/v1 | 基础地址 | 否 |
| RERANK_MODEL | 否 | BAAI/bge-reranker-v2-m3 | 模型 | 否 |
| RERANK_ENABLED | 否 | true | 开关（关闭后退化为纯向量召回） | 否 |
| RERANK_CANDIDATE_K | 否 | 20 | 召回候选数（1~50） | 否 |
| RERANK_TIMEOUT | 否 | 30 | 超时（秒） | 否 |
| RERANK_MAX_RETRIES | 否 | 2 | 重试次数 | 否 |

### 向量库（VECTORSTORE_ / MILVUS_）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| VECTORSTORE_URI | 否 | ./data/milvus/langchain.db | Milvus Lite 路径（是目录） | 否 |
| VECTORSTORE_COLLECTION_NAME | 否 | doc_chunks_v3 | 集合名 | 否 |

### 数据目录与上传（DATA_ / UPLOAD_）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| DATA_ROOT | 否 | 空=backend/data | 运行时数据根目录 | 否 |
| UPLOAD_DIR | 否 | ./data/uploads | 上传目录 | 否 |
| UPLOAD_MAX_FILE_MIB | 否 | 20 | 单文件上限（MiB） | 否 |
| UPLOAD_MAX_CONTENT_BYTES | 否 | 1048576 | 解析后正文字节上限 | 否 |

### 检索开关

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| HYBRID_ENABLED | 否 | true | 混合检索（BM25+向量） | 否 |
| HYBRID_DENSE_K / HYBRID_SPARSE_K / HYBRID_RRF_K | 否 | 20 / 20 / 60 | 混合检索参数 | 否 |
| QUERY_REWRITE_ENABLED / QUERY_REWRITE_MAX_QUERIES | 否 | false / 2 | 查询改写（实测净收益 0，默认关） | 否 |
| MMR_ENABLED / MMR_POOL_K / MMR_LAMBDA_MULT | 否 | false / 50 / 0.5 | MMR 去冗余（实测无提升，默认关） | 否 |

### Redis（REDIS_，可选）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| REDIS_ENABLED | 否 | false | 启用协调层 | 否 |
| REDIS_URL | 否 | redis://127.0.0.1:6379/0 | 连接串（可含密码） | **是**（含密码时） |
| REDIS_WAIT_TIMEOUT_MS / REDIS_POLL_INTERVAL_MS / REDIS_TTL_SECONDS | 否 | 3000 / 200 / 120 | 协调参数 | 否 |

### EvidenceGate（EVIDENCE_GATE_）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| EVIDENCE_GATE_SHADOW_HMAC_KEY | 否 | 空 | Shadow 日志 HMAC 密钥；留空则 query_hash/user_id_hash 为 null | **是** |
| EVIDENCE_GATE_ENFORCE_RAG | 否 | false | 相关性/充分性裁决（实测误拒率 74.4%，不建议开） | 否 |
| EVIDENCE_GATE_ENFORCE_AGENT | 否 | false | Agent 链路真实拒答（证据不足，不建议开） | 否 |
| EVIDENCE_GATE_REFUSE_ON_PARTIAL | 否 | true | PARTIAL 是否拒答 | 否 |

### 登录限流（LOGIN_RATE_LIMIT_，AUTH-01）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| LOGIN_RATE_LIMIT_ENABLED | 否 | true | 开关 | 否 |
| LOGIN_RATE_LIMIT_WINDOW_SECONDS | 否 | 300 | 计数窗口 | 否 |
| LOGIN_RATE_LIMIT_USERNAME_MAX_FAILURES | 否 | 5 | 账号维度阈值 | 否 |
| LOGIN_RATE_LIMIT_USERNAME_COOLDOWN_SECONDS | 否 | 60 | 账号冷却 | 否 |
| LOGIN_RATE_LIMIT_IP_MAX_FAILURES | 否 | 20 | IP 维度阈值 | 否 |
| LOGIN_RATE_LIMIT_IP_COOLDOWN_SECONDS | 否 | 120 | IP 冷却 | 否 |
| LOGIN_RATE_LIMIT_TRUST_FORWARDED_FOR | 否 | false | 是否信任 X-Forwarded-For（默认不信任） | 否 |
| LOGIN_RATE_LIMIT_ALLOW_MEMORY_FALLBACK | 否 | true | Redis 不可用时进程内计数（重启清零） | 否 |

### CORS（CORS_，AUTH-02）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| CORS_ALLOW_ORIGINS | 否 | [] | 可信来源列表；**空 = 不允许任何跨域**；`*` 一律拒绝 | 否 |
| CORS_ALLOW_CREDENTIALS | 否 | false | 允许携带凭据 | 否 |
| CORS_ALLOW_METHODS / CORS_ALLOW_HEADERS / CORS_EXPOSE_HEADERS / CORS_MAX_AGE | 否 | 见 config.py | 方法/头/暴露头/预检缓存 | 否 |

### 安全响应头（SECURITY_HEADERS_，SEC-07）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| SECURITY_HEADERS_ENABLED | 否 | true | 开关 | 否 |
| SECURITY_HEADERS_HSTS_ENABLED / HSTS_MAX_AGE / HSTS_INCLUDE_SUBDOMAINS | 否 | true / 31536000 / false | HSTS（仅 HTTPS 请求发送） | 否 |
| SECURITY_HEADERS_TRUST_FORWARDED_PROTO | 否 | false | 是否信任 X-Forwarded-Proto（默认不信任） | 否 |
| SECURITY_HEADERS_CACHE_CONTROL | 否 | no-store | 缓存控制 | 否 |

### SSE（STREAM_，AGT-05）

| 变量名 | 必填 | 默认值 | 用途 | 敏感 |
|---|---|---|---|---|
| STREAM_HEARTBEAT_SECONDS | 否 | 15 | SSE 心跳间隔（秒）；**必须小于网关/代理 idle timeout** | 否 |

### 进程级变量（写进 .env 无效，须设真实环境变量）

| 变量名 | 默认 | 用途 |
|---|---|---|
| SKILL_ROOT | DATA_ROOT/skills | Skill 根目录 |
| MCP_SERVERS_JSON | 空 | 运维预配置的 MCP Server（JSON 数组） |
| MCP_SERVERS_FILE | DATA_ROOT/mcp_servers.json | 管理页动态配置路径 |
| MCP_STDIO_ALLOWED_COMMANDS | 空（拒绝所有 STDIO） | STDIO 命令白名单（完整 argv 前缀，绝对路径、非软链、不含 `..`） |
| MCP_STDIO_PASSTHROUGH_ENV | 空 | 允许传给子进程的父进程环境变量名 |
| MCP_ALLOWED_PRIVATE_TARGETS | 空 | 精确放行的私有目标（scheme://host:port） |
| MCP_DNS_TIMEOUT_SECONDS | 3.0 | DNS 解析超时（0.05~30） |
| MCP_HTTP_SSE_TOTAL_TIMEOUT | 120 | HTTP MCP 整次请求（含 SSE 流）总时限（1~3600） |
| MCP_TOKEN_*（MCP_ 前缀） | — | 远程 MCP 的 Bearer 令牌只能通过环境变量传入 |
| EVIDENCE_GATE_SHADOW_ENABLED | 1 | Shadow 观测日志开关 |
| EVIDENCE_SNAPSHOT_DIR | DATA_ROOT/evidence_snapshots | 证据快照目录 |
| JUDGE_LLM_API_KEY / JUDGE_LLM_BASE_URL / JUDGE_LLM_MODEL / JUDGE_LLM_TIMEOUT | 见脚本 | Judge/eval 脚本专用（不影响业务运行） |

### 前端构建期变量（VITE_）

| 变量名 | 默认 | 用途 |
|---|---|---|
| VITE_API_BASE | 空（相对路径/同源） | 后端地址；留空时只有页面自身 origin 可信（推荐） |
| VITE_API_TRUSTED_ORIGINS | 空 | 额外可信 origin（逗号分隔，构建期生效） |
| VITE_AGENT_EXTENSIONS_MOCK | false | MCP/Skill 演示数据开关；**生产必须 false** |

## 3. 不建议修改的默认值

- `HYBRID_ENABLED`、`QUERY_REWRITE_ENABLED`、`MMR_ENABLED`：均经冻结集实测后确定默认；
- `EVIDENCE_GATE_ENFORCE_*`：实测误拒率高，开启会拒绝有证据的正常问题；
- `CORS_ALLOW_ORIGINS`：生产必须显式填写，绝不使用 `*`。

## 4. Docker 场景差异

Docker 部署使用 `.env.docker`（见 `docs/Docker部署说明.md`）：
`DB_HOST=mysql`、`DB_USERNAME` 不得为 root、`DATA_ROOT=/app/backend/data`、
`MCP_SERVERS_FILE=/app/backend/data/mcp/mcp_servers.json`；其余变量同名同义。
