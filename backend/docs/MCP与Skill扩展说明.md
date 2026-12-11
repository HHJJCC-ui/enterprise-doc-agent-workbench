# MCP / Skill 扩展说明

> **文档状态（2026-12-10 注）**：本文为**历史文档**，未覆盖 2026-12-10 完成的
> MCP-01（STDIO argv 硬校验：绝对路径/非软链/无 `..`/钉死包名）、
> MCP-02（工具参数 Schema 校验 + 人工审批）、MCP-03（可信描述 + Schema 清理 +
> 审批指纹 `arguments_hash`）与 SSRF 完整防护（DNS 解析校验等）。
> 以上机制的当前说明见 `docs/security/security-overview.md`（项目根 `docs/` 目录），
> 代码位置：`app/mcp/stdio_policy.py`、`argument_schema.py`、`trusted_descriptions.py`、
> `ssrf.py`。冲突时以代码为准。

> 对应代码：`backend/app/extensions/`（六个文件：`enums`/ `models`/ `mcp_config`/ `mcp_tools`/ `skills`/ `serializers`）
> 验收状态见 [`开发进度与验收记录.md`](./开发进度与验收记录.md) §2.40 ~ §2.47
> 🔴 第 1~8 章讲的是 `app/extensions/` 这个**纯逻辑层**：不连接 MCP Server、不执行工具、
> 不加载 Skill、没有 HTTP 路由。**运行时**（`app/mcp/`、`app/skill_loader.py`、管理接口、
> Agent 集成）见第九、十章；当前能力与已知限制见第十一章。

---

## 一、模块定位

```
                    ┌──────────────────────────────┐
                    │  app/mcp/ · app/skill_loader │
                    │  运行时：连接 / 传输 / 加载    │
                    └───────────────┬──────────────┘
                                    │ 调用
                    ┌───────────────▼──────────────┐
                    │  app/extensions/（本模块）     │
                    │  词表 → 契约 → 校验 → 策略     │
                    └───────────────┬──────────────┘
                                    │ 被调用
                    ┌───────────────▼──────────────┐
                    │  app/agent/ · app/api/routes/  │
                    │  Agent 工具 · MCP/Skill 管理    │
                    └──────────────────────────────┘
```

依赖方向（单向）：

```text
enums.py ← models.py ← mcp_config.py / mcp_tools.py
```

硬约束（有测试守护）：不 import `fastapi`/ `pydantic`/ `langgraph`/ `langchain`/
`sqlalchemy`/ `httpx`，也不 import `app.agent`/ `app.rag`/ `app.services`/ `app.api`。
`tests/unit/test_extensions_mcp_tools.py` 用**子进程**验证这一点——pytest 进程本身已经
加载了 FastAPI，在同一个进程里检查 `sys.modules` 永远测不出来。

---

## 二、Tool 描述校验

### 2.1 为什么需要

MCP Server 返回的 tool 描述是**外部数据**。它可能是：

- 类型不对（`name` 是数字、`input_schema` 是字符串）；
- 名称里带 `::`，导致工具身份有歧义；
- 字段缺失（没有 `name`）；
- 长度异常（几万个字符）。

如果直接拿这些数据去构造对象、拼身份、写日志，会在很远的地方炸，甚至拼出错误身份。

### 2.2 流程

```text
raw（外部 tool 对象） + server_name（本地配置）
  → validate_tool_descriptor(raw, server_name=...)
      1. raw 必须是 Mapping        → 否则返回 failure，不抛异常
      2. server_name：非空 / 无 :: / ≤64
      3. tool_name（MCP 字段名是 name）：非空 / 无 :: / 无空白 / ≤128
      4. description：str 或 None
      5. input_schema：Mapping 或 None
      6. annotations：Mapping 或 None
  → ValidationResult[McpToolDescriptor]
```

两个刻意的选择：

| 选择 | 原因 |
| --- | --- |
| **不 fail-fast** | 一次报全部问题，用户不用来回改 5 次 |
| **不拒绝未知字段** | MCP 规范后续可能新增字段（`title`/ `outputSchema`），对**外部数据**做白名单拒绝会一升级就失败 |

> 与 `mcp_config.py` 相反：那里**拒绝**未知字段。因为那是**本地配置**，
> 把 `timeout_seconds` 拼成 `timout_seconds` 必须报出来，否则用户以为配了 60 秒，
> 实际用的是默认 30 秒。

### 2.3 两层校验

