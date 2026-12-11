# Docker 部署说明

> **文档状态（2026-12-10）**：与当前 `docker-compose.yml` / 两个 Dockerfile / `frontend/nginx.conf`
> 同步更新（迁移 head、单实例锁恢复语义）。
> 部署检查清单与未验证事项见 [`security/known-limitations.md`](security/known-limitations.md) 与
> [`deployment/deployment-guide.md`](deployment/deployment-guide.md)。

> 项目：企业文档智能问答与 Agent 工作台
> 架构：frontend(Nginx) → backend(FastAPI 单副本) → mysql(MYSQL 8)；Milvus Lite 内嵌于 backend；Redis 默认关闭。

---

## 1. 环境要求

| 项 | 要求 |
|---|---|
| Docker Desktop / Docker Engine | 20.10+（实测 29.5.3，Linux 容器模式） |
| Docker Compose | v2+ 语法（实测 docker-compose v5.1.4 独立版；新版 Docker 用 `docker compose`） |
| 网络 | 拉取镜像与安装依赖需访问 Docker Hub / PyPI / npm；运行期需访问 DeepSeek 与硅基流动 API |
| 磁盘 | 镜像约 2~3 GB，建议预留 10 GB 以上 |
| 端口 | 默认对外仅暴露 `FRONTEND_PORT`（默认 8000）；MySQL 不向宿主机暴露 |

---

## 2. 首次部署

```bash
# 1. 获取项目
git clone <仓库地址> && cd ai-project

# 2. 创建部署环境文件
cp .env.docker.example .env.docker

# 3. 编辑 .env.docker，至少填写以下必填项：
#    DB_PASSWORD        MySQL 密码（root 与应用账号共用）
#    JWT_SECRET         python -c "import secrets; print(secrets.token_urlsafe(32))"
#    LLM_API_KEY        DeepSeek
#    EMBEDDING_API_KEY  硅基流动
#    RERANK_API_KEY     硅基流动
```

启动：

```bash
# 新版 Docker（Compose V2 插件）
docker compose --env-file .env.docker up -d --build

# 旧版独立 docker-compose
docker-compose --env-file .env.docker up -d --build
```

启动顺序由健康状态驱动，不是简单先后：

```text
mysql (healthy) → migrate(一次性 alembic upgrade head) → backend(healthy) → frontend
```

确认启动成功：

```bash
docker compose --env-file .env.docker ps      # 4 个服务，migrate 状态应为 exited (0)
curl http://127.0.0.1:8000/health/ready       # {"status":"ready",...,"checks":{"mysql":"ok",...}}
```

浏览器打开 `http://127.0.0.1:8000` → 注册账号 → 登录。

> Checkpoint 表无需手动初始化：backend 启动时由 lifespan 调用官方
> `AIOMySQLSaver.setup()` 幂等创建 4 张 checkpoint 表。

### 2.1 永久删除功能的迁移前置（必须确认）

管理员「永久删除」依赖 `user_deletions` 表（迁移 `f3c8a91d6e24`）。
部署前必须确认 `migrate` 服务成功执行到当前 head（`9d4e2f7a1c63`，文档删除状态机），
否则永久删除接口会返回：

```json
{"detail": "账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员"}
```

HTTP 状态码为 **503**（不是 500）。检查方式：

```bash
docker compose --env-file .env.docker logs migrate        # 应为 exited (0)
docker compose --env-file .env.docker exec mysql \
  mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -D ai_project \
  -e "SELECT version_num FROM alembic_version;"          # 应为 9d4e2f7a1c63
```

⚠️ 本地/生产已有数据库升级同样需要先备份，再执行
`alembic upgrade head`；本轮未对真实库执行任何迁移。

### 2.2 单 Worker / 单实例限制（永久删除）

永久删除的写入隔离（`deletion_fence` / `write_gate`）是**进程内**机制，
只保证单 Worker、单实例部署。当前 Dockerfile / compose 均为单实例、无 `--workers`。

- **Worker 参数**：`WEB_CONCURRENCY`、`UVICORN_WORKERS` 与 `--workers N` 会同时
  解析并取最大值；任一来源 >1 或非法值 → 永久删除接口 503。
- **多容器**：应用启动时用 MySQL 命名锁
  `deletion:single_instance:<db>`（`GET_LOCK`）选出唯一实例。
  第二个实例拿不到锁会**直接拒绝启动**（容器退出并重启），
  不会在"单实例假设"下继续服务；运行期间若锁连接丢失（MySQL 空闲超时 /
  重启），实例会按指数退避（1s 起、上限 30s）**重新连接并重新竞争锁**，
  未重新取得锁前该实例的所有写请求（非 GET/HEAD/OPTIONS）统一 503，
  删除接口同样 503；数据库恢复且重抢成功后自动恢复。
  因此误用 `docker compose --scale backend=2` 不会静默产生不安全的双写。
  未使用 `container_name` 固定名称，是因为同一 compose 文件被
  `-p ai-project-verify` 复用，固定名称会冲突。
  （注：真实 MySQL 空闲超时回收场景未在本机验证，见安全文档 NOT_RUN 清单。）
- **重启**：进程内 fence/gate 丢失后，停用用户仍由数据库 `is_active` 拦截
  （旧 JWT 401），未完成任务可通过永久删除接口安全重试。
- 跨进程的 DB 级写入许可仍未实现；多实例部署的其它写路径不在此保护范围内，
  因此仍建议保持单实例运行。

---

## 3. 日常管理

