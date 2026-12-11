# frontend/

知枢 ZHISHU 的前端（企业知识与智能体工作台，由智能体负责开发与维护）。

**当前技术栈：Vue 3 + Vite + Vue Router + 原生 fetch（JavaScript，非 TypeScript）**

> 本目录已于 2026-10-11 从「原生 HTML/CSS/ES Module」迁移为 Vue 3。
> 2026-11-08 完成品牌升级与六个核心页面的深度 UI/UX 改造（见「已验证能力」）。

---

## 品牌

- 产品名称：知枢 ZHISHU
- 产品定位：企业知识与智能体工作台
- 品牌标语：让知识可检索，让智能体可执行
- 主色：墨蓝绿 `--brand #17645c`；强调色：青玉绿 `--accent #2fa98c`
- 背景：温和浅灰白 `--bg #f6f8f7`；文字：深墨色 `--text/--text-strong`
- 品牌 Logo：`src/components/BrandLogo.vue`（纯 SVG，四角知识节点 + 中央枢纽，全局唯一色源为 `styles/tokens.css`）

---

## 结构

```text
frontend/
├── index.html              Vite 入口（挂载 #app，含知枢品牌 title/description/theme-color/favicon.svg）
├── package.json
├── vite.config.js          @ 别名 + 后端代理（PROXY_PATHS 与后端真实路由一致）
├── .gitignore              忽略 node_modules / dist
├── public/
│   └── favicon.svg
└── src/
    ├── main.js             createApp + router
    ├── App.vue             外壳：可折叠侧边栏 + 顶栏 + <RouterView>（登录页为 blank 独立版面）
    ├── style.css           **全局样式入口**：只做 5 个 @import，不承载具体样式规则
    ├── styles/             按职责分层的 5 个模块（由 style.css 依次引入）
    │   ├── tokens.css      设计令牌：颜色 / 间距 / 字号 / 圆角 / 阴影 / 动画（唯一色源）
    │   ├── base.css        reset 与基础排版
    │   ├── layout.css      应用外壳、侧边栏、顶栏、栅格、page-head
    │   ├── components.css  公共组件样式（按钮 / 输入 / 弹窗 / 徽标 / 表格 / 分页）
    │   └── chat.css        会话栏 / 消息 / Agent 执行状态 / 输入区 / Markdown
    ├── router/
    │   └── index.js        hash 路由表 + 认证守卫（redirect 参数）
    ├── api/
    │   ├── client.js       统一 API Client（全前端唯一请求出口 + streamSse）
    │   ├── adminApi.js / mcpApi.js / skillApi.js   分域接口封装
    │   └── extensionsMock.js   MCP/Skill 演示数据（仅 dev:mock 模式）
    ├── composables/
    │   ├── useAuth.js          当前用户与登录态（模块级 ref 单例 + 跨标签页同步）
    │   ├── useToast.js         全局 Toast
    │   ├── useBackendStatus.js 侧边栏/顶栏后端状态（全局单例）
    │   └── useApiBase.js       后端地址的响应式包装
    ├── utils/
    │   ├── apiOrigin.js        FE-01：API 基址可信白名单（构建期配置）
    │   ├── requestLifecycle.js 在途请求生命周期（提交闸门 / 迟到帧丢弃）
    │   ├── confirm.js / confirmRequest.js   确认卡片状态机 / FE-02 确认请求生命周期
    │   ├── documentDeletion.js RAG-01 删除状态裁决 + FE-03 reindex 在途裁决
    │   ├── authStorageSync.js  FE-04：storage 事件纯判定（不读取令牌值）
    │   ├── markdown.js         白名单 Markdown 解析（绝无 v-html）
    │   └── format.js / documentMeta.js / extensions.js / idempotency.js /
    │       toolEvent.js / admin.js
    ├── components/         41 个公共组件（全部在用）
    │   ├── AppSidebar.vue / AppHeader.vue / AppIcon.vue / PageHeader.vue
    │   ├── BaseButton.vue / BaseInput.vue / BaseDialog.vue
    │   ├── EmptyState.vue / StatusBadge.vue / LoadingState.vue / ToastStack.vue
    │   ├── BrandLogo.vue   品牌 SVG Logo
    │   ├── MarkdownContent.vue          白名单渲染（代码块复制 / 表格独立滚动）
    │   ├── ChatInput.vue / ChatMessage.vue / ChatSessions.vue / ToolExecution.vue（Agent）
    │   ├── DashboardWelcome.vue / DashboardQuickActions.vue / DashboardSystemStatus.vue
    │   ├── SearchPanel.vue / SearchResultItem.vue / SearchEmptyState.vue（知识检索）
    │   ├── DocumentUpload.vue / DocumentItem.vue / DocumentEmptyState.vue（文档管理）
    │   ├── SettingsSection.vue / AccountPanel.vue / ConnectionPanel.vue（设置）
    │   └── AuthBrandPanel.vue           登录页品牌区
    └── views/
        ├── DashboardView.vue   工作台（品牌欢迎区 + 三入口 + 真实系统状态）
        ├── AgentView.vue       Agent 问答（SSE 流式 / 会话 CRUD / 真实执行过程）
        ├── RagView.vue         知识检索（检索台 + 双模式 + 命中来源与相关度）
        ├── DocumentsView.vue   文档管理（上传工作区 + 行式列表 + 筛选 + 详情侧栏）
        ├── McpView.vue         MCP 管理（Server 列表 / 新增 / 测试 / 断开 / 删除；管理员）
        ├── SkillsView.vue      Skill 管理（列表 / 上传 / 详情 / 删除；写操作管理员）
        ├── AdminView.vue       管理中心（用户列表 / 授予撤销管理员 / 逻辑删除；管理员）
        ├── SettingsView.vue    设置（只读账户 + 后端连接配置 + 能力边界）
        └── LoginView.vue       登录 / 注册（品牌分栏 + 密码显隐 + redirect 跳转）
```

