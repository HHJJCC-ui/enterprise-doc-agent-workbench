# API 接口规范

> **文档状态（2026-12-10 注）**：本文为**历史文档**，接口清单以 2026-12-08 基线为准
> （§17 已含 MCP/Skill/管理员/工具确认接口，§十八已含停用/恢复/永久删除）。
> 与当前代码的差异（以代码为准）：
> 1. SSE 在业务事件之外会发送心跳注释帧 `: ping`（默认 15s，`STREAM_HEARTBEAT_SECONDS`），
>    不属于任何业务事件（AGT-05）；
> 2. 未持有单实例锁的实例，一切非 GET/HEAD/OPTIONS 请求统一 503
>    （`InstanceWriteGuard`，DEL-06 背景）；
> 3. `POST /api/v1/chat/confirm` 在请求租约过期时可被同 request_id 的新执行者接管
>    （AGT-02），不同请求遇陈旧占用返回 409 并冻结会话；
> 4. 章节编号历史遗留：「十八」之后出现「四、五、六」，未重排，仅此说明。

> **本文件由智能体维护。** 每完成一个后端接口，必须同步更新。
>
> **内容来源（按优先级）：**
> 1. `backend/app/` 下的实际路由、Schema、依赖注入代码
> 2. 由代码生成的 `/openapi.json`（`app.openapi()`）
> 3. **实际发过的 HTTP 请求与真实响应**（含状态码、响应头、响应体）
>
>  **OpenAPI 只描述「声明过的」内容。** 例如 401 / 404 / 409 都不在
> `/openapi.json` 的 `responses` 里（因为路由没写 `responses=`），
> 但它们**真实存在**。本文件里凡是没有真实请求佐证的条目，都标注 `【待验证】`。

**最后更新：** 2026-12-08（阶段 6：新增 **§17 MCP / Skill / 管理员 / 工具确认接口** 与总览表 19 行；
按当前代码核对认证级别（管理员接口 = `users.is_admin`）与错误语义（409 忙 / 503 配置不可用 / 404 会话失效）。
以下为原有摘要，历史验收结论未改写：2026-11-08（本行日期同步至正文已有的 §13「2026-11-07 Task 19」/ §14「2026-11-08 Task 20a」；以下为原有摘要，历史验收结论未改写：Task 1~12 + 12.0 + 12.1 已验收，共 **12 个接口**；
RAG 闭环 Step 1：`/search`、`/chat/rag` 新增 **503**，用户隔离已实现（已知问题 #7 已解决）；
Step 2：`DocumentRead` 追加 `status`/ `status_detail`（4 个文档接口响应同步变化））

---

## 一、通用约定

### 基础地址

| 场景 | 地址 |
| --- | --- |
| 后端直连（开发） | `http://127.0.0.1:8000` |
| 前端经 Vite 代理 | `http://localhost:5173`（前端使用相对路径，由 `vite.config.js` 转发） |

应用元信息：title = `rag`，version = `1.0.0`。

### 认证方式

需要认证的接口使用 **Bearer Token**（JWT）：

```
Authorization: Bearer <access_token>
```

- OpenAPI 安全方案名：`HTTPBearer`（`type=http`, `scheme=bearer`）
- 令牌由 `POST /api/v1/auth/login` 签发
- **认证失败一律返回 401**，响应头带 `WWW-Authenticate: Bearer`
- 失败原因（无令牌 / 格式错 / 签名无效 / 已过期 / 用户已被删除）**共用同一条提示**，
  不区分 —— 避免泄露「令牌是否存在」这类信息

### 响应格式

**本项目不使用 `{code, message, data}` 包装。** 接口直接返回 `response_model`
所声明的 JSON，就是 Pydantic Schema 的形状。这是刻意的设计：

- 成功状态码由 HTTP 状态码本身表达，不重复放进 body
- `response_model` 会**过滤掉未声明的字段**（例如 `Document` 模型有 `user_id`，
  但 `DocumentRead` 没声明，所以响应里不会出现）

### 错误响应格式

| 状态码 | 触发场景 | 响应体形状 |
| --- | --- | --- |
| **401** | 未认证 / 令牌无效 / 令牌过期 / 用户已被删除 | `{"detail": "<中文说明>"}` |
| **404** | 资源不存在，**或不属于当前用户** | `{"detail": "文档不存在"}` |
| **409** | 注册时用户名已被占用 | `{"detail": "用户名已被占用"}` |
| **422** | 请求体 / 路径参数 / 查询参数校验失败 | `{"detail": [{"type","loc","msg","input",...}]}` |
| **500** | 未被专门处理的服务端异常 | `text/plain`，正文 `Internal Server Error` |

>  **500 的响应不是 JSON**，而是 `text/plain; charset=utf-8` 的
> `Internal Server Error`，并且**不带 CORS 头**。浏览器端只会看到
> `blocked by CORS policy`，真实原因被掩盖 —— 排查时先用 curl 看真实状态码。

---

## 二、接口总览

| 方法 | 路径 | 说明 | 认证 | 成功码 | 已声明错误码 |
| --- | --- | --- | --- | --- | --- |
| GET | `/health` | 健康检查 | 否 | 200 | — |
| POST | `/api/v1/auth/register` | 注册 | 否 | 201 | 422 |
| POST | `/api/v1/auth/login` | 登录 | 否 | 200 | 422 |
| GET | `/api/v1/auth/me` | 获取当前登录用户 | **是** | 200 | — |
| POST | `/api/v1/documents` | 创建文档 | **是** | 201 | 422 |
| GET | `/api/v1/documents` | 当前用户的文档列表 | **是** | 200 | 422 |
| GET | `/api/v1/documents/{document_id}` | 获取单篇文档 | **是** | 200 | 422 |
| PUT | `/api/v1/documents/{document_id}` | 更新文档 | **是** | 200 | 422 |
| DELETE | `/api/v1/documents/{document_id}` | 删除文档 | **是** | 204 | 422 |
| POST | `/api/v1/documents/upload` | 上传文件并入库（**不建立索引**） | **是** | 200 | 422 |
| POST | `/api/v1/documents/{document_id}/reindex` | 重建该文档的索引 | **是** | 200 | 422 |
| POST | `/api/v1/chat/simple` | 单轮对话（无 RAG） | **是** | 200 | 422 |
| POST | `/api/v1/search` | 语义检索（不调用模型） | **是** | 200 | 422 |
| POST | `/api/v1/chat/rag` | RAG 问答（检索 + 生成） | **是** | 200 | 422 |
| POST | `/api/v1/chat/stream` | **SSE 流式 Agent 问答**（阶段事件 + 答案） | **是** | 200 | 400 / 422 |
| GET | `/api/v1/conversations` | 当前用户的会话列表 | **是** | 200 | 422 |
| POST | `/api/v1/conversations` | 新建会话（`thread_id` 由后端生成） | **是** | 201 | 422 |
| PATCH | `/api/v1/conversations/{id}` | 改会话标题 | **是** | 200 | 404 / 422 |
| DELETE | `/api/v1/conversations/{id}` | 删除会话（只删元数据） | **是** | 204 | 404 |
| POST | `/api/v1/chat/agent` | Agent 非流式问答（SSE 降级路径） | **是** | 200 | 400 / 404 / 422 |
| GET | `/api/v1/conversations/{id}/messages` | 会话历史消息（最近 5 轮） | **是** | 200 | 404 / 422 |
| GET | `/api/v1/mcp/permissions` | 当前用户能否管理 MCP / Skill | **是** | 200 | — |
| GET | `/api/v1/mcp/servers` | MCP Server 列表（含配置无效项） | **管理员** | 200 | — |
| POST | `/api/v1/mcp/servers` | 新增 MCP Server 配置（只登记） | **管理员** | 201 | — |
| GET | `/api/v1/mcp/servers/{name}` | MCP Server 详情 | **管理员** | 200 | — |
| DELETE | `/api/v1/mcp/servers/{name}` | 删除动态配置 | **管理员** | 204 | — |
| POST | `/api/v1/mcp/servers/{name}/connect` | 连接 MCP Server | **管理员** | 200 | — |
| POST | `/api/v1/mcp/servers/{name}/disconnect` | 断开连接 | **管理员** | 200 | — |
| POST | `/api/v1/mcp/servers/{name}/test` | 连接测试（握手 + tools/list） | **管理员** | 200 | — |
| GET | `/api/v1/mcp/servers/{name}/tools` | 工具列表（懒连接） | **管理员** | 200 | — |
| GET | `/api/v1/skills` | Skill 列表（含不可用项） | **是** | 200 | — |
| POST | `/api/v1/skills` | 上传 SKILL.md | **管理员** | 201 | — |
| GET | `/api/v1/skills/{name}` | Skill 详情 | **是** | 200 | — |
| GET | `/api/v1/skills/{name}/content` | Skill 正文 | **是** | 200 | — |
| DELETE | `/api/v1/skills/{name}` | 删除 Skill 目录 | **管理员** | 204 | — |
| GET | `/api/v1/admin/users` | 用户列表 | **管理员** | 200 | — |
| PATCH | `/api/v1/admin/users/{user_id}/admin` | 授予 / 撤销管理员 | **管理员** | 200 | — |
| DELETE | `/api/v1/admin/users/{user_id}` | 停用用户（可恢复） | **管理员** | 200 | — |
| POST | `/api/v1/admin/users/{user_id}/restore` | 恢复停用用户 | **管理员** | 200 | — |
| GET | `/api/v1/admin/users/{user_id}/deletion-preview` | 永久删除影响预览 | **管理员** | 200 | — |
| DELETE | `/api/v1/admin/users/{user_id}/permanent` | 永久删除（不可恢复） | **管理员** | 200 | — |
| POST | `/api/v1/chat/confirm` | 确认/拒绝一次 MCP 工具调用（SSE） | **是** | 200 | 400 / 404 / 409 / 422 |