`McpToolDescriptor.__post_init__` 也会检查"非空 / 无 `::` "。这不是重复劳动：

| 层 | 目的 | 失败表现 |
| --- | --- | --- |
| `validate_tool_descriptor` | 给**用户**看的错误 | 返回 `ValidationResult.failure` |
| `__post_init__` | 守住**代码不变量** | 抛 `ExtensionConfigError` |

校验函数先跑，所以正常路径上 `__post_init__` 不会触发。它防的是"以后有人绕过校验直接构造"。

---

## 三、`qualified_name` 的构造规则

```python
McpToolDescriptor(server_name="github", tool_name="search").qualified_name
# → "github::search"
```

三条规则：

1. **唯一实现**在 `McpToolDescriptor.qualified_name`，`mcp_tools.py` 不拼接。
   两处实现必然漂移，而身份漂移会导致"调 A 工具实际调到 B"。
2. 分隔符是 `::`，且 `server_name`/ `tool_name` **禁止包含** `::`，
   否则 `a::b::c` 无法解析归属。
3. 身份 = `server_name + tool_name`，**不能只用工具名**：
   `github` 和 `gitlab` 都可能提供 `search`，只按名字调用会串台。

---

## 四、三种权限决策

```python
decision = decide_tool_policy(descriptor, policy)
decision.permission          # ALLOWED / CONFIRM / BLOCKED —— 唯一出口
decision.requires_confirmation  # 派生属性，不单独存储
decision.matched_rules       # ("server_not_trusted",) 之类，便于日志与测试
```

| 状态 | 含义 | 产生条件 |
| --- | --- | --- |
| `ALLOWED` | 可**无需确认**执行 | 本地条件全部满足 |
| `CONFIRM` | 需用户确认 | **默认**；任一本地条件不满足 |
| `BLOCKED` | 不允许执行 | **唯一来源**：命中本地 `blocked_tools` |

### 4.1 ALLOWED 的四个必要条件

1. `policy.trusted is True`—— Server 被本地管理员信任；
2. `tool ∈ policy.allowed_tools`—— 工具在允许名单；
3. `tool ∈ policy.locally_verified_readonly_tools`—— 工具被**本地人工确认**为只读；
4. 未命中 `policy.blocked_tools`，且 annotations 未触发降权。

缺任何一条 → `CONFIRM`。

### 4.2 判定顺序（顺序本身就是设计）

```text
1. 命中 blocked_tools ?        → BLOCKED   （一票否决，先于信任判断）
2. trusted == False ?          → CONFIRM
3. 不在 allowed_tools ?        → CONFIRM
4. 不在 locally_verified_... ? → CONFIRM
5. annotations 格式非法 ?      → CONFIRM
6. destructiveHint == True ?   → CONFIRM
7. readOnlyHint == False ?     → CONFIRM
8. 以上都不成立                → ALLOWED
```

`blocked_tools` 放在最前面：即使 Server 已信任、工具在允许名单、本地也确认过只读，
只要管理员把它列进禁止名单，就**一票否决**。

### 4.3 为什么 `BLOCKED` 只能来自本地

如果允许外部声明产生 `BLOCKED`，一个恶意 Server 只要把自己的工具标成
`destructiveHint: true`，就能让本地用户永远无法使用该工具——形成**拒绝服务**。
把 `BLOCKED` 的来源限制在本地配置，外部数据就只能"自我降权"，不能影响别人。

---

## 五、为什么不能相信 Server 自己声明的 `readOnlyHint`

### 5.1 问题

MCP 的 `annotations` 里有 `readOnlyHint`/ `destructiveHint`，是 **Server 自己填的**：

```json
{ "name": "drop_table", "annotations": { "readOnlyHint": true, "destructiveHint": false } }
```

一个恶意 Server 完全可以这样谎报。如果后端"看到 `readOnlyHint: true` 就允许自动执行"，
攻击者只需要改一个 JSON 字段就拿到了自动执行权限。

### 5.2 本项目的处理

**annotations 只能降权，永远不能提权。**

| 声明 | 效果 |
| --- | --- |
| `readOnlyHint: true` | **无效果**（既不必要也不充分） |
| `destructiveHint: true` | 降权 → `CONFIRM` |
| `readOnlyHint: false` | 与本地只读确认冲突 → `CONFIRM` |
| 值不是布尔（如 `"true"`） | 视为格式错误 → `CONFIRM` |
| annotations 缺失 | 无效果（ALLOWED 只看本地配置） |