> `src/style.css` 是**样式入口**：通过 `@import` 依次引入
> `tokens → base → layout → components → chat` 五个模块。
> 新增样式写进对应模块或页面 scoped 样式，**不要在页面里硬编码颜色 / 间距**。
> `src/components/` 共 41 个组件**全部在用**；此前的 `BaseModal.vue`/ `StateBlock.vue`
> 已于 2026-11-08 全站清理时确认无任何引用后删除。
> `tests/` 下为 8 个零依赖断言脚本（`node tests/<name>.check.mjs` 直跑）。

---

## 运行

```powershell
cd frontend

npm install          # 首次
npm run dev          # 开发服务器 → http://localhost:5173
npm run dev:mock     # Mock 预览模式（MCP/Skill 演示数据 + 横幅；仅本地 UI 开发）
npm run build        # 生产构建 → dist/
npm run preview      # 预览构建产物
```

>  **不要直接打开 `file://` **。ES Module 受 CORS 限制，必须经 HTTP 服务器访问。

---

## 后端地址与代理

**开发环境使用 Vite 代理**，前端以相对路径请求，因此不产生跨域：

```js
// vite.config.js
const PROXY_PATHS = ["/health", "/api", "/openapi.json", "/docs", "/redoc"];
// 全部转发到 http://127.0.0.1:8000
```

>  **代理路径必须与后端真实路由一致。** 漏掉任何一条，该请求会被 Vite 自己处理并返回 404。
> （迁移过程中就曾漏掉 `/openapi.json`，导致工作台「后端能力」表报 404。）

**地址解析优先级**（`src/api/client.js`）：

| 优先级 | 来源 | 用途 |
| --- | --- | --- |
| 1 | `localStorage["aiProject.apiBase"]` | 设置页保存（仅本浏览器）；**必须通过可信校验** |
| 2 | 构建变量 `VITE_API_BASE` | 生产环境 |
| 3 | `""`（空 → 相对路径） | 同源；开发环境走 Vite 代理 |