「已声明错误码」= `/openapi.json` 里 `responses` 实际包含的码。
实际还会出现 401 / 404 / 409 / 500，见各接口的「错误响应」小节。
MCP / Skill / 管理员 / 确认接口的语义见 **§17**（该批路由均未声明 `responses=`，
所以「已声明错误码」一列全是 `—`，不代表没有错误码）。

---

## 三、接口详情

### 1. 健康检查

| 项 | 值 |
| --- | --- |
| 方法 | `GET` |
| 路径 | `/health` |
| 用途 | 探活。前端「工作台」用它判断后端是否在线 |
| 模块 | `app/api/routes/health.py` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：不需要
- 请求头：无特殊要求
- Path / Query / Body：均不适用

**请求示例**

```
GET /health
```

**成功响应** `200 OK`，`content-type: application/json`

```json
{
  "status": "ok"
}
```

> 该接口未声明 `response_model`，所以 `/openapi.json` 里它的 200 schema 是空对象 `{}`。
> 上面这个 body 来自**真实请求**。

**错误响应**：无（实测未出现）。

---

### 2. 注册

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/auth/register` |
| 用途 | 创建用户账号。**不返回令牌**，注册后需再调登录 |
| 模块 | `app/api/routes/auth.py` → `AuthService.register()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：不需要
- 请求头：`Content-Type: application/json`
- Path / Query：不适用

**请求体**（Schema `UserCreate`，来源 `app/schemas/user.py`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `username` | string | 是 | 长度 3–50；正则 `^[a-zA-Z0-9_]+$` | 用户名 |
| `password` | string | 是 | 长度 8–72 字符，且 **UTF-8 编码后 ≤ 72 字节** | 明文密码，服务端哈希后入库 |

>  **Pydantic 校验规则：** `max_length=72` 数的是**字符**不是字节。因此另有
> 一个 `field_validator` 按 `len(v.encode("utf-8"))` 校验 72 字节上限。
> 72 个汉字是 216 字节，能通过字符检查，但会被字节校验拦下 → 422。
> 这条校验必须在进入 bcrypt 之前生效，否则会抛异常变成 500。
>
> 服务端**不接受**客户端传 `id`/ `created_at`/ `password_hash`（Schema 未声明，
> 多余字段被忽略）。

**请求示例**

```json
{
  "username": "alice",
  "password": "Passw0rd_123"
}
```

**成功响应** `201 Created`（Schema `UserRead`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `id` | integer | 否 | 用户 ID |
| `username` | string | 否 | 用户名 |
| `created_at` | string(date-time) | 否 | 创建时间（**本地时间，无时区后缀**，见「已知问题」） |

```json
{
  "id": 1,
  "username": "alice",
  "created_at": "2026-10-14T13:16:20"
}
```

>  响应**不含 `password_hash` **。`response_model=UserRead` 的白名单机制
> 保证了这一点，即使 Service 返回的是完整 ORM 对象。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 409 | 用户名已被占用（含并发注册） | `{"detail": "用户名已被占用"}` |
| 422 | 用户名过短 / 含非法字符 / 密码过短 / 密码超 72 字节 | `{"detail": [{"type":"string_too_short","loc":["body","password"],...}]}` |

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"alice\",\"password\":\"Passw0rd_123\"}"
```

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/auth/register `
  -ContentType "application/json" `
  -Body '{"username":"alice","password":"Passw0rd_123"}'
```

**限制和注意事项**

- 用户名在 MySQL 的 `utf8mb4_unicode_ci` 排序规则下**大小写不敏感**：
  `AbC` 与 `abc` 视为同一用户名。
- 防重是**两层**：先查一次 `username_exists()`（友好提示），再靠数据库唯一索引
  `ix_users_username` 兜住并发竞态。并发同名注册实测结果为「一个 201 + 一个 409」，
  **不会 500**。
- 密码明文不落库，落库为 bcrypt 哈希（实测 `$2b$12$` 前缀 + 60 字符）。

---

### 3. 登录

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/auth/login` |
| 用途 | 校验用户名密码，签发 JWT |
| 模块 | `app/api/routes/auth.py` → `AuthService.login()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：不需要
- 请求头：`Content-Type: application/json`

**请求体**（Schema `UserLogin`，来源 `app/schemas/auth.py`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `username` | string | 是 | 长度 1–50 | 用户名 |
| `password` | string | 是 | 长度 1–128 | 密码 |

>  **登录刻意不复用注册的 `UserCreate`。** 注册策略（密码 ≥8 位、用户名格式正则）
> 是「注册时的事」。如果登录也套用，一个用 6 位密码注册成功的老用户今天登录会被
> 422 拒掉 —— 而正确行为是 **401**（凭据不对）。登录只做边界限定，不做强度校验。

**请求示例**

```json
{
  "username": "alice",
  "password": "Passw0rd_123"
}
```

**成功响应** `200 OK`（Schema `Token`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `access_token` | string | 否 | JWT，HS256 签名 |
| `token_type` | string | 否 | 固定 `"bearer"` |

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer"
}
```

令牌 payload（实测）：`sub`（用户 ID 的**字符串**）、`iat`、`exp`，且 `exp > iat`。
有效期由 `.env` 的 `JWT_EXPIRE_MINUTES` 决定。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 用户不存在 **或** 密码错误 | `{"detail": "用户名或密码错误"}` |
| 422 | 用户名/密码为空或超长 | 标准 422 数组 |

>  **两种情况共用同一条 401 提示**，响应头带 `WWW-Authenticate: Bearer`。
> 如果区分「用户不存在」和「密码错误」，攻击者就能用登录接口**枚举已注册的用户名**。

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"alice\",\"password\":\"Passw0rd_123\"}"
```

**限制和注意事项**

- 令牌**无状态**，服务端不保存。因此**没有「注销」接口**，退出登录只能由客户端
  删除本地令牌；令牌在过期前始终有效。
- 修改密码后旧令牌**不会**立即失效（除非引入 `token_version` 或黑名单）。

---

### 4. 获取当前登录用户

| 项 | 值 |
| --- | --- |
| 方法 | `GET` |
| 路径 | `/api/v1/auth/me` |
| 用途 | 用令牌换取当前用户身份。前端刷新页面后用它恢复登录态 |
| 模块 | `app/api/routes/auth.py` → 依赖 `get_current_user` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`
- Path / Query / Body：均不适用

**请求示例**

```
GET /api/v1/auth/me
Authorization: Bearer <access_token>
```

**成功响应** `200 OK`（Schema `UserRead`，字段同注册）

```json
{
  "id": 1,
  "username": "alice",
  "created_at": "2026-10-14T13:16:20"
}
```

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无 `Authorization` 头 / 缺 `Bearer ` 前缀 / 签名无效 / 已过期 / payload 缺 claim / **令牌对应的用户已被删除** | `{"detail": "未认证或认证已失效"}` |

>  本接口**每次都会重新查库**，不信任令牌里的内容。
> 令牌回答的是「你是谁」（签发那一刻），数据库回答的是「你现在还在不在」。
> 实测：用户被删除后，未过期的令牌立即失效。

**调用示例**

```bash
curl http://127.0.0.1:8000/api/v1/auth/me \
  -H "Authorization: Bearer <access_token>"
```

---

### 5. 创建文档

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/documents` |
| 用途 | 为**当前登录用户**创建一篇文档 |
| 模块 | `app/api/routes/documents.py` → `DocumentService.create()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`、`Content-Type: application/json`
- Path / Query：不适用

**请求体**（Schema `DocumentCreate`，来源 `app/schemas/documents.py`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `title` | string | 是 | 长度 1–100 | 文档标题 |
| `content` | string | 是 | 长度 ≥ 1 | 文档正文 |

>  请求体里**没有 `user_id` **，也不接受客户端传。归属由令牌决定。
> 实测：在 body 里塞 `"user_id": <别人的 id>`，新文档仍然归属当前登录用户。

**请求示例**

```json
{
  "title": "FastAPI 入门笔记",
  "content": "本文记录……"
}
```

**成功响应** `201 Created`（Schema `DocumentRead`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `id` | integer | 否 | 文档 ID |
| `title` | string | 否 | 标题 |
| `content` | string | 否 | 正文 |
| `created_at` | string(date-time) | 否 | 创建时间（本地时间，无时区） |
| `status` | string | 否 | 索引状态：`pending`（待建立索引）/ `ready`（可检索）/ `failed`（失败）。**新文档恒为 `pending` ** |
| `status_detail` | string | **是** | 索引失败原因；成功时为 `null` |

```json
{
  "id": 16,
  "title": "step2 测试文档",
  "content": "用于验证 status 的正文",
  "created_at": "2026-10-19T16:55:40",
  "status": "pending",
  "status_detail": null
}
```