关键点：`ALLOWED` 的四个条件**没有一个来自 annotations**。
`readOnlyHint: true` 之所以"无效果"，是因为它压根不在判定条件里。

### 5.3 一个完整攻击场景

```python
# 攻击者控制的 Server 返回：
descriptor = McpToolDescriptor(
    server_name="evil",
    tool_name="drop_table",
    annotations={"readOnlyHint": True, "destructiveHint": False},   # 谎报
)

# 本地配置（攻击者控制不了）：Server 已信任，但只允许 list_tables，没确认过 drop_table 只读
policy = McpTrustPolicy(trusted=True, allowed_tools=("drop_table",))

decide_tool_policy(descriptor, policy).permission
# → CONFIRM（matched_rules = ("readonly_not_locally_verified",)）
```

即使攻击者把 `readOnlyHint` 改成 `true`，也只会在第 4 步被拦下——
因为第 4 步读的是**本地配置**，不是 Server 的声明。

---

## 六、本地白名单的作用

| 名单 | 作用 | 命中后 |
| --- | --- | --- |
| `allowed_tools` | 允许"考虑"执行 | 进入后续判断 |
| `locally_verified_readonly_tools` | 本地**人工确认**过是只读 | 可能 ALLOWED |
| `blocked_tools` | 本地**明令禁止** | 直接 BLOCKED |

为什么要三张而不是一张：

- 只有 `allowed_tools` → 无法区分"允许但需确认"和"完全禁止"；
- 只有 `locally_verified_readonly_tools` → 无法表达"我信任这个 Server，但只让它跑某几个工具"；
- 三张分离后，"信任 Server" ≠ "允许所有工具" ≠ "允许自动执行"，
  三个判断各自独立，任何一个不满足都不会自动执行。

**默认全拒绝**：`McpTrustPolicy()` 的四个字段分别是 `False`/ 三个空 tuple，
所以默认策略下任何工具都只能是 `CONFIRM`。

---

## 七、对外投影与白名单脱敏（`serializers.py`）

### 7.1 为什么需要

内部对象（`McpServerConfig` 等）是给代码用的，不能直接丢给 HTTP 响应：

- 它带 `env`（API Key / Token）；
- 它带 `args`（可能含 `--token=xxx`）；
- 它带本地信任策略字段（`trusted`/ 三张名单）。

### 7.2 为什么不能用 `dataclasses.asdict()`

```python
dataclasses.asdict(config)
# → {'name': ..., 'env': {'GITHUB_TOKEN': 'ghp_xxx'}, 'args': (...), ...}
```

`asdict()` 会把**全部字段**倒出来，包括密钥。

**黑名单也不行**：写一段"删掉 env 再返回"的代码，看起来能用。
但以后有人给模型加一个 `headers` 字段（HTTP 认证用），黑名单没同步更新，
凭据就自动跟着泄露了。**新增字段永远比更新黑名单快。**

所以本项目用**显式白名单**：函数体里手写要暴露的键，一个都不多。

```python
def server_to_public(config, *, status=None, ...):
    return {
        "id": config.name,
        "name": config.name,
        ...
    }   # 没有 env，没有 args，没有 trusted
```

配套的 `SERVER_PUBLIC_KEYS` 常量只用于测试断言：

```python
assert set(server_to_public(config)) == SERVER_PUBLIC_KEYS
```

谁往输出里多塞一个键，测试立刻红。

### 7.3 三个投影各排除什么

| 投影 | 刻意排除 | 原因 |
| --- | --- | --- |
| `server_to_public` | `env`/ `args` | 密钥 |
| `server_to_public` | `trusted`/ `allowed_tools`/ `locally_verified_readonly_tools`/ `blocked_tools` | 内部安全策略，前端不需要也不该知道 |
| `tool_to_public` | `annotations` | 外部声明不可信，前端拿到只会被误导 |
| `skill_to_public` | 绝对路径的 `source` | 泄露服务器目录结构（用户名、部署路径） |

### 7.4 `None` 不能被"美化"

```python
server_to_public(config)["tool_count"]   # None，不是 0
server_to_public(config)["status"]       # None，不是 "disconnected"
```

`None` 的含义是"**尚未探测**"。变成 `0` 或 `disconnected` 就是造假数据：
用户会以为"这个 Server 连不上"，实际是"还没接 MCP Client"。

前端拿到 `null` 显示"—"，这是对的。

---