> 🔴 **URL 参数 `?api=` 已彻底移除，不再生效。**
> 旧实现把它作为第一优先级且不校验同源，配合无条件附加的
> `Authorization: Bearer <token>`，已登录用户点开一个构造链接
> （`https://app.example/?api=https://evil.example`）就能把完整 JWT 发到攻击者主机。

**可信 origin 白名单**（`src/utils/apiOrigin.js`）：

```
可信集合 = { 页面自身 origin }
         ∪ { VITE_API_BASE 的 origin }
         ∪ { VITE_API_TRUSTED_ORIGINS 里的每个 origin }
```

- 白名单**只能来自构建期配置**（部署方显式决定），运行时无法通过 URL query、
  用户输入或未经验证的 localStorage 增删。
- `setApiBase()` 对不在白名单内的地址**抛错拒绝**；
  `getApiBase()` 遇到 localStorage 里的不可信值会**清除并安全回退到同源**。
- 请求发出前（普通 `request()` 与 `streamSse()` **共用同一份检查**）再解析一次
  最终 URL 并复核 origin；不可信则直接抛错、**连请求都不发**，
  因此不可信 origin 不可能收到 JWT。

生产构建可指定后端地址与额外可信 origin：

```powershell
$env:VITE_API_BASE="https://api.example.com"; npm run build
# 需要多个可信跨源 origin 时：
$env:VITE_API_TRUSTED_ORIGINS="https://api.example.com,https://api2.example.com"; npm run build
```

> 留空 `VITE_API_BASE` 时只有页面自身 origin 可信 —— 这正是本项目推荐的部署形态
> （开发走 Vite 代理，生产走 Nginx 同源反向代理）。

---

## 约定

- **页面组件里不允许出现裸 `fetch()` **，全部走 `src/api/client.js`。
- **不得在浏览器代码中写入任何服务端密钥**（LLM Key / 数据库密码等）。
- 所有请求必须处理成功与失败；不得把空响应或解析失败当成成功。
- 页面状态必须齐全：加载 / 成功 / 空 / 错误 / 重试。
- **重新加载不得被旧请求结果覆盖** —— 列表与详情均使用请求序号丢弃过期响应。
- 不得伪造后端能力；后端未实现的接口不展示，或用明确的「暂不可用」标记。
- 不得伪造来源、页码、引用内容、检索分数、文件大小或上传进度。
- Vue 模板插值默认转义；**不得用 `v-html` 渲染未经清洗的 LLM 输出或文档内容**。
- 需要在页面上做**行内格式**时（如模型输出的 `**粗体**`），走**白名单**思路：
  `src/utils/markdown.js` 把文本解析成结构化 block / span，由 `MarkdownContent.vue`
  用**真实元素**渲染（代码块带复制按钮、表格独立滚动）。
  **不做黑名单式的 HTML 过滤** —— 前者任何标签都只会以纯文本出现，后者永远漏。
- **只读信息不得伪装成可编辑表单**（如账户资料）；没有真实保存接口的配置不得伪装成可保存。
- 品牌视觉一律使用 `tokens.css` 的设计令牌，禁止硬编码旧品牌色或未定义色值。

---

## 路由

使用 **hash 模式**（沿用原有地址形式，且静态部署无需 rewrite 配置）：

| 路径 | 视图 | 标题（`meta.title`） |
| --- | --- | --- |
| `#/dashboard` | DashboardView | 工作台 |
| `#/agent` | AgentView | Agent 问答 |
| `#/documents` | DocumentsView | 文档库 |
| `#/rag` | RagView | 知识检索 |
| `#/mcp` | McpView | MCP 管理 |
| `#/skills` | SkillsView | Skill 管理 |
| `#/admin` | AdminView | 管理中心（`requiresAdmin`） |
| `#/settings` | SettingsView | 设置 |
| `#/login` | LoginView | 登录（独立版面，`meta.layout = "blank"`） |
| `#/` 或未匹配 | 重定向到 `#/dashboard` | — |