> 响应**不含 `user_id` ** —— ORM 模型有这一列，但 `DocumentRead` 未声明，
> `response_model` 会过滤掉。
>
>  **客户端不能设置索引状态**：`DocumentCreate` 没有 `status` 字段。
> 实测在 body 里传 `"status": "ready"` 会被 Pydantic 的 `extra='ignore'` **静默丢弃**
> —— 返回 **201**（不是 422），而 `status` 仍是 `pending`。
> 这是刻意的：索引状态是系统事实，不是用户输入。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 422 | `title` 为空串、缺 `content`、字段超长 | `{"detail":[{"type":"missing","loc":["body","content"],...}]}` |

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/documents \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d "{\"title\":\"标题\",\"content\":\"正文\"}"
```

---

### 5.1 上传文档

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/documents/upload` |
| 用途 | 上传文件 → 落盘 → 解析正文 → 建 `pending` 行。**不建立索引** |
| 模块 | `app/api/routes/documents.py` → `UploadService.create_from_upload()` |
| 状态 | **已实现，已验证**（2026-10-21） |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`、`Content-Type: multipart/form-data`
- 表单字段：`file`（必填，文件）

**限制**

| 项 | 值 | 超出时 |
| --- | --- | --- |
| 允许的扩展名 | `.txt``.md``.markdown``.pdf``.docx``.html``.htm` | 415 |
| 原始文件大小 | ≤ **20 MiB**（`UPLOAD_MAX_FILE_MIB`） | 413 |
| 解析后正文大小 | ≤ **1 MiB**（`UPLOAD_MAX_CONTENT_BYTES`，按 **UTF-8 字节数**） | 413 |

>  **两道闸不可互相替代**：一个 20 MiB 的纯文本文件，正文就是 20 MiB —— 文件没超限，正文却超了。
> 实测 40 万个中文字符（文件 1.2 MB）→ 413。

**成功响应** `200 OK`（Schema `DocumentRead`）

```json
{
  "id": 18,
  "title": "rag.md",
  "content": "……解析出的纯文本……",
  "created_at": "2026-10-21T22:22:00",
  "status": "pending",
  "status_detail": null
}
```

- `title` = 客户端原文件名（截断至 100 字符）
- `status` 恒为 `pending`—— 上传**不做索引**
- 响应**不含** `storage_path`（内部字段，不对外暴露）
-  规格期望 `201`，实际返回 `200`（路由未声明 `status_code`），见「五、已知问题」#12

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 415 | 扩展名不在白名单 | `{"detail": "不支持的文件类型：.exe；支持：['.docx', '.htm', ...]}"` |
| 413 | 原文件 > 20 MiB | `{"detail": "文件过大：超过上限 20 MiB"}` |
| 413 | 解析后正文 > 1 MiB | `{"detail": "解析后的正文大小 1200000 超过应用层上限 1048576"}` |
| 422 | 0 字节 / 解析失败 / 正文为空 | `{"detail": "上传的文件是 0 字节"}` |

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/documents/upload \
  -H "Authorization: Bearer <access_token>" \
  -F "file=@data/sample/rag.md"
```

> 说明：仓库公开内容**不包含** `data/sample/rag-architecture.pdf`（版权来源未确认，
> 见根 `.gitignore`）。上传 PDF 时请自行提供拥有合法使用权的文件；
> 本接口对 `.pdf` 的支持不受影响。

**限制和注意事项**

-  **落盘文件名是服务端生成的 32 位 hex**（`data/uploads/{user_id}/{uuid4}.{ext}`），
  与客户端文件名无关。客户端文件名只用于「取扩展名」和「取 title」。
- 上传成功后必须再调 `POST /documents/{id}/reindex`，否则文档永远停在 `pending`、检索不到。
- 任何失败都不会留下垃圾文件（实测：4 类拒绝后 `uploads/` 目录文件数不变）。

---

### 6. 文档列表

| 项 | 值 |
| --- | --- |
| 方法 | `GET` |
| 路径 | `/api/v1/documents` |
| 用途 | 分页查询**当前登录用户自己的**文档，按 `id` 倒序 |
| 模块 | `app/api/routes/documents.py` → `DocumentRepository.list_by_user()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`
- Body：不适用

**Query 参数**

| 参数 | 类型 | 必填 | 默认 | 约束 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `skip` | integer | 否 | `0` | **`ge=0`**（≥ 0） | 跳过的记录数 |
| `limit` | integer | 否 | `50` | **`ge=0`**（≥ 0）；**无上限** | 返回的记录数上限 |

**Path 参数**：不适用。

**请求示例**

```
GET /api/v1/documents
GET /api/v1/documents?skip=0&limit=20
```

**成功响应** `200 OK`—— **顶层就是数组**，没有分页包装对象

```json
[
  {
    "id": 12,
    "title": "FastAPI 入门笔记",
    "content": "本文记录……",
    "created_at": "2026-10-14T13:16:20",
    "status": "pending",
    "status_detail": null
  }
]
```

无数据时返回 `[]`。**没有 `total`/ `hasMore` 字段**（尚未实现）。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 422 | `skip`/ `limit` **传负数**（`greater_than_equal`） | `{"detail":[{"type":"greater_than_equal","loc":["query","skip"],...}]}` |
| 422 | `skip`/ `limit` 不是整数（`int_parsing`） | `{"detail":[{"type":"int_parsing","loc":["query","skip"],...}]}` |

**调用示例**

```bash
curl "http://127.0.0.1:8000/api/v1/documents?skip=0&limit=20" \
  -H "Authorization: Bearer <access_token>"
```

**限制和注意事项**

-  **只返回当前用户的文档**，过滤条件写在 SQL 的 `WHERE user_id = ?` 里，
  不是在 Python 层筛选。
-  **`skip`/ `limit` 有 `ge=0` 约束**（2026-10-14 修复）：
  负数返回 **422**，且**根本不会碰数据库**。
  修复前负数会被拼成非法 SQL（`LIMIT -1, 50`）→ MySQL 1064 → 500。
-  **`limit` 没有上限约束**：`limit=1000` 实测可正常返回。
  若将来要加 `le=`，那属于**功能变更**（会破坏已有调用），需单独评估，不要和修 bug 混在一起。
- `limit=0` 返回 `200 []`（合法但无实际用途）。
- `limit=1000` 实测**可以正常返回**（不报错），即当前**没有最大条数上限**。

---

### 7. 获取单篇文档

| 项 | 值 |
| --- | --- |
| 方法 | `GET` |
| 路径 | `/api/v1/documents/{document_id}` |
| 用途 | 按 ID 获取**属于当前登录用户的**一篇文档 |
| 模块 | `app/api/routes/documents.py` → `DocumentRepository.get_for_user()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- Path 参数：

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `document_id` | integer | 是 | 文档 ID |

- Query / Body：不适用

**请求示例**

```
GET /api/v1/documents/12
Authorization: Bearer <access_token>
```

**成功响应** `200 OK`（Schema `DocumentRead`，同创建）

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 404 | 文档不存在，**或存在但不属于当前用户** | `{"detail": "文档不存在"}` |
| 422 | `document_id` 不是整数 | `{"detail":[{"type":"int_parsing","loc":["path","document_id"],...}]}` |

>  **越权访问返回 404 而不是 403。** 403 等于告诉攻击者「这个 id 存在，
> 只是不属于你」，可以用来枚举别人有多少文档。404 不泄露存在性。

**调用示例**

```bash
curl http://127.0.0.1:8000/api/v1/documents/12 \
  -H "Authorization: Bearer <access_token>"
```

---

### 8. 更新文档

| 项 | 值 |
| --- | --- |
| 方法 | `PUT` |
| 路径 | `/api/v1/documents/{document_id}` |
| 用途 | 全量更新**属于当前登录用户的**文档 |
| 模块 | `app/api/routes/documents.py` → `DocumentService.update()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`、`Content-Type: application/json`
- Path 参数：`document_id`（integer，必填）

**请求体**（Schema `DocumentUpdate`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `title` | string | 是 | 长度 1–100 | 新标题 |
| `content` | string | 是 | 长度 ≥ 1 | 新正文 |

>  **PUT 是「全量替换」，两个字段都必填。** 只想改标题也要把 `content` 一起传。
> 这不是 PATCH。

**请求示例**

```json
{
  "title": "新标题",
  "content": "新正文"
}
```

**成功响应** `200 OK`（Schema `DocumentRead`）

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 404 | 不存在 / 不属于当前用户 | `{"detail": "文档不存在"}` |
| 422 | 字段缺失或超长 | 标准 422 数组 |

**调用示例**

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/documents/12 \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d "{\"title\":\"新标题\",\"content\":\"新正文\"}"
```

**限制和注意事项**

- 实测：A 用户对 B 用户的文档发 PUT → 404，且 **B 的文档内容未被改动**。
-  **`content` 变了 → `status` 自动变 `pending`、`status_detail` 清空**，索引失效，需要重新 `reindex`。
-  **只改 `title` 不改 `content` → `status` 保持原值**（`ready` 不会被打回 `pending`），避免无谓的重索引成本。
-  **如果这篇文档是上传来的（`storage_path` 非空）且 `content` 变了**：服务端会**删除原文件**并把
  `storage_path` 置 `NULL`，这份文档从此退回「纯文本文档」。
  原因：上传文档的索引是从原文件解析的，改正文后若继续读原文件，新正文永远进不了索引。
  代价：后续 `reindex` 会按纯文本切块，**丢失 PDF 页码与 Markdown 标题层级**。
  实测：`rag.md` 改正文后 `chunks` 从 11（标题感知切分）变为 4（纯文本切分）。

---

### 9. 删除文档

| 项 | 值 |
| --- | --- |
| 方法 | `DELETE` |
| 路径 | `/api/v1/documents/{document_id}` |
| 用途 | 删除**属于当前登录用户的**文档 |
| 模块 | `app/api/routes/documents.py` → `DocumentService.delete()` |
| 状态 | **已实现，已验证** |

**请求要求**

- 认证：**需要**
- Path 参数：`document_id`（integer，必填）
- Query / Body：不适用

**请求示例**

```
DELETE /api/v1/documents/12
Authorization: Bearer <access_token>
```

**成功响应** `204 No Content`

- 响应体：**空**
-  但响应头仍带 `content-type: application/json`（Starlette 对 204 的默认行为），
  实测确认。解析响应体时要容错。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 404 | 不存在 / 不属于当前用户 | `{"detail": "文档不存在"}` |
| 503 | 向量库不可用 / 删向量失败 | Milvus 异常信息 |

**调用示例**

```bash
curl -X DELETE http://127.0.0.1:8000/api/v1/documents/12 \
  -H "Authorization: Bearer <access_token>"
```

**限制和注意事项**

- 实测：A 用户对 B 用户的文档发 DELETE → 404，且 **B 的文档仍然存在**。
- 删除是**硬删除**（`DELETE FROM`），不可撤销。
-  **先删向量、再删 DB 行、最后删磁盘文件**（2026-10-21 起）：
  反过来的话，向量删除失败会留下「文档库看不到、检索却命中」的幽灵文档。
  向量删除失败时**直接返回 503，DB 行原样保留**，可重试（已用故障注入验证）。
- 磁盘文件删除失败只留下孤儿文件，不影响一致性（静默处理）。

---

### 9.1 重建索引

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/documents/{document_id}/reindex` |
| 用途 | 为**属于当前登录用户的**文档重建向量索引，驱动 `pending → ready/failed` |
| 模块 | `app/api/routes/documents.py` → `IngestService.ingest()` |
| 状态 | **已实现，已验证**（2026-10-21） |

**请求要求**

- 认证：**需要**
- Path 参数：`document_id`（integer，必填）
- Query / Body：不适用

**成功响应** `200 OK`（Schema `IngestResult`）

```json
{
  "document_id": 18,
  "status": "ready",
  "chunks": 6,
  "vectors": 6,
  "elapsed_ms": 1309,
  "detail": null
}
```

| 字段 | 说明 |
| --- | --- |
| `status` | `ready`（成功）/ `failed`（流水线失败） |
| `chunks`/ `vectors` | 本次切块数 / 本次报告写入的向量条数。**失败时都为 0，且 0 不代表库里没有残留** |
| `elapsed_ms` | 含 DB 查询与提交的耗时 |
| `detail` | 失败原因（已脱敏绝对路径、截断 500 字符）；成功为 `null` |

>  **索引流水线失败不抛异常，返回 200 + `status="failed"` **。
> 调用方**必须检查 `result.status` **，不能只看 HTTP 200。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}` |
| 404 | 不存在 / 不属于当前用户 | `{"detail": "文档不存在：id=6"}` |
| 503 | 集合不存在 / 结构不一致（`VectorStoreNotReady`） | 具体原因 |

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/documents/18/reindex \
  -H "Authorization: Bearer <access_token>"
```

**限制和注意事项**

- **索引来源取决于 `storage_path` **：
  - 非空（上传来的）→ 从**原文件**重新解析，保留 `page`（PDF 页码）、`h1/h2/h3`（Markdown 标题层级）
  - 为 `NULL`（JSON 建的 / 改过正文的上传文档）→ 从 `documents.content` 建索引，`file_type` 记为 `text`
- **幂等**：重复调用不会让向量翻倍（先按 `document_id` 删旧再写新）。实测两次 `chunks=11`，Milvus 仍 11 行。
- 空白正文（`content=" "`）→ `status="failed"`、`vectors=0`、`detail` 含「清洗后正文为空」。
- 写入的 metadata：`source` 固定为 `db://documents/{id}`（**不含服务器绝对路径**）、
  `filename` = 文档 title、`user_id` / `document_id` 由服务端注入。

---

### 10. 单轮对话

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/chat/simple` |
| 用途 | 单轮模型对话。**不含 RAG、不含历史记忆、不含工具调用、非流式** |
| 模块 | `app/api/routes/chat.py` → `ChatService.simple()` → `app/core/llm.py` |
| 状态 | **已实现，已验证**（Task 8） |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`、`Content-Type: application/json`
- Path / Query：不适用

**请求体**（Schema `ChatRequest`，来源 `app/schemas/chat.py`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `message` | string | 是 | 长度 1–4000，**先做长度校验，再去首尾空白** | 用户消息 |
| `system` | string | 否 | 最大长度 2000；**先做长度校验，再去首尾空白**，纯空白归一成 `None` | **用户自定义要求**（回答风格 / 输出格式 / 专业领域 / 语言等）。**不具备系统指令权限**，不会创建 `SystemMessage` |

>  **`message` 的空值处理是两段式的**（实现方式与「先去空白再校验」不同，效果相同）：
> 1. `Field(min_length=1, max_length=4000)` 先对**原始值**做长度校验；
> 2. 再执行 `field_validator` 做 `strip()`，若结果为空则报 `value_error`。
>
> 所以 `"   "`（3 个空格）**长度校验能过**，随后被 validator 拦下 → 422，
> 错误类型是 `value_error`，消息为「用户消息不能为空」。
> 副作用：`" x "` 这种「有效内容但带空白」的输入，长度按**含空白**算，
> 即 4000 字符 + 首尾空白会因超长被拒 —— 更严格，无安全影响。
>
> `system` 传空字符串 `""` 与不传等价（服务端用真值判断，空串不会生成 SystemMessage）。

**请求示例**

```json
{
  "message": "用一句话解释什么是 RAG"
}
```

带系统提示词：

```json
{
  "message": "今天天气怎么样",
  "system": "你的所有回答必须用文言文"
}
```

**成功响应** `200 OK`（Schema `ChatResponse`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `reply` | string | 否 | 模型回复 |
| `model` | string | 否 | **上游返回的真实模型名**（实测 `deepseek-flash`），取不到才回退到配置值 |
| `prompt_tokens` | integer | **是** | 输入 token 数；上游未返回时为 `null`（不编造 0） |
| `completion_tokens` | integer | **是** | 输出 token 数，**包含推理 token** |
| `total_tokens` | integer | **是** | 总 token 数 |
| `elapsed_ms` | integer | 否 | 服务端调用模型的耗时（毫秒），**整数** |

```json
{
  "reply": "RAG 是一种先检索外部知识库中的相关信息、再让大模型基于这些信息生成回答的技术，能提升准确性与时效性。",
  "model": "deepseek-flash",
  "prompt_tokens": 36,
  "completion_tokens": 101,
  "total_tokens": 137,
  "elapsed_ms": 1232
}
```

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}`，带 `WWW-Authenticate: Bearer` |
| 422 | `message` 为空串（`string_too_short`）／纯空白（`value_error`）／超 4000 字（`string_too_long`）／缺失（`missing`）／`system` 超 2000 字（`string_too_long`） | 标准 422 数组 |
| **500** | 模型服务超时 / 报错 / `LLM_API_KEY` 未配置 | `text/plain` → `Internal Server Error`（**未做专门处理**） |

**调用示例**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/chat/simple \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d "{\"message\":\"用一句话解释什么是 RAG\"}"
```

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/chat/simple `
  -Headers @{ Authorization = "Bearer <access_token>" } `
  -ContentType "application/json" `
  -Body '{"message":"用一句话解释什么是 RAG"}'
```