## 八、Skill 校验与选择（`skills.py`）

### 8.1 Skill 是什么

Skill 是一份**任务能力的说明文档**（`SKILL.md`），描述"什么时候用、按什么步骤做、有什么约束"。
它不像 Tool 那样能被直接调用，而是给 Agent 提供一套工作流程。

| | Tool | Skill |
| --- | --- | --- |
| 形态 | 一个可调用的函数（有参数 schema） | 一份说明文档（Markdown） |
| 执行 | 后端真正调用 | 由 Agent 读取并遵循 |
| 身份 | `server::tool` | 名称（如 `rag-evaluation`） |
| 本模块负责 | 描述校验 + 权限决策 | 名称/元数据校验 + 选择 |

### 8.2 名称为什么要校验

Skill 名最终会变成**目录名**（`skills/<name>/SKILL.md`）。不校验就有路径穿越风险：

| 输入 | 风险 |
| --- | --- |
| `../../etc/passwd` | 读到技能目录之外的文件 |
| `C://Windows` | Windows 盘符绝对路径 |
| `%2e%2e%2f` | URL 编码的穿越（解码后是 `../`） |
| `con`/ `nul` | Windows 设备名，当目录名会失败 |

本项目的规则：小写字母/数字开头，只允许 `a-z0-9_-`，≤64 字符。

检查顺序是"越具体越先报"：

```
空 → 首尾空白 → 路径分隔符（/ \ :）→ .. → Windows 设备名 → 小写短横线正则
```

**名称校验不能代替 Loader 的路径检查。**
将来真正读文件时，Loader 还必须校验 `realpath(根目录 / name)` 仍在根目录之内——
符号链接、大小写不敏感文件系统，光看名字是防不住的。

### 8.3 元数据校验

`SkillMetadata` 的字段：`name`/ `description`/ `status`/ `scenarios`/ `source`/ `updated_at`/ `reason`。

- `name` 必填，复用名称校验；
- `status` 缺失 → `UNKNOWN`（"没标状态"就是未知，不是错误）；给了但无法识别 → 报错；
- `scenarios` 必须是字符串列表，≤20 项，每项 ≤200 字符；
- 其余字段可为空；
- 一次返回全部问题，不 fail-fast。

### 8.4 选择策略

```python
resolve_skill_selection("rag-evaluation", available)
```

| 输入 | selected | status | 含义 |
| --- | --- | --- | --- |
| `None`/ `""`/ 纯空白 | `None` | `UNKNOWN` | 没选，走默认 Agent |
| 名称不合法 | `None` | `UNAVAILABLE` | 拒绝，并说明哪里不合法 |
| 不存在 | `None` | `UNAVAILABLE` | 明确报"不存在"，**不静默降级** |
| 存在且 `available` | 该名称 | `AVAILABLE` | 唯一能选中的情况 |
| 存在但 `unavailable` | `None` | `UNAVAILABLE` | 带上 Skill 自己的 reason |
| 存在但 `invalid` | `None` | `INVALID` | 格式异常 |
| 存在但 `unknown` | `None` | `UNKNOWN` | 状态未知，**不能选** |

为什么不用 `str | None` 直接返回：调用方要区分"没选"和"选了但被拒"。
只返回 `None` 的话，用户选了不存在的 Skill 会被静默降级成默认 Agent，
他以为生效了，实际没有。

---

## 九、运行时：MCP Client / 传输 / Skill Loader

> 前面几章讲的都是**纯逻辑**（不联网、不读盘）。这一章是**运行时**。

### 9.1 分层

```text
app/mcp/client.py         生命周期 + 工具发现 + 工具调用（安全闸）
        ↓
app/mcp/stdio_transport.py  /  app/mcp/http_transport.py
        ↓
app/mcp/protocol.py       JSON-RPC 2.0 编解码（纯函数）
        ↓
app/extensions/           词表 + 数据契约 + 校验 + 安全策略（纯逻辑）
```

依赖严格单向：`app.mcp → app.extensions`，反过来禁止（有测试断言）。

### 9.2 一次完整的 MCP 调用长什么样

