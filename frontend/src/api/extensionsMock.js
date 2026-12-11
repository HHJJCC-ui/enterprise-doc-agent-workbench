/**
 * 扩展能力（MCP / Skill）的**演示数据**。
 *
 * 🔴 严格边界：
 *    - 只有 `VITE_AGENT_EXTENSIONS_MOCK=true` 时才会被 api 层调用；
 *    - 默认 false，正式模式绝不启用，也**不会**在真实接口失败时回退到这里；
 *    - 这里的 connected / error 只是「用来把各种 UI 状态演示出来」的假状态，
 *      不代表任何真实 MCP 连接，也不执行任何工具。
 *
 * 数据形状刻意与《前端API接口约定.md》保持一致，
 * 这样归一化层（utils/extensions.js）在 mock 与真实模式下走的是同一条路径。
 */

/** 编译期常量：Vite 会把 import.meta.env.* 静态替换，生产构建里该值为 false。 */
// 🔴 必须写成 `import.meta.env.VITE_...` 的完整形式：
//    Vite 才会在构建期把它**静态替换**成字面量，生产包里 `if (MOCK_ENABLED)` 是死分支。
//    （写成 `import.meta.env?.X` 会绕过替换，导致 Mock 代码永远留在包里。）
//    本文件不会被 Node 端的纯逻辑断言导入，因此不需要兼容 `import.meta.env === undefined`。
export const MOCK_ENABLED =
  String(import.meta.env.VITE_AGENT_EXTENSIONS_MOCK ?? "").trim().toLowerCase() === "true";

const now = () => new Date().toISOString();

const SERVER_FILESYSTEM = {
  id: "mcp-filesystem",
  name: "filesystem",
  description: "本地文件读写与目录浏览，供 Agent 检索工作区内的资料。",
  transport: "stdio",
  status: "connected",
  tool_count: 3,
  enabled: true,
  updated_at: "2026-12-01T18:40:12+08:00",
  latency_ms: 12,
  command: "npx -y @modelcontextprotocol/server-filesystem",
  config_summary: {
    传输方式: "STDIO",
    启动命令: "npx -y @modelcontextprotocol/server-filesystem",
    工作目录: "/data/workspace",
    环境变量: "2 项（已脱敏）",
  },
};

const SERVER_GITHUB = {
  id: "mcp-github",
  name: "github",
  description: "读取仓库文件、Issue 与 Pull Request，用于代码库问答。",
  transport: "streamable_http",
  status: "connected",
  tool_count: 2,
  enabled: true,
  updated_at: "2026-12-01T18:41:03+08:00",
  latency_ms: 86,
  url: "https://mcp.example.com/github",
  config_summary: {
    传输方式: "Streamable HTTP",
    服务地址: "https://mcp.example.com/github",
    认证方式: "Bearer（已脱敏）",
  },
};

const SERVER_POSTGRES = {
  id: "mcp-postgres",
  name: "postgres",
  description: "只读查询业务库，用于统计类问题。",
  transport: "stdio",
  status: "error",
  tool_count: 0,
  enabled: false,
  updated_at: "2026-12-01T18:32:55+08:00",
  latency_ms: null,
  error: "连接超时：30s 内未收到握手响应",
  command: "npx -y @modelcontextprotocol/server-postgres",
  config_summary: {
    传输方式: "STDIO",
    启动命令: "npx -y @modelcontextprotocol/server-postgres",
    连接串: "postgresql://***@127.0.0.1:5432/app（已脱敏）",
  },
};

const SERVER_SLACK = {
  id: "mcp-slack",
  name: "slack",
  description: "读取频道消息（尚未配置凭据）。",
  transport: "streamable_http",
  status: "disconnected",
  tool_count: null,
  enabled: false,
  updated_at: "",
  latency_ms: null,
  url: "https://mcp.example.com/slack",
  config_summary: {
    传输方式: "Streamable HTTP",
    认证方式: "未配置",
  },
};

const TOOL_READ_FILE = {
  id: "tool-read-file",
  name: "read_file",
  description: "读取指定路径的文件内容，返回纯文本。",
  server_id: "mcp-filesystem",
  server_name: "filesystem",
  permission: "read_only",
  requires_confirmation: false,
  input_schema: {
    type: "object",
    properties: {
      path: { type: "string", description: "相对工作区的文件路径" },
      encoding: {
        type: "string",
        description: "文件编码",
        enum: ["utf-8", "gbk"],
        default: "utf-8",
      },
      max_bytes: { type: "integer", description: "最多读取的字节数", minimum: 1, maximum: 1048576 },
    },
    required: ["path"],
  },
};