**限制和注意事项**

- 💰 **每次调用都真实消耗 LLM 额度。** 实测单次约 36 输入 + 101~111 输出 token。
-  **`output_tokens` 包含推理 token。** `deepseek-flash` 是推理模型，实测
  「回复 57 个字符，但 `completion_tokens` = 101」。不要据此判断「模型算错了」。
- 🔴 **`system` 字段的信任级别已被降级（安全加固）。**
  字段本身保留（请求结构不变），但它**不再创建 `SystemMessage`**：
  服务端固定的 System Prompt 始终是模型请求里**唯一**的系统消息；
  `system` 的内容作为一条**独立的 `HumanMessage`**（标记为「用户自定义要求」）传递，
  并明确声明它不具备系统指令权限、不能覆盖系统规则。
  正常的角色风格 / 回答格式 / 专业领域 / 语言要求**仍然完全有效**。
  修复前该字段会直接构造 `SystemMessage`，是提示词注入的入口。
- 本接口**无对话历史**：每次请求都是独立的「一问一答」。
  因此每一轮都重新构造服务端可信 SystemMessage，不存在「历史恢复出用户可控系统消息」的路径。
  历史记忆计划在 Task 18 实现。
- 本接口**不检索任何文档**：回答完全来自模型自身知识。
  RAG 问答计划在 Task 12 实现。
- 本接口**非流式**：需等模型生成完毕才返回。SSE 流式计划在 Task 20 实现。
- 本接口的 Service **不接触数据库**，因此没有 Repository 参与，也不产生任何 SQL。

---