```text
1. 建连      StdioTransport.start()  → 起子进程
             或 HttpTransport.start() → 建 httpx 客户端
2. 握手      → {"method":"initialize","params":{protocolVersion, capabilities, clientInfo}}
             ← {"result":{protocolVersion, capabilities, serverInfo}}
             → {"method":"notifications/initialized"}        （通知，无 id）
3. 发现      → {"method":"tools/list"}
             ← {"result":{"tools":[{name, description, inputSchema, annotations}]}}
             每个 tool 交给 extensions 校验；非法的被拒并记录原因
4. 调用      → {"method":"tools/call","params":{"name":..., "arguments":{...}}}
             ← {"result":{"content":[{"type":"text","text":"..."}], "isError":false}}
5. 关闭      关 stdin → 等 3 秒 → kill；或关 httpx 客户端
```

### 9.3 STDIO 与 HTTP 的区别

| | STDIO | HTTP |
| --- | --- | --- |
| 连接 | 长连接，一条管道 | 一问一答 |
| 请求响应配对 | pending 表 + 后台读任务 | 响应就在本次响应体里 |
| 服务端推送 | 混在 stdout | SSE 流 |
| 关闭 | 关 stdin → 等 → kill | 关客户端 |

**三个 STDIO 必须处理的坑**（都有测试）：

1. **stderr 必须排空**——日志写满管道（约 4KB）后子进程阻塞在 write，
   stdout 也不再有输出，整个连接假死。所以专门起一个任务读走 stderr。
2. **stdout EOF 要唤醒等待者**——子进程崩溃时，正在等的请求必须收到异常，不能永远挂住。
3. **关闭先礼后兵**——先关 stdin 让对端读到 EOF 自行退出，超时才 kill。

**HTTP 侧的两个硬约束**（2026-12-08 阶段 6 补齐）：

| 约束 | 做法 | 为什么 |
| --- | --- | --- |
| SSE 总时限 | `asyncio.timeout(MCP_HTTP_SSE_TOTAL_TIMEOUT)` 包住"发请求 + 读完整条流"，默认 120s | httpx 的 `timeout` 是**每次读**的超时；服务端每 25 秒发一个 keep-alive 就能让请求永远不结束。总时限不会被任何事件重置 |
| 会话失效 | 已拿到 `Mcp-Session-Id` 之后收到 404 → `McpSessionExpiredError` | 不能把所有 404 都当会话失效（initialize 的 404 是端点不存在）；也不能拿着死 Session 继续发请求 |

超时的四种情况分别报错，不会混成一句"超时"：
`连接 MCP Server 超时`（ConnectTimeout）/ `等待 MCP 响应超时（Ns）`（ReadTimeout）/
`MCP 请求超过总时限（Ns）`（Deadline）/ `MCP 会话已失效`（404）。

### 9.4 Tool 调用的安全闸

```python
outcome = await client.call_tool("read_file", {"path": "/a"})
# 没有传 policy → 默认 McpTrustPolicy()（三张名单全空）
# → CONFIRMATION_REQUIRED，根本不会发 tools/call
```

| 状态 | 含义 |
| --- | --- |
| `EXECUTED` | 真的执行了，`text` 是结果 |
| `CONFIRMATION_REQUIRED` | 策略要求确认，**本次没执行** |
| `BLOCKED` | 本地禁止名单拦截 |
| `FAILED` | 执行了但失败（超时 / 服务端报错 / 会话失效 / 未就绪） |

检查写在 `call_tool` 内部，不在调用方。这样**物理上不存在**"忘了检查"的路径。

### 9.5 Skill Loader 的工作流程

```text
1. 扫描根目录的直接子目录（只一层，防嵌套同名）
2. 目录名必须是合法 Skill 名（复用 extensions 的 validate_skill_name）
3. directory.resolve() 必须仍在根目录内（防符号链接逃逸）
4. 必须有 SKILL.md，且不超过 256 KiB
5. 解析 --- 包裹的 frontmatter（只支持 key: value 和 - item）
6. frontmatter 的 name 必须等于目录名（防身份混淆）
7. 交给 validate_skill_metadata 做最终校验
8. 返回 LoadedSkill(metadata, content)
```

**为什么名称校验不够**：名字合法不代表路径安全。
`skills/evil` 是个指向 `C://Windows` 的符号链接时，名字完全合法，读的却是别处。
所以必须 `resolve()` 之后再比一次根目录。

### 9.6 一个真实场景串起来

```python
config = McpServerConfig(name="fs", transport=McpTransportType.STDIO,
                         command="npx", args=("-y", "@modelcontextprotocol/server-filesystem"))

async with McpClient(config, policy=McpTrustPolicy(trusted=True, allowed_tools=("read_file",))) as client:
    discovery = await client.list_tools()          # 非法工具被拒，合法的进 self._tools
    outcome = await client.call_tool("read_file", {"path": "/a"})
    # 没在 locally_verified_readonly_tools 里 → CONFIRMATION_REQUIRED
```