const TOOL_LIST_DIR = {
  id: "tool-list-dir",
  name: "list_directory",
  description: "列出目录下的文件与子目录。",
  server_id: "mcp-filesystem",
  server_name: "filesystem",
  permission: "read_only",
  requires_confirmation: false,
  input_schema: {
    type: "object",
    properties: {
      path: { type: "string", description: "目录路径" },
      recursive: { type: "boolean", description: "是否递归列出", default: false },
    },
    required: ["path"],
  },
};

const TOOL_WRITE_FILE = {
  id: "tool-write-file",
  name: "write_file",
  description: "写入文件内容（会覆盖同名文件）。",
  server_id: "mcp-filesystem",
  server_name: "filesystem",
  permission: "write",
  requires_confirmation: true,
  input_schema: {
    type: "object",
    properties: {
      path: { type: "string", description: "目标文件路径" },
      content: { type: "string", description: "写入的正文" },
    },
    required: ["path", "content"],
  },
};

const TOOL_SEARCH_CODE = {
  id: "tool-search-code",
  name: "search_code",
  description: "在仓库内按关键词搜索代码。",
  server_id: "mcp-github",
  server_name: "github",
  permission: "read_only",
  requires_confirmation: false,
  input_schema: {
    type: "object",
    properties: {
      query: { type: "string", description: "搜索关键词" },
      repo: { type: "string", description: "仓库全名，如 owner/name" },
      language: { type: "string", description: "限定语言", enum: ["python", "javascript", "vue"] },
    },
    required: ["query", "repo"],
  },
};

const TOOL_CREATE_ISSUE = {
  id: "tool-create-issue",
  name: "create_issue",
  description: "在指定仓库创建 Issue。",
  server_id: "mcp-github",
  server_name: "github",
  permission: "write",
  requires_confirmation: true,
  input_schema: {
    type: "object",
    properties: {
      repo: { type: "string", description: "仓库全名" },
      title: { type: "string", description: "Issue 标题" },
      body: { type: "string", description: "Issue 正文" },
      labels: {
        type: "array",
        description: "标签列表",
        items: { type: "string" },
      },
    },
    required: ["repo", "title"],
  },
};

const TOOLS = {
  "mcp-filesystem": [TOOL_READ_FILE, TOOL_LIST_DIR, TOOL_WRITE_FILE],
  "mcp-github": [TOOL_SEARCH_CODE, TOOL_CREATE_ISSUE],
  "mcp-postgres": [],
  "mcp-slack": [],
};

const SKILL_RAG_EVAL = {
  name: "rag-evaluation",
  description: "对 RAG 检索与回答做离线评测，产出命中率、MRR 与失败样本清单。",
  status: "available",
  source: "skills/rag-evaluation/SKILL.md",
  updated_at: "2026-11-28T10:12:00+08:00",
  scenarios: ["评测集回归", "检索参数对比", "回答质量抽检"],
  steps: [
    "确认评测集与基线版本，记录 baseline 的 hit / MRR。",
    "按参数分组运行检索，逐组统计命中与排名。",
    "对比基线，标出提升与回退的样本。",
    "把失败样本按「未召回 / 召回但排序低 / 召回但答错」分类。",
  ],
  constraints: ["不得修改评测集与 Gold 标签", "每次只改一个变量", "结论必须附样本清单"],
  tools: ["read_file", "search_code"],
  outputs: ["对比表格（分组 × hit / MRR）", "失败样本清单", "一句话结论"],
  notes: ["样本量小于 20 时不要下结论"],
  content: [
    "# RAG 效果评测",
    "",
    "## 适用场景",
    "",
    "当你需要判断「某个检索改动到底有没有用」时使用本 Skill。",
    "",
    "## 工作步骤",
    "",
    "1. 确认评测集与基线版本，记录 baseline 的 hit / MRR。",
    "2. 按参数分组运行检索，逐组统计命中与排名。",
    "3. 对比基线，标出提升与回退的样本。",
    "4. 把失败样本按「未召回 / 召回但排序低 / 召回但答错」分类。",
    "",
    "## 执行约束",
    "",
    "- 不得修改评测集与 Gold 标签。",
    "- 每次只改一个变量。",
    "- 结论必须附样本清单。",
    "",
    "## 工具使用建议",
    "",
    "`read_file` 读取评测集；`search_code` 定位检索实现。",
    "",
    "## 输出要求",
    "",
    "| 分组 | hit | MRR | 变化 |",
    "| --- | --- | --- | --- |",
    "| baseline | 6/7 | 0.81 | — |",
    "",
    "## 注意事项",
    "",
    "> 样本量小于 20 时不要下结论。",
  ].join("\n"),
};