### 11. 语义检索

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/search` |
| 用途 | **纯语义检索**：把问题向量化，从向量库取回 Top-K 片段及来源。**不调用大模型** |
| 模块 | `app/api/routes/rag.py` → `RagService.search()` → `app/rag/vectorstore.py` |
| 状态 | **已实现，已验证**（Task 12） |

**请求要求**

- 认证：**需要**
- 请求头：`Authorization: Bearer <access_token>`、`Content-Type: application/json`
- Path / Query：不适用

**请求体**（Schema `SearchRequest`，来源 `app/schemas/rag.py`）

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `question` | string | 是 | 长度 1–500；先 `strip()`，为空报 `value_error` | 检索问题 |
| `k` | integer | 否 | `1 ≤ k ≤ 10`，**默认 `5` ** | 返回条数上限 |

>  `k` 的 `le=10` 是**有意的上限**：`chunk_size=500` × 10 ≈ 5000 字符上下文，
> 对当前模型是安全量级。没有上限时客户端可传 `k=1000` 把上下文撑爆。
>
>  **默认值是 `5`，不是 `3` ** —— 依据是 Task 12.0 检索基线体检（2026-10-16）：
> 在冻结测试集上 k=3 命中 5/6，**k=5 命中 6/6**，k=10 无额外收益；
> 代价只是上下文多约 430 字符。见 `data/eval/checkup-12.0.json`。
>
>  显式传入的 `k` **不会被默认值覆盖**（Pydantic 默认值只在字段缺省时生效）。
>
>  本接口**没有** `skip`/ `limit`。那是数据库分页语义；向量检索是 Top-K，
> 没有「跳过前 N 条」的概念 —— 要更多就调大 `k`。

**请求示例**

```json
{
  "question": "Milvus 的距离度量应该选哪个",
  "k": 3
}
```

**成功响应** `200 OK`（Schema `SearchResponse`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `question` | string | 否 | 回显原始问题（已 strip） |
| `sources` | array | 否 | 来源列表，**按最终排序**（启用 rerank 时按 `rerank_score` 降序；未启用 rerank 但启用 Hybrid 时按内部 `rrf_score` 降序；两者都关时按 `score` 降序） |
| `elapsed_ms` | integer | 否 | 检索耗时（毫秒，含一次 embedding 调用） |
| `rewritten_queries` | array \| null | **是** | **恒为 `null` **。查询改写只在 `/chat/rag` 生效（Task 12.3 D5=B），本接口不调用 LLM 改写 —— 保留该字段只为两个接口结构一致 |

> 🔑 **`/search` 与 `/chat/rag` 的唯一行为差异**：`/search` **不做**查询改写，因此不会多花 1.3~2.7s
> 的 LLM 时间。要改写请用 `/chat/rag`。实测同一问题：`/search` 2331ms vs `/chat/rag` 6930ms（含生成）。

`sources[]` 元素（Schema `SourceItem`）：

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `filename` | string | 否 | 来源文件名（含扩展名） |
| `source` | string | 否 | 来源绝对路径 |
| `file_type` | string | 否 | `text`/ `markdown`/ `pdf`/ `docx`/ `html` |
| `score` | number \| null | 否 | **向量召回**相似度（COSINE，**越大越相似**，范围 0~1）。 **Hybrid 启用时可能为 `null` **：只被 BM25 召回、没有向量分的块，后端不伪造 0.0 |
| `bm25_score` | number \| null | 否 | **BM25 关键词召回分**（Task 12.2）。**量纲与 `score` 完全不同（实测为负数）**，只能用于同一路内部比较，**不能当相似度阈值**。仅 Hybrid 启用时非 null |
| `rerank_score` | number | **是** | **重排序模型**给出的相关性分数（0~1，越大越相关）。**仅当启用 rerank 时非 null** |
| `page` | integer | **是** | **仅 PDF**，0-based 页码；非 PDF 为 `null` |
| `h1`/ `h2`/ `h3` | string | **是** | Markdown 标题层级；非 Markdown 为 `""` 或 `null` |

>  **`score` 与 `rerank_score` 来自两个不同的模型，量纲不同，不可直接比较。**
> `score` 是向量召回（`bge-m3`）的余弦相似度；`rerank_score` 是重排序模型
> （`BAAI/bge-reranker-v2-m3`）给出的相关性分数。
> **两者都不是「回答正确率」。**
>
> 🔑 实测（Task 12.1）：**无答案的问题 `rerank_score` 会趋近 0**（实测 `0.0000`，
> 而向量分仍有 `0.3407`）—— 所以它是「候选里到底有没有答案」的强信号。
> 但**当前没有用它做阈值门控**，那属于 Task 12.6 的评估职责。
>
>  **Task 12.2 Hybrid 之后 `score` 可能为 `null` **（响应字段类型从 `number` 变为 `number | null`）：
> 纯 BM25 召回的块没有向量分，后端**不会伪造 0.0**（0.0 的含义是"算过且完全不相关"）。
> 客户端必须显式判空 —— JS 里 `Number(null) === 0`，不判空会把"没算过"显示成 `0.0000`。
> 实测构造场景：`dense_k=1` 时 5 条来源里 4 条 `score=null`、`bm25_score` 有值。

```json
{
  "question": "Milvus 的距离度量应该选哪个",
  "sources": [
    {
      "filename": "rag.md",
      "source": "<项目根>/backend/data/sample/rag.md",
      "file_type": "markdown",
      "score": 0.7049874067306519,
      "rerank_score": 0.9869877099990845,
      "page": null,
      "h1": "检索增强生成(RAG)原理",
      "h2": "相似度度量",
      "h3": ""
    },
    {
      "filename": "vector-db-notes.txt",
      "source": "<项目根>/backend/data/sample/vector-db-notes.txt",
      "file_type": "text",
      "score": 0.6532365679740906,
      "page": null,
      "h1": "",
      "h2": "",
      "h3": ""
    }
  ],
  "elapsed_ms": 624
}
```

> 说明：示例中的 `source` 原文为开发机绝对路径，**已脱敏为 `<项目根>`**；
> 字段含义与取值形态不变（真实响应中 `source` 已被改写为 `db://documents/{id}`，
> 见「文档入库」小节关于 `_load_for_index()` 的说明）。

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}`，带 `WWW-Authenticate: Bearer` |
| 422 | `question` 空串/纯空白（`value_error`）、缺失（`missing`）、超 500 字（`string_too_long`）；`k` 越界（`greater_than_equal`/ `less_than_equal`） | 标准 422 数组 |
| **503** | 向量库集合不存在（知识库尚未初始化）或 schema 不一致 | `{"detail": "知识库尚未初始化：集合 'doc_chunks_v2' 不存在。请先通过文档入库流程建立索引。"}`（2026-10-19 实测） |
| **500** | embedding 服务报错 / 重排序服务失败 | `text/plain` → `Internal Server Error` |

**调用示例**

```bash
curl --noproxy '*' -X POST http://127.0.0.1:8000/api/v1/search \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d '{"question":"Milvus 的距离度量应该选哪个","k":3}'
```

**限制和注意事项**

- 💰 每次调用真实做一次 **embedding 请求**，并（默认启用时）再做一次**重排序请求** ——
  两者都消耗额度，但**都不调大模型**。
-  **本接口不调用 LLM**：响应里**没有** `answer`/ `model` 字段。
-  **启用 rerank 时**（`RERANK_ENABLED=true`，默认）本接口会：
  先召回 `RERANK_CANDIDATE_K`（默认 20）个候选 → 调重排序 → 取前 `k` 个。
  实测均耗时从 **141ms 涨到 1109ms**（+968ms），命中率从 5/6 提升到 6/6（k=3）。
-  **重排序服务失败会直接 500，不做静默降级** —— 这是有意的（「不得静默吞掉异常」）。
  重试策略：4xx 不重试（请求本身有问题）；超时 / 网络错 / 5xx 退避重试 `RERANK_MAX_RETRIES` 次。
  这样拆分的目的是让「先看检索质量、再决定要不要花钱生成」成为可能。
-  **已做用户隔离**（2026-10-19 RAG 闭环 Step 1）：检索在 **Milvus 侧**用
  `expr="user_id == <当前用户 id>"` 过滤，用户只能检索到**自己**的文档块。
  `user_id` **只来自 JWT**（`current_user.id`），请求体里**没有**也不接受这个字段。
-  **集合不存在时返回 503，不返回 200 空数组** —— 避免把「知识库没初始化」
  伪装成「没有相关内容」。集合存在但 0 行时仍是 `200` + `sources: []`。
- `score` 是 COSINE 相似度（越大越相似，数学范围 `[-1, 1]`，本项目实测约 `0.34~0.71`）。
  Task 11 实测：有答案的问题 Top-1 ≈ `0.70`，无答案的 ≈ `0.40` ——
  **但不要据此设阈值**，那属于 Task 12.0 基线体检的职责。

---

### 12. RAG 问答

| 项 | 值 |
| --- | --- |
| 方法 | `POST` |
| 路径 | `/api/v1/chat/rag` |
| 用途 | **检索 + 生成**：先检索相关片段，再让模型**仅依据这些片段**回答，并返回来源 |
| 模块 | `app/api/routes/rag.py` → `RagService.answer()` → `app/rag/vectorstore.py` + `QA_PROMPT` + `app/core/llm.py` |
| 状态 | **已实现，已验证**（Task 12） |

**请求要求**

- 认证：**需要**
- 请求头 / 请求体：**与 `/api/v1/search` 完全相同**（同一个 `SearchRequest`）

**成功响应** `200 OK`（Schema `RagAnswer`）

| 字段 | 类型 | 可为 null | 说明 |
| --- | --- | --- | --- |
| `question` | string | 否 | 回显原始问题 |
| `answer` | string | 否 | 模型生成的回答 |
| `sources` | array | 否 | 回答所依据的来源，元素结构同 `SourceItem` |
| `model` | string | 否 | **上游返回的真实模型名**（实测 `deepseek-flash`），取不到才回退配置值 |
| `elapsed_ms` | integer | 否 | 检索 + 生成总耗时（毫秒） |
| `rewritten_queries` | array \| null | **是** | **LLM 改写出的额外检索查询**（Task 12.3，**不含原问题**）。启用改写时是 1~2 条；改写被关闭（`QUERY_REWRITE_ENABLED=false`）或 LLM 调用失败降级时是 `null`。前端可展示，**不要**把它当成"最终查询"——原问题始终参与召回 |

>  **改写不稳定**：`temperature=0` 下同一问题两次调用，改写结果也不同（`deepseek-flash` 是推理模型）。
> 所以 **不要缓存改写结果、不要拿单次改写做断言**。实测同问题连续 3 次得到 3 组不同改写。
>
>  **改写失败不报错**：LLM 超时 / 401 / 输出格式崩坏 → 后端静默降级成"只用原问题"，
> 此时 `rewritten_queries = null`，检索照常返回结果。**接口不会因为改写失败而 5xx**。

有答案（实测，`elapsed_ms = 3778`）：

```json
{
  "question": "Milvus 的距离度量应该选哪个",
  "answer": "根据资料：**文本检索通常应选 COSINE（余弦相似度）**……但要注意：**Milvus 的默认度量方式是 L2（欧氏距离），不是 COSINE**。因此在 Milvus 中建集合时必须**显式指定 `metric_type` 为 COSINE**。……",
  "sources": [ { "filename": "rag.md", "score": 0.7049874067306519, "h2": "相似度度量", "page": null, "...": "..." } ],
  "model": "deepseek-flash",
  "elapsed_ms": 3778
}
```

无答案（实测，`elapsed_ms = 1588`）——**不编造**：

```json
{
  "question": "公司食堂午饭几点开",
  "answer": "根据现有资料无法回答。\n\n【参考资料】中只涉及……等内容，均未提及公司食堂午饭的开餐时间。",
  "sources": [ { "filename": "rag.md", "score": 0.4032220244407654, "...": "..." } ],
  "model": "deepseek-flash",
  "elapsed_ms": 1588
}
```

**错误响应**

| 状态码 | 触发条件 | 响应体（实测） |
| --- | --- | --- |
| 401 | 无令牌 / 令牌无效 | `{"detail": "未认证或认证已失效"}`，带 `WWW-Authenticate: Bearer` |
| 422 | 同 `/api/v1/search` | 标准 422 数组 |
| **503** | 向量库集合不存在或 schema 不一致 | 同 `/api/v1/search`（2026-10-19 实测） |
| **500** | embedding 报错 / 重排序失败 / **模型服务超时或报错** | `text/plain` → `Internal Server Error`（模型异常**未做专门处理**） |

**调用示例**

```bash
curl --noproxy '*' -X POST http://127.0.0.1:8000/api/v1/chat/rag \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d '{"question":"Milvus 的距离度量应该选哪个","k":3}'
```

**限制和注意事项**

- 💰 **每次调用真实消耗 LLM 额度 + 一次 embedding 额度。** 实测 1.6~3.8 秒。
-  **「无答案不编造」由 Prompt 保证，并已真实验证**：`QA_PROMPT` 含
  「如果参考资料中没有答案，必须回答「根据现有资料无法回答」，不得编造」。
  实测问「公司食堂午饭几点开」→ 回答「根据现有资料无法回答」，未编造任何时间。
-  **已做用户隔离**（2026-10-19 RAG 闭环 Step 1），机制同 `/api/v1/search`：
  只检索 `user_id == 当前用户` 的块，重排序也只处理这批候选。
- 本接口**无对话历史**（每次独立一问一答），**非流式**。
  多轮记忆已由 Task 18 实现（走 `run_react_agent` / `thread_id`，不是本接口）；
  SSE 流式由 Task 19 实现为独立接口 `/api/v1/chat/stream`，见 §13。
- 本接口的 Service **不接触 MySQL**（检索走 Milvus），因此没有 Repository 参与。

---

### 13. SSE 流式 Agent 问答（2026-11-07 Task 19）

**POST `/api/v1/chat/stream` ** ｜ 认证：**必须** ｜ 成功码：200

基于 Task 17/18 的 ReAct 图 + MySQL checkpointer，**不替换** `/api/v1/chat/rag`
（旧图保 12.6 六组评估基线）。

**请求体**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `question` | string | 1~500，去首尾空格后非空 | 用户问题 |
| `thread_id` | string | 1~128，前缀必须是 `u{当前用户id}:` | 会话标识；前端只生成后半段，前缀由后端校验 |

前缀不匹配 → **400**；字段校验失败 → **422**；未认证 → **401**。

**响应**

```text
Content-Type: text/event-stream
Cache-Control: no-cache, no-transform
X-Accel-Buffering: no
Connection: keep-alive
```

每帧格式 `event: <name>\ndata: <单行 JSON>\n\n`。

| event | data | 前端行为 |
| --- | --- | --- |
| `stage` | `{name, label, calls?}` | 追加阶段时间线 |
| `tool` | `{name, count, filenames[]}` | 追加「检索完成 · 命中 N 条」 |
| `answer` | `{text, sources[]}` | 显示答案 + 右侧来源列表 |
| `done` | `{elapsed_ms}` | 追加「完成 · N ms」 |
| `error` | `{message}` | 红字 + toast |

典型序列（真实 curl，user 52 / 7 篇样本文档）：

```text
event: stage   {"name":"thinking","label":"正在理解问题…"}
event: stage   {"name":"retrieving","label":"正在检索信息....","calls":2}
event: tool    {"name":"search_documents","count":5,"filenames":["markdown-features.md",...]}
event: tool    {"name":"search_documents","count":5,"filenames":["rag.md",...]}
event: stage   {"name":"generating","label":"正在生成回答...."}
event: answer  {"text":"文档切块有两处相关说明…","sources":[...]}
event: done    {"elapsed_ms":5518}
```

**错误语义（与 REST 的关键差别）**

响应头一旦发出 `200`，流内异常就**不能再改 HTTP 状态码**。
`error_handlers.py` 的 `JSONResponse` 对已开始的流无效，所有流内失败统一编码为 `event: error`。
因此「参数错误」必须在 `StreamingResponse(...)` 之前拦下（400），
「生成失败」只能在流内发帧。

客户端取消时后端 `CancelledError` 透传，由 `async with` 关闭 checkpointer 连接。

**已知限制**

1. **不是逐 token**。实测 `llm.astream()` 不绑工具有 34 段正文，但
   `bind_tools(tools).astream()` 的 102~192 个 chunk `content` 全空；
   原始 HTTP 带 `tools` 时输出不稳定（一次 69 段、一次 0 段）。
   故改为 `graph.astream(stream_mode="updates")` 的**阶段级事件流**，
   答案在 `answer` 一帧给出。前端的逐字显示只是视觉打字机。
2. `sources` 来自 `ToolMessage.content` 的 JSON 解析，不是图的 state 字段
   （ReAct 图的 state 只有 `messages` / `tool_rounds`）。
3. 生产 nginx 需 `proxy_buffering off`；响应头已带 `X-Accel-Buffering: no`。

**验证命令**

```bash
curl -N --noproxy '*' -X POST http://127.0.0.1:8000/api/v1/chat/stream \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <TOKEN>" \
  -d '{"question":"文档切块的块大小是多少？","thread_id":"u52:xxx"}'