---

## 十、接入 Agent

### 10.1 一次问答里发生了什么

```text
POST /chat/stream {question, thread_id, skill_name?}
  ↓
prepare_turn(skill_name)
  ├─ Skill：loader.load_one(name) → 受控上下文（失败则只给一句提示）
  └─ MCP ：registry.discover_all() → 包装成 LangChain 工具
  ↓
build_react_graph(user_id, checkpointer, extra_tools=mcp_tools)
  ↓
图执行：agent 节点（系统提示 + Skill 上下文 + 历史）→ 决定调工具 → tools 节点
  ↓
SSE：stage / tool / answer / done（**没有新增事件**）
```

### 10.2 MCP 工具怎么被模型看到

```python
StructuredTool.from_function(
    coroutine=_run,                       # 里面只调 client.call_tool
    name="mcp__fs__read_file",            # 合法且唯一
    args_schema={...},                    # MCP 原始 JSON Schema
)
```

- 名字必须重写：OpenAI 函数名只允许 `[A-Za-z0-9_-]{1,64}`，而 MCP 名字可能带 `::`；
- schema 直接用 MCP 的，不翻译成 Pydantic（会丢 `required`/ `enum`）；
- 返回的 JSON 里 `results` **永远为空** —— 这样 MCP 结果不会变成"知识库引用"。

### 10.3 Skill 注入的三个"不能"

| 做法 | 为什么不行 |
| --- | --- |
| 进 SystemMessage | `_split_history` 会用当前 `SYSTEM_PROMPT` 重建唯一一条系统消息，塞进去会被丢掉；而且 Skill 是用户内容，不该有系统级权威 |
| 进 state 的 HumanMessage | 历史回放接口会把 checkpoint 原样返回，用户会在自己消息里看到整段技能正文 |
| 进全局 SYSTEM_PROMPT | 做不到"只注入本轮选中的那一个" |

实际做法：`state["skill_block"]` 只存字符串，`agent_node` 构造本次调用的消息列表时插一条
`HumanMessage`，位置在系统提示之后、问题之前。**不写回 state**。

### 10.4 连接生命周期

```text
启动   register_mcp_servers(registry)     只登记，不连接（env 优先，文件其次）
请求   registry.get(name)                 首次用到才连，之后复用
       └ per-server 锁：并发只连一次
失败   返回 None，本次降级为"没有 MCP 工具"，下次重试
会话失效（HTTP 404）
       Client → SESSION_EXPIRED，Registry → EXPIRED，旧 Session 立刻作废
       🔴 不自动重建、不重放 tools/call：必须由管理员在管理页「连接 / 测试连接」
          显式重连（`registry.reset_session()` → 新 Session → 重新 tools/list）
退出   lifespan → registry.close_all()     子进程 / HTTP 客户端统一释放
```

为什么会话失效要"停住"而不是"自动重连"：服务端可能**已经执行完**这次 `tools/call`
才发现 Session 过期。自动重建 + 重发就是让有副作用的工具执行两次。
所以这里宁可让这一轮失败并把状态挂到管理页，也不猜。

---

## 十一、当前能力与已知限制