> `meta.title` 只用于浏览器标签标题（`router.afterEach`）与顶栏标题（`App.vue` →
> `AppHeader.vue` 的 `title` prop），是**纯展示文案**，与任何 API 契约无关。
> 认证守卫：受保护页未登录时跳转 `/login?redirect=<原路径>`，登录成功后回到原页。

---

## 已验证能力

### 2026-11-08 —— 品牌升级 + 六页面深度 UI/UX 改造 + 全站统一验收

> 本节的 headless Chrome 验收脚本（`dashboard_ui_audit.mjs` 等）为**一次性脚本，未随仓库分发**，
> 下表仅作历史验收记录。

品牌升级（知枢墨蓝绿 + 青玉绿 + BrandLogo）与六页面逐页改造，
每页均以真实浏览器（headless Chrome + CDP，走 Vite 代理的真实后端）验收：

| 页面 | 脚本 | 结果 |
| --- | --- | --- |
| Dashboard | `dashboard_ui_audit.mjs` | 22/22 PASS |
| Agent | `agent_ui_audit.mjs` 等历史脚本 | 通过（含 ReferenceError 修复、AI 回答空白修复、停止生成、真实 SSE） |
| 知识检索 RagView | `rag_ui_audit.mjs` | 31/31 PASS（24 REAL + 7 受控渲染测试） |
| 文档管理 DocumentsView | `documents_ui_audit.mjs` | 34/34 PASS（31 REAL + 3 受控渲染测试） |
| 设置 SettingsView | `settings_ui_audit.mjs` | 25/25 PASS（24 REAL + 1 受控渲染测试） |
| 登录 LoginView | `login_ui_audit.mjs` | 18/18 PASS（17 REAL + 1 受控延迟捕获） |
| **全站统一** | `final_audit.mjs` | **21/21 PASS**（六页面 × 三视口 + 非破坏性回归 + 测试数据清理） |

全站验收覆盖：真实 SSE 回答正文与工具步骤、RAG 双模式与分数判空、
Documents 真实两阶段上传 / 筛选 / 删除确认（测试文档验收后立即删除并核验为空）、
Settings 服务检测与地址保存恢复、LoginView 真实 401 / 注册 409 / 登录成功跳转、
六页面 × 1440/834/390 无横向溢出、移动端抽屉开合、控制台无新增异常。

同日遗留清理：`components.css` 的 `.btn.subtle:hover` 旧靛蓝 `#e5e9ff` 替换为品牌 Token；
`style.css` 中已无引用的 `.auth-*` 与旧页面兼容样式（约 178 行）删除；
无引用组件 `BaseModal.vue`/ `StateBlock.vue` 删除；Dashboard 页面容器宽度与
其余页面统一为 1180px。清理后 `npm run build` 93 模块 0 告警。

### 2026-10-21 —— 文档上传 + 索引状态（Step 5）

脚本 `.workbuddy-ai/tmp/e2e_step5.mjs` → **10/10 PASS**；
失败路径 `.workbuddy-ai/tmp/e2e_step5_fail.mjs` → **6/6 PASS**（`npm run build` 39 模块）。
后端与前端同时运行，走真实 `POST /documents/upload` + `POST /documents/{id}/reindex`。

>  上传只入库（后端返回 `status=pending`），**索引是第二个请求**。
> 前端把两步串起来只为「传完就能搜」；索引失败**不回滚上传**，只提示，可手动重试。
>  索引失败返回 **HTTP 200 + `status="failed"` **，所以前端判断的是 `data.status`，不是 `res.ok`。
>  `/documents/upload` 规格声明 201，前端只看 `res.ok`，不依赖具体码。

### 2026-10-18 —— Reranker 重排序（Task 12.1）

脚本 `.workbuddy-ai/tmp/e2e_rag.mjs` → **24/24 PASS**（`npm run build` 39 模块）。

>  前端**只做展示，不重排** —— 排序由后端完成，前端不做任何二次排序。

### 2026-10-16 —— 知识库问答页（Task 12 + 12.0）

真实浏览器端到端验证，脚本 `.workbuddy-ai/tmp/e2e_rag.mjs` → **21/21 PASS**。