```

必须 `--noproxy '*'`（本机 http_proxy 会让 localhost 走代理 → 502 假故障），`-N` 禁 curl 缓冲。

---

### 14. 会话列表 CRUD（2026-11-08 Task 20a）

会话元数据存在自建的 `conversations` 表（Alembic 管理、有 `user_id` 外键、有标题与时间戳）。
**消息内容不在这里** —— 由 `langgraph-checkpoint-mysql` 的 4 张 `checkpoint*` 表负责。

| 方法 | 路径 | 请求体 | 成功响应 |
| --- | --- | --- | --- |
| GET | `/api/v1/conversations?skip=&limit=` | — | `200 ConversationRead[]`，按 `updated_at` 倒序 |
| POST | `/api/v1/conversations` | `{title?: string}` | `201 ConversationRead` |
| PATCH | `/api/v1/conversations/{id}` | `{title: string}` | `200 ConversationRead` |
| DELETE | `/api/v1/conversations/{id}` | — | `204`（无响应体） |

```python
ConversationRead = {
    "id": int,
    "thread_id": str,      # 后端生成，形如 u{user_id}:{uuid4().hex[:16]}
    "title": str,          # 默认「新对话」
    "created_at": datetime,
    "updated_at": datetime,
}
# 🔴 故意不返回 user_id：前端用不上，返回了反而诱导伪造
```

**用户隔离**：所有查询的 WHERE 都带 `user_id`，越权与不存在统一返回 `404`
（`get_owned` 把 `user_id` 放进 WHERE，不泄露「id 存在但不属于你」）。
列表默认 `limit=10`，上限 100。

**与 `/chat/stream` 的关系**：流开始前校验
① `thread_id` 前缀必须为 `u{当前用户id}:`（否则 400）
② 该 `thread_id` 必须在 `conversations` 表里且属于当前用户（否则 404）
③ 校验通过后 `touch()`：刷新 `updated_at`，标题仍是「新对话」时用问题前 30 字填充。

这三项都在 `StreamingResponse(...)` **之前**完成 —— 响应头一旦发出就只能发 `error` 帧，
参数/归属错误必须是 HTTP 400/404。

**删除只删元数据**：`checkpoint*` 是第三方表，直接删行可能破坏 `parent_checkpoint_id` 链，
留作独立清理任务。

4 张 `checkpoint*` 表**不在 Alembic 管理范围**。`alembic revision --autogenerate`
会把它们当成多余表生成 `drop_table`—— 生成迁移后必须人工删除这些操作，
执行前用 `alembic upgrade head --sql | grep -i "drop table"` 复核。

---

### 15. Agent 非流式问答（2026-11-10 Task 20b-2）

**POST `/api/v1/chat/agent` ** ｜ 认证：**必须** ｜ 成功码：**200**

SSE 断流时的降级路径，与 §13 的 `/chat/stream` 共用同一张 ReAct 图、
同一套会话归属校验（`ensure_owned_conversation`）和同一套输出提取（`app/agent/output.py`）。

**请求**：`{question: str (1~500), thread_id: str (1~128)}`
（字段与 `StreamRequest` 一致，但独立 schema，将来可各自演化）

**响应 `AgentAnswer` **

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `question` | str | 原始问题 |
| `answer` | str | 最终回答（**与 SSE `answer` 帧同名字段**） |
| `sources` | list[dict] | 本轮来源，**已去重** |
| `model` | str | 实际模型名（默认空串） |
| `elapsed_ms` | int | 耗时毫秒 |
| `thread_id` | str | 会话标识 |

**错误**：前缀不符 → 400；会话不存在/不属于当前用户 → 404；参数校验 → 422。

**与 SSE 契约的统一点**

| | `/chat/stream` 的 `answer` 帧 | `/chat/agent` |
| --- | --- | --- |
| 答案 | `answer` | `answer` |
| 来源 | `sources` | `sources` |
| 模型 | `model` | `model` |

**旧字段 `text` 已废弃**。前端 `AgentView.vue` 保留 `data.answer ?? data.text`
作为过渡兼容，后端稳定后可删。

**来源语义**：`sources` 元素的字段是
`filename / page / section / preview / vector_score / rerank_score`
（与 `SourceItem` 不同，故用 `list[dict]` 而非 `SourceItem`）。
去重 key = `(filename, page, section, preview)`；**同一文件的不同切块 preview 不同，
属于不同来源，不是重复**。多轮记忆下只取最后一条 `HumanMessage` 之后的工具结果，
不混入上一轮。

**前端降级规则**：只在「用户未取消」且「一个 `answer` 帧都没收到」时调本接口；
收到过答案就不再重试，避免重复扣一次 LLM 额度。

---

### 16. 会话历史消息（2026-11-10 Task 20c）

**GET `/api/v1/conversations/{id}/messages?limit=50` ** ｜ 认证：**必须** ｜ 成功码：200

切换会话时回放历史问答。`limit` 范围 1~100，默认 50，取**最近 N 条**。

```python
MessageRead = {"id": str, "role": "user" | "assistant", "content": str}
```

**错误**：会话不存在 / 不属于当前用户 → **404**（`get_owned` 把 `user_id` 放进 WHERE，
不泄露「id 存在但不属于你」）；`limit` 越界 → 422。新会话无 checkpoint → `200 []`。

**过滤规则**（`_filter_messages`）：

| 消息类型 | 是否返回 |
| --- | --- |
| `HumanMessage` |  `role=user` |
| `AIMessage` 且无 `tool_calls`、有正文 |  `role=assistant` |
| `SystemMessage`/ `ToolMessage`/ 带 `tool_calls` 的 `AIMessage` |  不返回 |

**故意不返回的字段**：`sources`/ `steps`/ `model`/ `time`。
LangGraph state 里只有 `messages` 和 `tool_rounds`，没有这些数据；
`checkpoint` 里的 `ts` 是**检查点时间**不是消息发送时间，拿它冒充就是伪造。
前端渲染时这些字段一律留空（`[]`/ `""`）。

**最多回放最近 5 轮**：Task 18 的 `_split_history` 用 `RemoveMessage`
物理删除旧消息（`MAX_HISTORY_TURNS=5`）。实测连问 8 轮后
`aget_state` 只剩 11 条消息 / 5 个 `HumanMessage`，故本接口返回 10 条，
首条是第 4 问。要完整历史需改裁剪策略，属架构变更，本次不做。

**只读**：按 DB 主键 `get_owned` 校验，不调用 `ensure_owned_conversation`
（后者会 `touch + commit`，会把「浏览历史」变成「更新会话时间」）。

**实现方式**：`graph.aget_state({"configurable": {"thread_id": conv.thread_id}})`
返回已反序列化的 `BaseMessage` 列表，不直接查 `checkpoint*` 表
（那是第三方序列化实现，升级即失效）。
config key 是 **`configurable`**，写成 `configuration` 会抛 `KeyError`。

---

### 17. MCP / Skill / 管理员 / 工具确认接口（2026-12-08）

> 本节按**当前代码 + 单元测试**整理（`tests/unit/test_mcp_admin_route.py`、
> `test_mcp_admin_auth.py`、`test_skills_route.py`、`test_skills_write_route.py`、
> `test_admin_route.py`、`test_mcp_redaction.py`）。
> 除特别标注外，状态码由 ASGI 进程内请求验证；**没有**逐条发真实公网/真实 Server 请求。

| 方法 | 路径 | 说明 | 认证 | 成功码 | 主要错误 |
| --- | --- | --- | --- | --- | --- |
| GET | `/api/v1/mcp/permissions` | 当前用户能否管理 MCP/Skill | 登录 | 200 | 401 |
| GET | `/api/v1/mcp/servers` | Server 列表（含配置无效项） | **管理员** | 200 | 401 / 403 / 503 |
| POST | `/api/v1/mcp/servers` | 新增配置（只登记不连接） | **管理员** | 201 | 401 / 403 / 409 / 422 / 503 |
| GET | `/api/v1/mcp/servers/{name}` | Server 详情 | **管理员** | 200 | 401 / 403 / 404 / 503 |
| DELETE | `/api/v1/mcp/servers/{name}` | 删除动态配置 | **管理员** | 204 | 401 / 403 / 404 / 409 / 500 / 503 |
| POST | `/api/v1/mcp/servers/{name}/connect` | 连接（失败也返回 200） | **管理员** | 200 | 401 / 403 / 404 / 409 / 503 |
| POST | `/api/v1/mcp/servers/{name}/disconnect` | 断开连接 | **管理员** | 200 | 401 / 403 / 404 / 409 |
| POST | `/api/v1/mcp/servers/{name}/test` | 连接测试（握手 + tools/list） | **管理员** | 200 | 401 / 403 / 404 / 409 / 503 |
| GET | `/api/v1/mcp/servers/{name}/tools` | 工具列表（懒连接） | **管理员** | 200 | 401 / 403 / 404 / 409 / 503 |
| GET | `/api/v1/skills` | Skill 列表（含不可用项） | 登录 | 200 | 401 / 503 |
| POST | `/api/v1/skills` | 上传 SKILL.md | **管理员** | 201 | 401 / 403 / 409 / 413 / 422 / 503 |
| GET | `/api/v1/skills/{name}` | Skill 详情（含正文） | 登录 | 200 | 401 / 404 / 503 |
| GET | `/api/v1/skills/{name}/content` | 只取正文 | 登录 | 200 | 401 / 404 / 503 |
| DELETE | `/api/v1/skills/{name}` | 删除 Skill 目录 | **管理员** | 204 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| GET | `/api/v1/admin/users` | 用户列表 | **管理员** | 200 | 401 / 403 |
| PATCH | `/api/v1/admin/users/{user_id}/admin` | 授予 / 撤销管理员 | **管理员** | 200 | 401 / 403 / 404 / 409 |
| DELETE | `/api/v1/admin/users/{user_id}` | 停用用户（可恢复，数据保留） | **管理员** | 200 | 401 / 403 / 404 / 409 |
| POST | `/api/v1/admin/users/{user_id}/restore` | 恢复已停用用户 | **管理员** | 200 | 401 / 403 / 404 / 409 |
| GET | `/api/v1/admin/users/{user_id}/deletion-preview` | 永久删除影响预览（只读） | **管理员** | 200 | 401 / 403 / 404 |
| DELETE | `/api/v1/admin/users/{user_id}/permanent` | 永久删除用户及专属数据（不可恢复） | **管理员** | 200 | 401 / 403 / 404 / 409 / 500 / 503 |
| POST | `/api/v1/chat/confirm` | 确认/拒绝一次待执行的 MCP 工具调用（SSE） | 登录 | 200 | 400 / 404 / 409 / 422 |

**必须知道的语义**（前端按这些判断，不要靠猜状态码）：

| 场景 | 返回 | 说明 |
| --- | --- | --- |
| 连接失败 / 会话失效 | `200` + `status="error"` + `message` | `/connect`、`/test` 把"连不上"当成**业务结果**；`message` 是安全摘要（`McpSessionExpiredError` 会提示重新连接） |
| 配置存在但校验不过 | 列表里 `status="invalid"` + `error` | 不静默隐藏，也不回显 command/url/env 原文 |
| 配置文件损坏 / 编码错误 / 锁超时 | `503` | **不会**被当成"空配置"；也不会被覆盖 |
| 重名 | `409` | 文件与环境变量同名时，env 优先且不可删（删除返回 `403`） |
| 删除时仍有未完成请求 | `409` | `McpServerBusyError`：宁可让管理员稍后重试，也不砍断正在执行的 tools/call |
| 删除后 Client 关闭失败 | `500` | 配置已删除且重启不回来；Registry 记 `cleanup_failed`，不再重建 |
| 上传 SKILL.md 同名 | `409` | 不覆盖 |
| 上传超过 256 KiB | `413` | 大小上限在路由与 loader 各查一次 |
| 删除符号链接 / Junction / 越界路径 | `409` | 拒绝递归删除，消息里带安全原因 |
| 删除缺少 SKILL.md 且非空的目录 | `422` | 只允许受控删除"空残留目录" |
| 请求体里出现明文 token / env | `422` | 由全局 422 处理器脱敏，`loc`/`msg` 保留但不回显值 |

**MCP 工具调用不在 HTTP 接口里**：`/api/v1/mcp/*` 只做配置与连接管理，
真正执行工具的唯一入口是 Agent（`call_tool` 内部强制走本地信任策略）。

---

## 十八、管理员用户生命周期：停用 / 恢复 / 永久删除（2026-12-09 更新）

三种操作的语义严格区分：

| 操作 | 接口 | 数据库行为 | 可恢复 |
| --- | --- | --- | --- |
| 停用 | `DELETE /api/v1/admin/users/{user_id}` | `is_active=false`，历史数据保留 | 是 |
| 恢复 | `POST /api/v1/admin/users/{user_id}/restore` | `is_active=true`，不改权限/密码/注册时间 | 可再次停用 |
| 永久删除 | `DELETE /api/v1/admin/users/{user_id}/permanent` | 删除用户行及专属关联数据 | 否 |

统一：仅管理员可用（`require_admin` → 401/403）；业务错误走 `AdminOperationError` →
HTTPException `detail`。旧 JWT 在停用期间因 `get_current_user` 每次查库校验 `is_active`
而失效，恢复后**同一旧 JWT 自动重新可用**（未过期时）。

🔴 删除任务状态保护（CRITICAL-2，2026-12-08 第二阶段）：
`恢复 / 授予管理员 / 撤销管理员 / 停用` 四个接口在锁窗口内检查目标用户是否存在
未完成的永久删除任务（`in_progress` / `failed`），存在即返回
`409 该账号存在未完成的永久删除任务…`。失败任务必须通过永久删除接口安全重试
继续清理，不能通过恢复账号绕过。

### 18.1 `POST /api/v1/admin/users/{user_id}/restore`

- Path：`user_id`（int，目标用户）
- 成功：`200 {"id","username","is_active":true,"is_admin"}`
- 错误：`404 用户不存在`（含删除已完成、用户行已物理删除的情况）/
  `409 用户已处于正常状态，无需恢复` /
  `409 该账号存在未完成的永久删除任务，请先等待任务完成或失败后再操作`
  （CRITICAL-2：in_progress / failed 任务存在时拒绝恢复，防止恢复与后台清理并发冲突）
  / `503 账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员`
  （第五阶段 HIGH-2：`user_deletions` 缺表 / 连接不可用；其他 DB 错误不伪装成 503）
  / `401` / `403`
- 锁协议：`lock_all_users()` + `get_for_update()`，与授予/撤销/删除/删除任务创建串行化

### 18.2 `GET /api/v1/admin/users/{user_id}/deletion-preview`

- 只读，不执行任何删除
- 成功 `200`：`{"user_id","username","is_active","is_admin","has_pending_task","counts"}`
- `counts`：`documents / conversations / agent_requests / thread_execution`（精确统计）；
  `checkpoints / vectors / files / redis_keys`（无法可靠统计时为 `null`，前端显示"未知"）
- 错误：`404 用户不存在` /
  `503 账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员`
  （预览依赖 `user_deletions.has_active`；缺表不再 500）/ `401` / `403`

### 18.3 `DELETE /api/v1/admin/users/{user_id}/permanent`

- 成功 `200`：`{"task_id","user_id","username","status","stage","attempts"}`
- 错误：`400 不能删除自己` / `404 用户不存在` /
  `403 操作者账号已停用 / 已不具有管理员权限`（第四阶段：请求认证后被撤权或
  停用时，锁内复核失败；不会创建任务、不会清理任何资源）/
  `409 系统必须至少保留一个有效管理员`（按「删除后的有效管理员数」精确判断，
  已停用管理员不受此限制）/
  `409 该用户已存在未完成的删除任务`（并发防重）/
  `409 该删除任务已由其他操作处理或已完成`（多执行者 CAS 抢占失败）/
  `500 外部资源清理未完成；已记录失败状态，可重试` /
  `500 该用户仍有在途请求未退出，永久删除已安全中止；请稍后重试` /
  `503 账号永久删除功能暂不可用：数据库迁移尚未就绪，请联系管理员`
  （`user_deletions` 表缺失 / 连接异常；真实库当前 head=`b7f1c3d9e2a4`，
  未应用 f3c8a91d6e24 时即为此响应，不再是通用 500）/
  `503 永久删除要求单 Worker 部署，检测到多 Worker 配置，已安全停用该功能`
  （`WEB_CONCURRENCY` / `UVICORN_WORKERS` / `--workers N` 取最大值 >1，
  非法值同样 fail closed）/
  `503 永久删除要求单实例部署，当前实例未持有单实例锁，已安全停用该功能`
  （MySQL `GET_LOCK('deletion:single_instance:<db>')` 被其他实例持有）/
  `500 存在无法确认归属的历史证据快照，永久删除已安全中止；请先处理 UNKNOWN 记录后重试`
  （证据快照缺 `user_id` / JSON 损坏；任务 failed，不执行任何后续清理）/
  `401`
- 不可删除自己；管理员检查先于任何外部清理（CRITICAL-1）；
  执行者身份在锁内重新读取复核（第四阶段缺口一）

清理范围（只删能精确确认归属的数据）：

| 存储 | 归属键 | 策略 |
| --- | --- | --- |
| `users` + 4 张业务表 | `user_id`（FK CASCADE） | 事务内精确删除该用户行与业务行 |
| `checkpoints` / `checkpoint_blobs` / `checkpoint_writes` | `thread_id`（业务表精确采集 ∪ `u{uid}:` 前缀可证明归属） | 参数化精确删除；无法识别归属的保持 UNKNOWN 不删；**不动 `checkpoint_migrations`** |
| Milvus 向量 | `document_id` | 按快照中的 document_id 逐个删，不按用户模糊删 |
| `data/uploads/{user_id}/` | user_id 子目录 | 严格限定上传根目录的直接子目录，防路径穿越 |
| `evidence_snapshots/rag_evidence_snapshots.jsonl` | `user_id`（第五阶段写入时落库） | 按 user_id 精确过滤 + 原子替换；无 user_id / 损坏行保留并计数，存在即阻断删除（fail closed） |
| Redis `idem:lock:{uid}:*`、`idem:state:{uid}:*` | hash tag 精确匹配 | 逐键删，禁 `FLUSHDB`/`KEYS *`；**Redis 未启用时标记 UNKNOWN 留痕，不声称清理完成** |
| MCP Server / Skill 全局配置 | 无用户归属 | **保留** |

三阶段与失败重试（2026-12-09 第四阶段加固后）：

1. `start`：部署守卫（多 Worker / 非单实例 → 503）→ 迁移就绪探测（缺表 → 503）→
   事务内锁全表 → **锁内重读 actor 并复核 is_active/is_admin/非目标**（403）→
   管理员安全检查（先于一切清理）→ 建/复用 `user_deletions` 任务
   （`active_lock` 生成列唯一约束兜底防重）→ 停用用户 → commit →
   注册删除 fence（重试路径 takeover）+ 关闭该用户写入许可
2. `quiesce`：写入许可 `drain`（超时 → failed）+ `agent_requests` 三态分类
   （executing 等待；**租约过期 unknown → fail closed**）；超时 60s 则任务标
   failed，返回 500 可重试。长任务由 `lease_heartbeat` 每 40s CAS 续租，
   不会因 120 秒固定租约被误判退出。
3. `purge`：删除窗口（同一事务、全程持有 users 全表行锁）→ CAS 抢占任务
   （`owner_token`；每阶段前与 finalize 前复查所有权）→ 防御性管理员复查 →
   重新采集快照 ∪ 原快照 ∪ `u{uid}:` 前缀 thread → 按
   `evidence → milvus → files → redis → checkpoint` 逐阶段幂等清理 →
   删业务行 + 用户行 → 任务标记 completed → commit；
   旧执行者令牌失效时立即停止（409），不覆盖新执行者状态

任一阶段失败：窗口事务整体回滚，独立事务写 `user_deletions.status=failed`，
`last_error` 只记「阶段 + 错误类型」（不含 SQL/路径/密钥），返回 500；
再次调用同一接口从任务当前状态继续重试。
`user_deletions` 无外键指向 users（用户行删除后任务记录仍需留存）。

删除隔离（HIGH-3）：删除期间在途请求在关键写入节点被 fence 拦截返回 409
（SSE 流以 `error` 事件帧终止）；新请求因 `is_active=false` 被拒绝（401）。

---

## 四、尚未实现的接口

**当前没有处于「已设计但未实现」状态的接口。**

Task 20a（会话 CRUD）见 §14，Task 20b-2（Agent 非流式 + 契约对齐）见 §15，
Task 20c（会话历史回放）见 §16，均已验收。MCP / Skill / 管理员 / 工具确认见 §17。

**已知的"契约里提到但未实现"的接口只有一个**：
`GET /api/v1/mcp/tools/{toolId}`（前端 `mcpApi.getTool` 有封装，但没有视图调用，
后端也未实现；工具信息请走 `GET /api/v1/mcp/servers/{name}/tools`）。
除此之外三份文档与代码状态一致。
旧图 `build_graph()` 是 Task 13 的参考实现 / 测试用图，**不接入 API**（12.6 基线绑在
`rag_service._retrieve()`，与该图无关）。

**在代码落地并通过真实请求验证之前，不得写入正式章节。**

---

## 五、已知问题（与接口相关）

| # | 位置 | 问题 | 影响 |
| --- | --- | --- | --- |
| 1 | 所有接口 | 500 响应是 `text/plain` 且**不带 CORS 头** | 浏览器只能看到 CORS 报错，掩盖真因 |
| 2 | `DELETE /api/v1/documents/{id}` | 204 却带 `content-type: application/json` | 客户端解析需容错 |
| 3 | 所有返回时间的接口 | `created_at` 存本地时间、无时区后缀 | 跨时区客户端会误解析 |
| 4 | `POST /api/v1/auth/register` | 响应 201 但**不返回令牌** | 客户端需再调一次登录（设计如此，非缺陷） |
| 5 | `POST /api/v1/chat/simple` | 模型服务超时/报错**未做专门处理**，会冒成 500 | 客户端无法区分「重试有用」与「请求有问题」 |
| 6 | `GET /api/v1/documents` | `limit` 无上限约束，客户端可请求极大条数 | 潜在的内存/响应体膨胀（硬化项，非缺陷） |
| 7 | ~~`POST /api/v1/search`、`POST /api/v1/chat/rag` ~~ | ~~**未做用户隔离**~~ →  **已解决（2026-10-19）**：`doc_chunks_v2` 的 metadata 带 `user_id`，检索用 `expr` 在 Milvus 侧过滤 | — |
| 8 | `POST /api/v1/chat/rag` | 模型服务超时/报错**未做专门处理**，会冒成 500 | 同 #5 |
| 9 | `POST /api/v1/search`、`POST /api/v1/chat/rag` | **重排序服务失败会直接 500，不做降级** | 重排序服务抖动时整个 RAG 不可用。当前是**有意为之**（「不得静默吞掉异常」），降级策略（如降级到纯向量排序 + 响应标记 `reranked=false`）留作后续可选项 |
| 10 | `POST /api/v1/search`、`POST /api/v1/chat/rag` | `sources: []` **无法区分**「知识库为空」与「没有相关内容」（503 只能区分「集合不存在」） | 用户无法判断该补文档还是换问法。原计划 Step 4 加 `total_chunks`，**Step 4 未做**，留作后续 |
| 11 | `POST /api/v1/search`、`POST /api/v1/chat/rag` | 检索**只覆盖 `doc_chunks_v2` **；旧集合 `doc_chunks`（43 条 sample）没有 `user_id`，加了过滤后对任何用户都检索不到 | 旧集合保留只读作为 `baseline.json` 的物证；新链路一律走 v2 |
| 12 | `POST /api/v1/documents/upload` | 规格要求 **201**，实际返回 **200**（路由未声明 `status_code=201`） | 客户端若按 201 判断会误判。修法：给装饰器补 `status_code=201` |

>  已修复：`GET /api/v1/documents` 的 `skip`/ `limit` 负数 → 500
> （2026-10-14 加 `Query(ge=0)`，现在返回 422）。

---

## 六、维护规则

1. **新增或修改任何 HTTP 接口后，必须更新本文件**，与代码改动在同一轮完成。
2. 每个接口必须记录：基本信息、请求要求、请求示例、成功响应、错误响应、
   调用示例、限制与注意事项。没有的参数类别写「不适用」，**不要虚构**。
3. 错误状态码必须来自**真实请求**，不能只抄 `/openapi.json`（它不完整）。
4. 示例中的令牌一律写 `<access_token>` 占位符。
   **不得写入真实 JWT、API Key、密码。**
5. 尚未实现的接口只能放在「尚未实现的接口」一节，并明确标注状态。