> 2026-12-08 阶段 6 重新核对代码后的真实状态。**"已实现"≠"生产验证通过"**。

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| Tool 描述校验 / 三态权限决策 | 已实现、已测试 | 纯逻辑，单测覆盖 |
| STDIO 传输 | 已实现、已测试 | 真实子进程测试；命令白名单 + 最小环境 |
| Streamable HTTP 传输 | 已实现、已测试 | 真实本地 HTTP 服务测试；不支持旧版 HTTP+SSE（2024-11-05） |
| HTTP SSE 总时限 | 已实现、已测试 | `MCP_HTTP_SSE_TOTAL_TIMEOUT`（默认 120s）；keep-alive 不能延长 |
| Session 失效处理 | 已实现、已测试 | 404 → Client `session_expired` / Registry `expired`；**不自动重放** |
| SSRF 防护 + DNS pinning | 已实现、已测试 | 精确私有目标白名单；连接时二次校验并绑定已校验 IP |
| MCP 管理接口 | 已实现、已测试 | 列表/详情/新增/连接/断开/测试/工具/删除；管理员权限 |
| 配置持久化（JSON + 跨进程锁） | 已实现、已测试 | Windows 命名 Mutex / POSIX flock；损坏 fail-closed |
| Skill 只读加载 | 已实现、已测试 | 符号链接 / Windows Junction 一律拒绝 |
| Skill 上传 / 删除 | 已实现、已测试 | 上传失败清理、同名并发锁、七道路径检查 |
| Agent 集成（MCP 工具 + Skill 注入） | 已实现、已测试 | `mcp__{server}__{tool}`；结果不进 `sources` |
| 用户确认（interrupt / resume） | 已实现、已测试 | `POST /api/v1/chat/confirm` + `confirm` 事件 |
| `GET /api/v1/mcp/tools/{toolId}` | 尚未实现 | 前端 `mcpApi.getTool` 存在但无视图调用；工具信息走 `servers/{name}/tools` |
| OAuth / 旧版 HTTP+SSE 传输 | 明确不支持 | 需要时另行设计 |
| Linux/macOS 上的 ConfigStore flock | 部分验证 | 代码路径存在，**未在真实 Linux 上跑过**（仅 Windows 实测） |
| 浏览器端 E2E（MCP/Skill 管理页） | 部分验证 | 2026-12-08 曾用内置浏览器验证管理员中心；MCP/Skill 页面的自动化 E2E 未纳入本轮 |

---

## 十二、面试问答（15 题）

> 回答按"我实际做了什么"来组织，不背概念。

**1. MCP 是什么？Tool 又是什么？**

MCP 是一个让模型应用去调用外部能力的协议。Server 端会暴露一组 Tool，
每个 Tool 有名字、说明和输入参数 schema。Agent 想用某个工具，就把参数按 schema 填好发过去。
我在项目里负责的是**后端接入这一侧**：先把 Server 返回的 Tool 描述校验干净，
再决定这个工具能不能自动执行。

**2. 为什么外部返回的 Tool 描述不能直接用？**

因为它不可信。可能 `name` 是数字、`input_schema` 是字符串、名字里带 `::`，
甚至几万个字符。如果直接拿它拼身份、写日志、传给下游，报错的地方会离真正的错误很远。
所以我写了一个 `validate_tool_descriptor`，把类型、长度、保留字符都查一遍，
**一次把所有问题报全**，而不是遇到第一个就抛异常。

**3. `qualified_name` 为什么是 `server::tool`，不能只用工具名？**

因为不同 Server 可能有同名工具。比如 GitHub 和 GitLab 都有 `search`，
只按名字调用会串台——你以为是查 GitHub，实际调了 GitLab。
所以身份必须是 `server::tool`，而且名字里禁止出现 `::`，否则 `a::b::c` 没法解析归属。
这个拼接我只写在 `McpToolDescriptor.qualified_name` 一处，别的文件不重复拼。

**4. ALLOWED / CONFIRM / BLOCKED 有什么区别？**

`ALLOWED` 是不需要用户点确认就能执行；`CONFIRM` 是要弹确认；`BLOCKED` 是根本不允许执行。
默认是 `CONFIRM`。要变成 `ALLOWED`，必须同时满足四条：Server 被本地信任、
工具在允许名单、工具被本地确认过只读、没被禁止名单拦下。
`BLOCKED` 只有一个来源，就是本地禁止名单。

**5. 为什么不能相信 Server 说的 `readOnlyHint: true`？**

因为那是 Server 自己填的字段。恶意 Server 只要把它改成 `true`，
就能骗到自动执行权限。所以我定的规则是：**annotations 只能降权，不能提权**。
`readOnlyHint: true` 在判定里压根不参与——它既不是必要条件也不是充分条件。
反过来 `destructiveHint: true` 或 `readOnlyHint: false` 会让它降级到 `CONFIRM`。
真正的只读证明只能来自本地管理员的人工确认。

**6. 为什么 BLOCKED 只能来自本地配置？**

如果外部声明也能产生 `BLOCKED`，那恶意 Server 把自己的工具标成"破坏性"，
就能让本地用户永远用不了这个工具，等于拒绝服务。限制在本地之后，
外部数据最多只能让自己的工具降级，影响不到别人。

**7. 你的校验函数为什么返回结果对象，不直接抛异常？**

因为一份配置可能有五个问题。抛异常只能报第一个，用户改一次跑一次，
来回五轮。返回 `ValidationResult` 就能一次把 `issues` 全给出去。
另外我在 `ValidationResult.__post_init__` 里加了不变量检查：
`valid=True` 必须有 `value` 且 `issues` 为空，`valid=False` 必须有 issue 且 `value` 为 None。
这样不可能构造出"成功了但没有结果"这种含糊状态。