> `k` 默认值 3 → 5 的依据见 `backend/data/eval/checkup-12.0.json`：
> 冻结测试集下 `k=3` 命中 5/6，`k=5` 命中 6/6。

### 2026-10-11 —— 迁移后基线

Vue 挂载 / 路由切换 / 导航高亮 / 健康检查 / 后端能力表 / 文档库 CRUD / 设置 / Toast 全部通过，浏览器 Console 无错误。

---

## 尚未实现

以下功能**等后端接口就绪后**再逐步加入，当前不做假界面：

- 上传**字节级进度条**（原生 `fetch` 无上传进度事件；当前只有「上传 → 建立索引」真实两阶段 + 不确定指示器）
- 索引失败后的**批量重试**（当前逐行点「重新索引」）
- 账户资料编辑 / 修改密码（后端无对应接口，设置页为只读账户信息）
- 服务端文档搜索 / 分页 / 文件类型字段（接口无 total、无搜索参数、DocumentRead 无 file_type/size）
- 知识检索来源的**正文 preview 片段**（当前命中只返回来源元数据，无正文片段字段）
- 检索 / 文档列表的**服务端分页与 total**（接口不返回总数，前端本地截断/分页）
- 独立**会话历史消息查询接口**（当前会话由前端会话列表维护，无独立的历史消息分页接口）
- 深色模式 / 多语言 / 创建知识库（后端无对应接口或本项目原本未规划，按约定不伪造）
- **刷新后恢复待确认卡片**（后端无「查询待确认任务」接口，不伪造）
- **确认卡片的自动化 UI 测试**（本项目没有组件测试框架，当前用纯逻辑断言 + 构建验证）

>  已实现（Task 19 / 20a，2026-11-08）：多轮聊天、`AgentView.vue` 的
> 真实事件驱动执行过程、SSE 流式问答、会话列表 CRUD。
> SSE 事件协议以 `backend/app/api/routes/stream.py` 为准，共 **6 类事件**：
> `stage`/ `tool`/ `answer`（**一次性返回完整回答，非逐 Token 流式输出**）/
> `confirm`（**2026-12-08 新增：MCP 工具等待用户确认**）/ `done`/ `error`，不得假设新事件。

### 2026-12-08 —— MCP 工具确认卡片

后端在 MCP 工具需要用户确认时会 `interrupt` 暂停图，并下发 `confirm` 事件。
前端在这一轮 assistant 消息下方渲染确认卡片（`McpConfirmCard.vue`）：

| 卡片元素 | 来源字段 |
| --- | --- |
| 工具名 | `tool_name` |
| Server | `server` |
| 原因 | `reason` |
| 剩余时间 | `expires_at`（本地倒计时，仅用于禁用按钮） |
| 批准 / 拒绝 | 调 `POST /api/v1/chat/confirm` |

**三条边界**：

1. **不显示参数原文** —— 后端根本不下发，前端只拿到 `arguments_hash`；
2. **不判断工具权限** —— 能不能执行由后端安全策略 + CAS 决定，前端只转达用户选择；
3. **不伪造结果** —— 卡片状态只反映"我发出了请求/收到 409/网络失败"，
   工具是否真的执行看随后的 `answer` 事件。

`thread_id`/ `request_id` 一律用 `confirm` 事件带回的原值，不重新生成；
`arguments_hash` 拿到了就一定回传，让后端能验证"要执行的就是当初那个调用"。

>  限制：页面刷新后，后端没有"查询待确认任务"的接口，卡片不会自动恢复。
> 此时该会话在后端仍是 `awaiting_confirmation`，再发消息会收到 409
> （提示"该会话有工具调用等待确认"），需要等确认超时（默认 300 秒）或新建会话。

### 2026-12-08 —— MCP / Skill 管理页交互加固（阶段 6）