```bash
docker compose --env-file .env.docker ps                 # 服务状态与健康检查
docker compose --env-file .env.docker logs -f            # 跟随全部日志
docker compose --env-file .env.docker logs -f backend    # 只看后端
docker compose --env-file .env.docker restart backend    # 重启某个服务
docker compose --env-file .env.docker stop               # 停止全部容器（保留容器与数据）
docker compose --env-file .env.docker start              # 重新启动已停止的容器
docker compose --env-file .env.docker down               # 删除容器与网络，Volume 数据保留
docker compose --env-file .env.docker up -d --build      # 改代码后重建并更新
```

更新后端代码：

```bash
git pull
docker compose --env-file .env.docker up -d --build   # 重建镜像并滚动替换容器
```

⚠️ **危险命令，禁止作为日常停止方式：**

```bash
docker compose --env-file .env.docker down -v   # 会删除全部命名 Volume：
```

`-v` 会删除 mysql_data（业务数据 + 会话 checkpoint）、milvus_data（向量库）、
uploads_data（上传原件）、evidence_data、skills_data、mcp_data——
相当于清空整个系统的业务数据，只应在确认废弃环境时使用。

---

## 4. 备份与恢复

### MySQL（业务表 + checkpoint 表）

```bash
# 备份（容器运行中执行）
docker compose --env-file .env.docker exec mysql \
  sh -c 'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers ai_project' \
  > backup_$(date +%Y%m%d).sql

# 恢复（新环境先 up 起来再导入）
docker compose --env-file .env.docker exec -T mysql \
  sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" ai_project' < backup_20260101.sql
```

### Milvus Lite（向量数据）

Milvus Lite 是单进程嵌入式库，数据目录 `/app/backend/data/milvus`（Volume: `milvus_data`）。
**写入期间直接复制文件不可靠**，正确做法：

```bash
# 推荐方案 A：停止后端，冷备份
docker compose --env-file .env.docker stop backend
docker run --rm -v ai-project_milvus_data:/src -v "$PWD:/dst" alpine \
  tar czf /dst/milvus_backup_$(date +%Y%m%d).tgz -C /src .
docker compose --env-file .env.docker start backend

# 恢复：停止 backend → 清空该 Volume 内容 → 解包 → 重启
```

> Volume 实际名称带项目名前缀，用 `docker volume ls | grep ai-project` 确认。

### 上传文件

```bash
docker run --rm -v ai-project_uploads_data:/src -v "$PWD:/dst" alpine \
  tar czf /dst/uploads_backup_$(date +%Y%m%d).tgz -C /src .
# 恢复：反向解包到 uploads_data
```

### Evidence 快照 / MCP 配置 / Skills

- `evidence_data`（证据快照 JSONL）与 `mcp_data`（MCP 管理页配置）：按需同法打包。
- `skills_data`：首次挂载会从镜像内置技能初始化；运行期新增的 Skill 在 Volume 中，
  **重新 build 镜像不会更新已存在 Volume 里的 Skill**，需要更新内置技能时先备份/清空该 Volume。

---

## 5. 故障排查

| 现象 | 排查 |
|---|---|
| MySQL 无法启动 / 反复重启 | `docker compose logs mysql`；常见原因：Volume 中有旧数据但改了 `DB_PASSWORD`（root 密码不随 env 变更）→ 保持密码或清 Volume 重建 |
| 数据库连接失败 | 确认 `.env.docker` 的 `DB_USERNAME` 不是 `root`、`DB_HOST=mysql`（容器内禁止 localhost）；`docker compose logs backend` 看启动重试日志（默认 5 次 / 30 秒） |
| Alembic 迁移失败 | `docker compose logs migrate`；`migrate` 必须 exited(0) 后 backend 才启动 |
| Checkpoint 初始化失败 | `docker compose logs backend` 中搜 `checkpoint`；确认 MySQL 8 且 `utf8mb4_0900_ai_ci`（Compose 已配置） |
| Milvus Lite 无法打开 | 数据目录被多个进程占用（必须单副本）；`docker compose logs backend` 搜 `milvus` |
| 上传报权限错误 | Volume 目录属主异常：`docker compose exec backend ls -ld data/uploads`（应为 appuser 可写）；必要时重建 Volume |
| Nginx 502 | backend 未就绪或崩溃：`docker compose ps` 看 backend 是否 healthy；`docker compose logs backend` |
| SSE 不流式输出 | 确认 `frontend/nginx.conf` 中 `proxy_buffering off` 未被改动；确认没有中间层缓存 |
| 第三方 API 失败 | `docker compose exec backend env | grep API_KEY` 只确认变量名存在（不要打印值）；容器需能访问公网；LLM 余额不足时报 5xx |
| 怀疑数据丢失 | 先 `docker volume ls` + `docker volume inspect` 确认 Volume 还在；`down`（不带 -v）不会删数据 |

---

## 6. 数据 Volume 一览

| Volume（项目前缀 + 名称） | 容器路径 | 内容 |
|---|---|---|
| `mysql_data` | /var/lib/mysql | 业务表 + 4 张 checkpoint 表 |
| `milvus_data` | /app/backend/data/milvus | Milvus Lite 向量数据 |
| `uploads_data` | /app/backend/data/uploads | 用户上传原件（按 user_id 分目录） |
| `evidence_data` | /app/backend/data/evidence_snapshots | EvidenceGate 证据快照 |
| `skills_data` | /app/backend/data/skills | Skill 文件（首挂从镜像初始化） |
| `mcp_data` | /app/backend/data/mcp | MCP 管理页动态配置 JSON |

> Windows 本地的 `backend/data`（上传/向量）**不会**被自动迁移进 Docker 环境，
> 旧数据迁移属于独立任务；Docker 使用全新数据环境。
