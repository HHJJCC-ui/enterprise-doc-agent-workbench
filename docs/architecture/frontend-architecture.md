# 前端架构

> 当前代码同步版（2026-12-10）。历史 UI 验收记录见 `frontend/README.md`。

## 1. 概览

Vue 3（`<script setup>`，JavaScript）+ Vite 8 + vue-router 5（hash 模式）。
无 Pinia / 无组件测试框架 / 无 TypeScript。
唯一请求出口 `src/api/client.js`（原生 fetch；SSE 用 `ReadableStream` 手工解析）。

## 2. 目录职责

| 目录 | 职责 |
|---|---|
| `router/` | 9 条 hash 路由 + 认证守卫 + 登录失效/跨标签页同步安装 |
| `api/` | client.js（唯一出口：普通请求 + streamSse + 401 收敛广播）；adminApi / mcpApi / skillApi / extensionsMock |
| `composables/` | useAuth（模块级单例登录态）/ useToast / useBackendStatus / useApiBase |
| `utils/` | 纯逻辑：见下表 |
| `components/` | 41 个组件（全部在用） |
| `views/` | 9 个视图：Dashboard / Agent / Documents / Rag / Mcp / Skills / Admin / Settings / Login |

`utils/` 关键模块：

| 模块 | 职责 |
|---|---|
| `apiOrigin.js` | FE-01：API 基址可信白名单（构建期配置；`?api=` 已移除） |
| `requestLifecycle.js` | 在途请求生命周期（提交闸门、身份守卫、迟到帧丢弃） |
| `confirmRequest.js` | FE-02：工具确认请求（lifecycle.begin + AbortSignal + 诚实取消提示） |
| `confirm.js` | 确认卡片状态机（pending/submitting/approved/rejected/error/expired） |
| `documentDeletion.js` | RAG-01 删除状态裁决 + FE-03 reindex 在途裁决（busy/deleted/start） |
| `authStorageSync.js` | FE-04：storage 事件纯判定（ignore/logout/revalidate，不读取令牌值） |
| `markdown.js` | 白名单 Markdown 解析（结构化 block/span，绝无 v-html） |
| `idempotency.js` / `toolEvent.js` / `extensions.js` / `format.js` / `documentMeta.js` / `admin.js` | 契约/展示纯逻辑 |

## 3. 请求与 SSE 生命周期

```
提交提问 / 确认工具
  → requestLifecycle.begin()（同一时刻只允许一轮在途请求）
  → AbortController（组件卸载 / 用户停止 → abort → 真实 fetch 中止）
  → client.streamSse()：ReadableStream 手工解析 SSE 帧
      · 只有带 data 的帧是业务事件；`:` 开头的心跳注释帧天然被忽略（AGT-05）
      · 首字节超时（60s）在收到**任意字节**时清除 —— 心跳同样解除超时
      · 6 类事件：stage / tool / answer / confirm / done / error
  → 迟到帧 / 旧请求结果经 isLive(req) 守卫丢弃，不写新状态
  → finally 无条件 lifecycle.finish(req)；仅 release=true 才清共享状态
```

## 4. 关键交互机制

| 机制 | 实现位置 | 说明 |
|---|---|---|
| 工具确认卡片 | `McpConfirmCard.vue` + `confirmRequest.js` | 只显示工具名/Server/原因/倒计时；参数原文后端不下发；不伪造执行结果 |
| 取消语义 | `confirmRequest.js` | 取消后卡片回可点击态，并如实提示「服务端可能已受理」；409 提示刷新 |
| reindex 在途 | `documentDeletion.js` `planReindexStart` | 在途/删除中一律不启动，并给出「索引尚未开始」明确反馈（FE-03） |
| 删除状态 | `DocumentsView.vue` + `documentDeletion.js` | deleting 文档禁编辑/禁 reindex/禁重复删除（RAG-01 前端） |
| 多标签页 | `authStorageSync.js` + `useAuth` + 视图身份键 watch | 其他页登出 → 本页清用户+跳登录；换账号 → `/auth/me` 重确认；无关 key 忽略 |
| 登录失效 | `client.js` 401 收敛广播 → `useAuth` 清状态 → router 跳登录（保留 redirect） | 并发 401 只广播一次 |

## 5. 路由（hash）

| 路径 | 视图 | 要求 |
|---|---|---|
| `#/login` | LoginView | public |
| `#/dashboard` | DashboardView | 登录 |
| `#/documents` | DocumentsView | 登录 |
| `#/rag` | RagView | 登录 |
| `#/agent` | AgentView | 登录 |
| `#/mcp` | McpView | 登录（写操作后端要求管理员） |
| `#/skills` | SkillsView | 登录（写操作后端要求管理员） |
| `#/admin` | AdminView | 管理员（守卫 + 后端双重校验） |
| `#/settings` | SettingsView | 登录 |
| 其他 | → `#/dashboard` | — |

> 前端守卫只做体验；真正的权限校验永远在后端。

## 6. 构建与部署

- `npm run build` → `dist/`（136 模块，约 323 KB JS + 148 KB CSS，2026-12-10 实测）；
- 生产：Nginx 静态 + `/api`、`/health` 反向代理（`proxy_buffering off`、
  `proxy_read_timeout 300s`，见 `frontend/nginx.conf`）；
- 构建期变量：`VITE_API_BASE` / `VITE_API_TRUSTED_ORIGINS` /
  `VITE_AGENT_EXTENSIONS_MOCK`（生产必须 false）。