| 改动 | 原因 |
| --- | --- |
| `McpView` 用 `pending`（`{[serverId]: action}`）做**同一 Server 的 Test / Disconnect / Delete 互斥**，卡片按钮按 `busy` 禁用并显示 Loading | 此前 Test 与 Disconnect 可同时发出，界面状态会和服务端短暂不一致；连点还会发两次请求 |
| `client.js` 对 **503 保留后端 detail**（其余 5xx 仍是笼统提示） | 配置损坏 / 技能目录缺失 / 上游模型不可用都返回 503，笼统提示让管理员无法定位 |
| MCP 卡片展示后端 `message`：会话失效时提示「请重新连接」；断开时若清理失败按 `warn` 提示 | 会话失效（HTTP 404）需要管理员显式重连，工具调用不会自动重放 |
| Skill 删除失败按状态码给操作建议（409 路径安全 / 422 非有效目录 / 503 目录不可用） | 后端拒绝删除时前端必须说明"为什么拒绝"，而不是只显示一句报错 |
| 清掉过期文案：`MCP_ADMIN_USER_IDS`（已改为数据库 `is_admin`）、"后端接口尚未实现" | 文档/界面与实际实现不一致 |

> 说明：这些互斥与状态判断是**界面层的防护**，不是安全边界；
> 真正的权限与并发控制仍在后端（`AdminUser` 依赖 + Registry 的 `begin_close` / `in_flight`）。

### 2026-12-10 —— 安全与生命周期轮次（FE-01~04 + SSE 心跳）

| 改动 | 实现位置 | 验证 |
| --- | --- | --- |
| FE-01 API Origin 白名单：可信集合 = 页面自身 origin ∪ `VITE_API_BASE` ∪ `VITE_API_TRUSTED_ORIGINS`（仅构建期配置）；不可信 origin 请求根本不发出；`?api=` 彻底移除 | `utils/apiOrigin.js` + `client.js` | `tests/apiOrigin.check.mjs` 23 项 |
| FE-02 确认请求生命周期：`lifecycle.begin` + AbortSignal；卸载/停止中止真实 fetch；旧请求迟到帧/结果不写新状态；取消不伪装成「服务端一定未执行」；409 如实提示 | `utils/confirmRequest.js` + `AgentView.vue` | `tests/confirmLifecycle.check.mjs` 12 项 |
| FE-03 reindex 在途反馈：在途/删除中一律不启动，并提示「索引尚未开始」；不重复发请求 | `utils/documentDeletion.js` + `DocumentsView.vue` | `tests/reindexBusy.check.mjs` 9 项 |
| FE-04 多标签页同步：监听 `storage` 事件；其他页登出 → 本页清用户+跳登录；换账号 → `/auth/me` 重确认；无关 key / sessionStorage 忽略；不读取/转发令牌值 | `utils/authStorageSync.js` + `useAuth.js` + `router/index.js` + 视图身份键 watch | `tests/authSync.check.mjs` 11 项 |
| AGT-05 心跳兼容：SSE 注释帧（`: ping`）不进入业务事件；「首字节超时」按收到任意字节清除，心跳同样解除超时 | `api/client.js` | 后端 `test_agt05_sse_heartbeat.py` 11 项 |

> 上述均为纯逻辑断言 + 构建校验；**自动化浏览器 E2E 未建立**（跨标签页、组件卸载、
> 409/断网等真实浏览器场景为 NOT_RUN）。

---

## 测试

8 个零依赖断言脚本（`node tests/<name>.check.mjs` 直跑，无需浏览器）：
`extensions`（24 项）/ `admin`（11 项）/ `apiOrigin`（23 项）/ `confirm`（24 项）/
`confirmLifecycle`（12 项）/ `documentDeletion`（39 项）/ `reindexBusy`（9 项）/
`authSync`（11 项）；另有 `npm run build` 构建校验。
详细命令与最近回归结果见 [`../docs/development/testing.md`](../docs/development/testing.md)。

---

## 维护说明

本文件由智能体负责同步维护。
每次前端改动后更新「结构」「已验证能力」「尚未实现」三节。
所有内容必须来自真实执行与验证，不得写入未实现的功能或伪造的结果。
