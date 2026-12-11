# 部署指南

## 1. 部署形态

| 形态 | 说明 | 文档 |
|---|---|---|
| Docker Compose（推荐） | mysql → migrate → backend → frontend(Nginx)，单副本 | [../Docker部署说明.md](../Docker部署说明.md) |
| 本地直接运行 | uvicorn + Vite dev / 或构建后由任意静态服务器托管 | [../development/setup.md](../development/setup.md) |

## 2. Docker 快速路径

```bash
cp .env.docker.example .env.docker
# 编辑 .env.docker：必填 DB_PASSWORD / JWT_SECRET / LLM_API_KEY /
#   EMBEDDING_API_KEY / RERANK_API_KEY（全部只放真实环境的值，不要提交）
docker compose --env-file .env.docker up -d --build
# 访问 http://127.0.0.1:8000（FRONTEND_PORT 可改）
```

启动顺序由健康检查驱动：`mysql healthy → migrate(一次性 alembic upgrade head，
exited 0) → backend healthy → frontend`。checkpoint 表由 backend 启动时幂等创建。

## 3. 部署前必读（安全与限制）

1. **单副本**：backend 不可 `--scale 2` / 多 Worker（进程内 fence/gate + 内嵌
   Milvus Lite 单进程独占）；应用启动用 MySQL 命名锁兜底，第二实例直接拒绝启动。
2. **迁移**：确认 `migrate` 成功执行到 `9d4e2f7a1c63`（当前 head）；永久删除接口
   依赖 `user_deletions`（`f3c8a91d6e24`），未就绪时返回 503 而非 500。
3. **网关/代理**：SSE 需要 `proxy_buffering off`；idle/read timeout 必须大于
   `STREAM_HEARTBEAT_SECONDS`（默认 15s），仓库内 `frontend/nginx.conf` 为
   `proxy_read_timeout 300s`。
4. **初始管理员**：容器内执行
   `docker compose --env-file .env.docker exec backend python -m scripts.bootstrap_admin --user-id <users.id>`。
5. **密钥**：只经环境变量注入（`.env.docker` 已 gitignore），不进镜像、不进前端构建。

## 4. 备份要点

六个命名卷：`mysql_data` / `milvus_data` / `uploads_data` / `evidence_data` /
`skills_data` / `mcp_data`。`docker compose down`（不带 `-v`）保留数据；
`down -v` 清空全部业务数据，仅确认废弃环境时使用。
Milvus Lite 为内嵌库：备份需先停 backend 再复制目录（写入期间复制不可靠）。

## 5. 未验证事项（如实声明）

- 本轮未在干净机器重跑 `docker compose up --build` 端到端验证（历史曾验证
  容器构建依赖缺失并修复）；部署前请自行执行一次完整验证。
- 真实 MySQL 空闲超时锁恢复、真实网关 SSE、真实 Redis 等见
  [../security/known-limitations.md](../security/known-limitations.md)。