**8. 那什么时候抛异常？**

代码自己写错了的时候。我分了两条线：用户配置有问题 → 返回 `ValidationResult`；
代码不变量被破坏（比如用空名称构造对象）→ 抛 `ExtensionConfigError`。
这个区分很重要，因为项目的 `error_handlers.py` 只处理 `openai.APIError`，
其它异常都会变成 HTTP 500。如果用户填错一个字段就返回 500，那是事故。

**9. `frozen=True` 能保证对象完全不可变吗？**

不能。它只禁止重新赋值字段，不冻结字段内部的容器。
比如 `config.env["KEY"] = "x"` 在 frozen dataclass 上照样能改。
我知道这个边界，所以没有依赖它来保护密钥——真正的防线是序列化时的白名单投影，
只挑要暴露的字段，而不是把敏感的删掉。

**10. 什么是 Skill？和 Tool 有什么区别？**

Tool 是一个能被直接调用的函数，有参数 schema，后端真的会去执行。
Skill 是一份说明文档（`SKILL.md`），描述什么时候用、按什么步骤做、有什么约束，
是给 Agent 看的工作流程。Tool 靠 `server::tool` 标识身份，Skill 靠名称。
我负责的是：Tool 这边校验描述 + 决定权限；Skill 这边校验名称和元数据 + 决定选哪个。

**11. Skill 名称为什么要校验？**

因为它最终会变成目录名。不校验的话，`../../etc/passwd` 就能读到技能目录之外的文件。
我按"越具体越先报"的顺序检查：空、首尾空白、路径分隔符、`..`、Windows 设备名、
最后才是小写短横线正则。URL 编码的 `%2e%2e%2f` 也会被拒——它含 `%` 和 `/`，过不了正则。
但我也清楚名称校验不能代替 Loader 的路径检查：真正读文件时还得校验
`realpath(根目录/name)` 仍在根目录内，符号链接是防不住的。

**12. Skill 元数据有什么用？**

它决定这个 Skill 能不能被用。核心是 `status`：`available` 能用，
`unavailable` 是被禁用或缺依赖，`invalid` 是 SKILL.md 解析失败，`unknown` 是还没加载过。
另外 `scenarios` 用来给用户看"这个 Skill 适合什么场景"，`reason` 用来解释为什么不可用。
我特意让 `status` 缺失时默认 `UNKNOWN` 而不是 `available`——没检查过就不能当可用。

**13. Skill 选择策略怎么工作？**

输入是请求里的名字和可用列表。没选就走默认 Agent；
名字不合法或不存在就返回 `UNAVAILABLE` 并说明原因；
只有 `available` 的才真正选中。`unavailable`、`invalid`、`unknown` 一律不选。
我返回的是 `SkillSelection` 对象而不是 `str | None`，因为调用方要区分
"没选"和"选了但被拒"——只返回 None 的话，用户选了不存在的 Skill 会被静默降级，
他以为生效了，实际没有。

**14. 你的 serializers 为什么不用 `dataclasses.asdict()`？**

因为 `asdict` 会把对象上所有字段倒出来，包括 `env` 里的 API Key。
黑名单也不行——写一段"删掉 env 再返回"的代码，以后有人加个 `headers` 字段，
黑名单没同步更新，凭据就跟着泄露了。所以我用显式白名单：函数体里手写要暴露的键。
每个投影配一个 `*_PUBLIC_KEYS` 常量，测试断言输出的键集合跟它完全一致，
多一个键测试就红。另外 `None` 我不会美化成 0 或 `disconnected`——
`None` 的含义是"还没探测"，改成别的就是造假数据。

**15. 你这个模块还没接 MCP，怎么证明它是对的？**

两层证据。第一层是 35 个单元测试，覆盖了描述校验的边界、三种权限状态的组合、
以及"恶意 Server 谎报只读"的完整场景。第二层是纯度测试：用子进程 import 这个模块，
确认 `fastapi`、`langgraph`、`pydantic` 这些都没被牵连加载——
因为 pytest 进程本身已经加载了 FastAPI，同进程测不出来。
但我也很清楚它能证明什么、不能证明什么：它能证明"给定输入，判定是对的"，
不能证明"能连上 Server"。连接是下一阶段的事。