const SKILL_INGEST = {
  name: "document-ingest",
  description: "按统一规范把文档入库并建立索引，处理编码与切块异常。",
  status: "available",
  source: "skills/document-ingest/SKILL.md",
  updated_at: "2026-11-20T16:05:00+08:00",
  scenarios: ["批量导入", "索引失败排查"],
  steps: ["校验扩展名与大小", "解析正文并检查编码", "按语义切块", "写入向量库并回读校验"],
  constraints: ["单文件不超过 20 MiB", "解析后正文不超过 1 MiB"],
  tools: ["read_file", "write_file"],
  outputs: ["入库结果清单", "失败原因分组"],
  notes: [],
  content: [
    "# 文档入库规范",
    "",
    "## 适用场景",
    "",
    "批量导入或索引失败排查。",
    "",
    "## 工作步骤",
    "",
    "1. 校验扩展名与大小。",
    "2. 解析正文并检查编码。",
    "3. 按语义切块。",
    "4. 写入向量库并回读校验。",
    "",
    "## 执行约束",
    "",
    "- 单文件不超过 20 MiB。",
    "- 解析后正文不超过 1 MiB。",
  ].join("\n"),
};

const SKILL_LEGACY = {
  name: "legacy-report",
  description: "旧版周报生成流程（依赖已下线的模板服务）。",
  status: "unavailable",
  source: "skills/legacy-report/SKILL.md",
  updated_at: "2026-09-02T09:00:00+08:00",
  reason: "依赖的模板服务已下线，等待迁移",
  scenarios: ["周报生成"],
  steps: [],
  constraints: [],
  tools: [],
  outputs: [],
  notes: [],
  content: "",
};

const SKILL_BROKEN = {
  name: "broken-skill",
  description: "（解析失败）",
  status: "invalid",
  source: "skills/broken-skill/SKILL.md",
  updated_at: "",
  reason: "SKILL.md 缺少必填的 name 字段",
  scenarios: [],
  steps: [],
  constraints: [],
  tools: [],
  outputs: [],
  notes: [],
  content: "",
};

const SKILLS = [SKILL_RAG_EVAL, SKILL_INGEST, SKILL_LEGACY, SKILL_BROKEN];

const SERVERS = [SERVER_FILESYSTEM, SERVER_GITHUB, SERVER_POSTGRES, SERVER_SLACK];

/* ==================== mock 接口（形状与真实后端一致） ==================== */

const delay = (ms = 260) => new Promise((resolve) => setTimeout(resolve, ms));

export async function mockListMcpServers() {
  await delay();
  const items = SERVERS.map((s) => ({ ...s }));
  const connected = items.filter((s) => s.status === "connected").length;
  const toolCount = items.reduce((sum, s) => sum + (Number(s.tool_count) || 0), 0);
  return { items, summary: { total: items.length, connected, tool_count: toolCount } };
}

export async function mockGetMcpServer(id) {
  await delay(180);
  const found = SERVERS.find((s) => s.id === id);
  if (!found) {
    const err = new Error("MCP Server 不存在（404）");
    err.status = 404;
    throw err;
  }
  return { ...found, tools: TOOLS[id] || [] };
}

export async function mockTestMcpServer(id) {
  await delay(900);
  const found = SERVERS.find((s) => s.id === id);
  if (!found) {
    const err = new Error("MCP Server 不存在（404）");
    err.status = 404;
    throw err;
  }
  // 演示：只把「原本就是 connected」的当作测试通过，其余如实返回失败
  if (found.status === "connected") {
    return { status: "connected", latency_ms: 42, message: "握手成功（演示数据）", checked_at: now() };
  }
  if (found.status === "error") {
    return { status: "error", latency_ms: null, message: found.error || "连接失败", checked_at: now() };
  }
  return { status: "disconnected", latency_ms: null, message: "未配置凭据（演示数据）", checked_at: now() };
}

export async function mockListMcpTools(serverId) {
  await delay(200);
  return { items: (TOOLS[serverId] || []).map((t) => ({ ...t })) };
}

export async function mockGetMcpTool(toolId) {
  await delay(160);
  const all = Object.values(TOOLS).flat();
  const found = all.find((t) => t.id === toolId);
  if (!found) {
    const err = new Error("Tool 不存在（404）");
    err.status = 404;
    throw err;
  }
  return { ...found };
}

export async function mockListSkills() {
  await delay();
  return { items: SKILLS.map((s) => ({ ...s })) };
}

export async function mockGetSkill(name) {
  await delay(180);
  const found = SKILLS.find((s) => s.name === name);
  if (!found) {
    const err = new Error("Skill 不存在（404）");
    err.status = 404;
    throw err;
  }
  return { ...found };
}

export async function mockGetSkillContent(name) {
  await delay(180);
  const found = SKILLS.find((s) => s.name === name);
  if (!found) {
    const err = new Error("Skill 不存在（404）");
    err.status = 404;
    throw err;
  }
  return { name, content: found.content || "" };
}
