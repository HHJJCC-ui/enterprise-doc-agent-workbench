# 已知限制与未验证项

> 本文如实记录；「未验证」不代表「已通过」。部署前请逐项确认。

## 1. 本轮必须保留的已知限制

1. **AGT-02 at-least-once 窗口**：外部工具副作用已执行、但 LangGraph checkpoint
   尚未提交的窗口内进程崩溃，恢复（同 request_id 接管）可能**重复一次工具副作用**。
   这是基于检查点的 at-least-once 恢复的固有窗口；已通过「不同 request_id 一律冻结、
   不自动重跑」缩小影响面，但未消除。
2. **DEL-06 真实 MySQL 空闲超时恢复未验证**：`is_instance_leader` 的断线重连重抢
   仅由假连接状态机测试覆盖；真实 `wait_timeout` 回收场景为 `NOT_RUN`。
3. **真实 Redis 未完整联调**：协调层仅 FakeRedis 覆盖；默认 `REDIS_ENABLED=false`，
   内存降级计数会在重启后清零（生产建议启用 Redis 或关闭
   `LOGIN_RATE_LIMIT_ALLOW_MEMORY_FALLBACK`）。
4. **真实网关 SSE 未验证**：仓库内 `frontend/nginx.conf` 配置
   `proxy_read_timeout 300s` / `proxy_buffering off`；但真实生产网关的 idle timeout
   未联调。`STREAM_HEARTBEAT_SECONDS`（默认 15s）**必须小于**实际网关 idle timeout，
   否则心跳无效（AGT-05）。
5. **浏览器自动化 E2E 未执行**：前端为纯逻辑断言 + 构建校验；确认卡片 409/断网/
   超时、多标签页等场景无自动化浏览器验证（历史 headless 验收脚本不在仓库内）。
6. **Milvus / LLM / MCP 真实服务联调未完成**：向量库用 Milvus Lite 本地文件、
   LLM/Embedding/Rerank 为占位 Key 验证路径、MCP 仅本地自建 Server/子进程验证。

## 2. 其他已知限制（历史延续）

- EvidenceGate Enforce 默认关闭：真实语料误拒率 74.4%，不建议开启；
- MCP HTTP 未与第三方 Server 联调；SSRF 防护不是沙箱（无出站网络隔离）；
- STDIO 白名单是准入不是沙箱：放行的命令以服务进程权限运行；
- 工具外部副作用不保证 exactly-once（见 §1.1）；
- 页面刷新后待确认卡片不恢复（无「查询待确认任务」接口，会话等待确认超时 300s）；
- 前端无组件级测试框架；生产可用性未做压测/多副本/CI；
- 单实例限制：`write_gate` / `deletion_fence` 与 Milvus Lite 均为进程内机制，
  **不支持多副本部署**（第二实例启动即被单实例锁拒绝）。

## 3. NOT_RUN 汇总表

| 项 | 原因 | 影响 |
|---|---|---|
| MySQL 空闲超时锁恢复（DEL-06） | 无法在测试环境触发真实 `wait_timeout` | 恢复逻辑仅状态机级验证 |
| 真实 Redis 联调 | 无隔离 Redis 实例 | 协调层真实行为未验证 |
| 真实网关 SSE idle timeout | 无生产代理环境 | 心跳周期依赖部署方配置 |
| 浏览器双标签页 / AbortController E2E | 无浏览器测试基础设施 | FE-02/04 仅纯逻辑断言 |
| 真实 Milvus Server | 使用内嵌 Milvus Lite | 服务端形态未验证 |
| 真实 LLM / Embedding / Rerank | 未使用真实 Key 联调 | 模型行为（含抗注入）未验证 |
| 真实第三方 MCP Server | 仅本地自建 Server | 协议兼容性未验证 |
| Docker 干净机器端到端 | 本轮未重跑（历史曾验证依赖缺失修复） | 部署前需自行验证 |

## 4. 部署前检查清单

1. 配置 `STREAM_HEARTBEAT_SECONDS` < 网关 idle timeout；
2. 显式配置 `CORS_ALLOW_ORIGINS`（禁止 `*`）；
3. TLS 终止于可信代理时设置 `SECURITY_HEADERS_TRUST_FORWARDED_PROTO=true`；
4. 生产启用 Redis 或确认内存降级可接受；
5. 确认单实例部署（禁用 `--scale backend=2`、多 Worker）；
6. 在干净机器执行一次 `docker compose --env-file .env.docker up -d --build` 端到端验证。
