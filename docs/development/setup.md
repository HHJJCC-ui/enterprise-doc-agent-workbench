# 开发环境搭建与运行

> 命令均以「仓库根目录」为起点；本项目**不依赖任何机器特定路径**。
> 本文命令在 Windows PowerShell 与 Linux/macOS（bash）下列出差异。

## 1. 环境要求

| 项 | 要求 |
|---|---|
| Python | 3.12（开发时实测 3.12.10） |
| Node.js / npm | 20+ / 10+（开发时实测 22.23.4 / 10.9.9） |
| MySQL | 8.x（本地 `127.0.0.1:3306` 或任意可达实例） |
| Redis | 可选（5.0+；不配置时自动降级为纯 MySQL 协调） |
| Milvus | 不需要单独部署：Milvus Lite 随 Python 包内嵌（本地目录锁，单进程独占） |

## 2. 后端

### 2.1 安装

```bash
cd backend

# 创建虚拟环境（Windows）
python -m venv ../.venv
../.venv/Scripts/activate
# Linux / macOS
# python3 -m venv ../.venv && source ../.venv/bin/activate

# 安装运行依赖（运行服务必需）
pip install -r requirements.txt

# 安装测试依赖（跑测试才需要）
pip install -r requirements-dev.txt
```

> Windows 用户注意：`milvus-lite` 必须显式安装（pymilvus 与 langchain-milvus
> 的依赖声明都排除了 win32）；`jieba` 只有 sdist，pip 安装需要联网构建。

### 2.2 配置

```bash
# PowerShell
Copy-Item .env.example .env
# bash
cp .env.example .env
```

编辑 `backend/.env`，至少填写：`DB_PASSWORD`、`JWT_SECRET`、`LLM_API_KEY`、
`EMBEDDING_API_KEY`、`RERANK_API_KEY`（生成 JWT_SECRET：
`python -c "import secrets; print(secrets.token_urlsafe(32))"`）。
完整变量说明见 [configuration.md](configuration.md)。

### 2.3 数据库与迁移

```sql
-- 用 MySQL 客户端创建数据库（utf8mb4_0900_ai_ci 与 checkpoint 表要求一致）
CREATE DATABASE ai_project DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

```bash
cd backend
python -m alembic upgrade head    # 建表并迁移到最新（head = 9d4e2f7a1c63）
python -m alembic current         # 查看当前版本
python -m alembic check           # 核对模型与库结构一致
```

> `alembic` 必须在 `backend/` 目录下执行（`alembic.ini` 按当前工作目录查找）。
> 4 张 LangGraph checkpoint 表不由 Alembic 管理：应用启动时由
> `AIOMySQLSaver.setup()` 幂等创建。

### 2.4 初始管理员

```bash
cd backend
python -m scripts.bootstrap_admin --user-id <users.id>
# 一次性迁移旧的 MCP_ADMIN_USER_IDS 环境变量：
python -m scripts.bootstrap_admin --from-env
```

管理员身份唯一来源是数据库 `users.is_admin`；后续可在「管理中心」页面授予/撤销。

### 2.5 启动

```bash
cd backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- Swagger UI：http://127.0.0.1:8000/docs
- 健康检查：`GET /health`（静态 ok）、`GET /health/live`（进程存活）、
  `GET /health/ready`（MySQL 连通才 200；Redis / Milvus 如实报告）

> 启动会依次：探测 MySQL（`DB_RETRY_*` 重试）→ 同步删除中文档隔离 → checkpoint
> 表初始化 → 获取单实例锁（`deletion:single_instance:<db>`，拿不到直接拒绝启动）
> → 登记 MCP Server。Milvus 首次写入时自动创建集合，无需手动初始化。

## 3. 前端

```bash
cd frontend
npm install

npm run dev          # 开发服务器 http://localhost:5173（Vite 代理转发到 127.0.0.1:8000）
npm run dev:mock     # 本地 Mock 预览模式（MCP/Skill 演示数据 + 横幅；仅 UI 开发用）
npm run build        # 生产构建 → dist/
npm run preview      # 预览构建产物
```

- 后端地址默认同源（开发走 Vite 代理，生产走 Nginx 反向代理）；
  跨域部署需设置 `VITE_API_BASE`（自动进入可信白名单），见 [configuration.md](configuration.md)。
- 不要直接打开 `file://`（ES Module 受 CORS 限制，必须经 HTTP 访问）。

## 4. Docker（可选，完整说明见 ../Docker部署说明.md）

```bash
cp .env.docker.example .env.docker     # 填写 DB_PASSWORD / JWT_SECRET / 三把 API Key
docker compose --env-file .env.docker up -d --build
# 访问 http://127.0.0.1:8000（FRONTEND_PORT 可改）
```

- 4 个服务：mysql → migrate（一次性迁移）→ backend → frontend(Nginx)；
- MySQL 与后端不向宿主机暴露端口；Milvus Lite 内嵌于 backend；Redis 默认不启动；
- **backend 必须单副本**（进程内 fence/gate + 内嵌 Milvus 都要求单实例）。

## 5. 常见问题

| 现象 | 处理 |
|---|---|
| 启动报「缺少 DB_PASSWORD / JWT_SECRET / API Key」 | 必填项缺失，按 §2.2 补齐（`extra="forbid"` 会直接指出拼错的变量名） |
| 迁移报 503「迁移未就绪」 | 库未执行 `alembic upgrade head`（head=9d4e2f7a1c63） |
| 第二个进程打开 Milvus 报 `DataDirLockedError` | Milvus Lite 目录单进程独占；停掉另一个进程 |
| 检索/问答报拒答 | 属正常拒答路径；查 `/health/ready` 确认依赖状态 |
| Windows 下 curl 本地接口返回假 502 | 本机 http_proxy 干扰，加 `--noproxy '*'` |
