/**
 * MCP / Skill 扩展能力的纯逻辑层（无 Vue、无 fetch、无副作用）。
 *
 * 为什么单独抽出来：
 *   1. 状态枚举与归一化规则必须全站一致 —— 页面各自写一套必然漂移；
 *   2. 这些函数是纯函数，可以在 Node 里直接跑断言，不依赖浏览器；
 *   3. 🔴 归一化的第一原则是「不认识就是 unknown」，绝不把缺失字段猜成 connected。
 */

/* ==================== MCP 连接状态 ==================== */

export const MCP_CONNECTION_STATUS = Object.freeze({
  CONNECTED: "connected",
  DISCONNECTED: "disconnected",
  CONNECTING: "connecting",
  ERROR: "error",
  INVALID: "invalid",
  UNKNOWN: "unknown",
});

/** 状态 -> 展示文案 / 徽标色调。tone 与 StatusBadge 的取值一致。 */
export const MCP_CONNECTION_META = Object.freeze({
  connected: { label: "已连接", tone: "ok" },
  disconnected: { label: "未连接", tone: "" },
  connecting: { label: "连接中", tone: "warn" },
  error: { label: "连接异常", tone: "bad" },
  invalid: { label: "配置无效", tone: "bad" },
  unknown: { label: "状态未知", tone: "warn" },
});

/**
 * 后端状态字符串归一化。
 *
 * 🔴 只做「同义值收敛」，不做任何推断：没有值、空值、无法识别的值
 *    一律返回 unknown，绝不默认成 connected。
 */
export function normalizeConnectionStatus(raw) {
  const v = String(raw ?? "").trim().toLowerCase();
  if (!v) return MCP_CONNECTION_STATUS.UNKNOWN;
  if (["connected", "ok", "up", "healthy", "online", "ready"].includes(v)) {
    return MCP_CONNECTION_STATUS.CONNECTED;
  }
  if (["disconnected", "down", "offline", "closed", "not_connected", "idle"].includes(v)) {
    return MCP_CONNECTION_STATUS.DISCONNECTED;
  }
  if (["connecting", "pending", "handshaking"].includes(v)) {
    return MCP_CONNECTION_STATUS.CONNECTING;
  }
  if (["invalid", "config_error", "misconfigured"].includes(v)) {
    return MCP_CONNECTION_STATUS.INVALID;
  }
  if (["error", "failed", "failure", "timeout", "unhealthy", "exception"].includes(v)) {
    return MCP_CONNECTION_STATUS.ERROR;
  }
  return MCP_CONNECTION_STATUS.UNKNOWN;
}

export function connectionMeta(status) {
  return MCP_CONNECTION_META[status] || MCP_CONNECTION_META.unknown;
}

/* ==================== MCP 传输方式 ==================== */

export const MCP_TRANSPORT = Object.freeze({
  STDIO: "stdio",
  HTTP: "http",
  UNKNOWN: "unknown",
});

export const MCP_TRANSPORT_LABEL = Object.freeze({
  stdio: "STDIO",
  http: "Streamable HTTP",
  unknown: "未知传输",
});

export function normalizeTransport(raw) {
  const v = String(raw ?? "").trim().toLowerCase().replace(/\s+/g, "_");
  if (!v) return MCP_TRANSPORT.UNKNOWN;
  if (v === "stdio") return MCP_TRANSPORT.STDIO;
  if (["http", "streamable_http", "streamable-http", "streamablehttp", "sse"].includes(v)) {
    return MCP_TRANSPORT.HTTP;
  }
  return MCP_TRANSPORT.UNKNOWN;
}

export function transportLabel(raw) {
  return MCP_TRANSPORT_LABEL[normalizeTransport(raw)] || MCP_TRANSPORT_LABEL.unknown;
}

/* ==================== Tool 权限 ==================== */

export const TOOL_PERMISSION = Object.freeze({
  ALLOWED: "allowed",
  CONFIRM: "confirm",
  BLOCKED: "blocked",
  UNKNOWN: "unknown",
});

export const TOOL_PERMISSION_META = Object.freeze({
  allowed: { label: "允许调用", tone: "ok" },
  confirm: { label: "需确认", tone: "warn" },
  blocked: { label: "已禁用", tone: "bad" },
  unknown: { label: "权限未知", tone: "" },
});

export function normalizeToolPermission(raw) {
  const v = String(raw ?? "").trim().toLowerCase();
  if (!v) return TOOL_PERMISSION.UNKNOWN;
  if (["allowed", "allow", "read", "readonly", "read_only", "safe"].includes(v)) {
    return TOOL_PERMISSION.ALLOWED;
  }
  if (["confirm", "ask", "requires_confirmation", "needs_confirmation", "write"].includes(v)) {
    return TOOL_PERMISSION.CONFIRM;
  }
  if (["blocked", "deny", "denied", "disabled", "forbidden"].includes(v)) {
    return TOOL_PERMISSION.BLOCKED;
  }
  return TOOL_PERMISSION.UNKNOWN;
}

export function toolPermissionMeta(status) {
  return TOOL_PERMISSION_META[status] || TOOL_PERMISSION_META.unknown;
}

/* ==================== Skill 可用性 ==================== */

export const SKILL_AVAILABILITY = Object.freeze({
  AVAILABLE: "available",
  UNAVAILABLE: "unavailable",
  INVALID: "invalid",
  UNKNOWN: "unknown",
});

export const SKILL_AVAILABILITY_META = Object.freeze({
  available: { label: "可用", tone: "ok" },
  unavailable: { label: "不可用", tone: "" },
  invalid: { label: "格式异常", tone: "bad" },
  unknown: { label: "状态未知", tone: "warn" },
});

export function normalizeSkillAvailability(raw) {
  const v = String(raw ?? "").trim().toLowerCase();
  if (!v) return SKILL_AVAILABILITY.UNKNOWN;
  if (["available", "ok", "enabled", "ready", "valid"].includes(v)) {
    return SKILL_AVAILABILITY.AVAILABLE;
  }
  if (["unavailable", "disabled", "inactive", "off"].includes(v)) {
    return SKILL_AVAILABILITY.UNAVAILABLE;
  }
  if (["invalid", "error", "broken", "parse_error", "malformed"].includes(v)) {
    return SKILL_AVAILABILITY.INVALID;
  }
  return SKILL_AVAILABILITY.UNKNOWN;
}

export function skillAvailabilityMeta(status) {
  return SKILL_AVAILABILITY_META[status] || SKILL_AVAILABILITY_META.unknown;
}

/* ==================== 同一 Server 上的操作互斥 ==================== */

/**
 * 一个 Server 上可能同时被触发的写操作。
 *
 * 🔴 为什么需要互斥：Test（握手 + tools/list）和 Disconnect（关连接）同时执行时，
 *    后端可能刚把连接交给你，你立刻又把它关了，界面状态与服务端状态会短暂不一致；
 *    用户连点两下也会发出两个请求。这里按 Server 维度串行化，
 *    不同 Server 之间**不**互相阻塞。
 */
export const MCP_SERVER_ACTION = Object.freeze({
  TEST: "test",
  DISCONNECT: "disconnect",
  DELETE: "delete",
});

/** pending 形如 { [serverId]: "test" | "disconnect" | "delete" }（纯数据，可单测）。 */
export function serverPendingAction(pending, id) {
  if (!pending || id === null || id === undefined) return "";
  const key = String(id);
  return Object.prototype.hasOwnProperty.call(pending, key) ? String(pending[key] || "") : "";
}

/** 该 Server 现在能否开始一个新操作（已有操作在跑就不行）。 */
export function canStartServerAction(pending, id) {
  return serverPendingAction(pending, id) === "";
}

/** 不可变地写入/清除某个 Server 的进行中操作（返回新对象，避免共享引用）。 */
export function setServerPendingAction(pending, id, action) {
  const next = { ...(pending || {}) };
  const key = String(id);
  if (!action) delete next[key];
  else next[key] = String(action);
  return next;
}

/* ==================== 数据归一化 ==================== */

const asString = (v, fallback = "") => (v === null || v === undefined ? fallback : String(v));

/**
 * 数字归一化。
 *
 * 🔴 不能直接写 `Number.isFinite(Number(v))`：`Number(null) === 0`、`Number("") === 0`，
 *    会把「后端没给这个字段」变成「值是 0」——统计里就变成假数据了。
 *    这里显式挡掉 null / undefined / 空串 / 布尔。
 */
const asNumberOrNull = (v) => {
  if (v === null || v === undefined || v === "" || typeof v === "boolean") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

function asStringArray(v) {
  if (!Array.isArray(v)) return [];
  return v.map((x) => asString(x).trim()).filter(Boolean);
}

/* ==================== 配置来源 / 认证方式 ==================== */

/**
 * 配置来源：env = 运维在 MCP_SERVERS_JSON 里写的（管理页不能删）；
 * file = 管理页新增的（可删）。缺失/未知值不猜测。
 */
export const MCP_SOURCE = Object.freeze({
  ENV: "env",
  FILE: "file",
  UNKNOWN: "unknown",
});

const MCP_SOURCE_LABEL = Object.freeze({
  env: "运维配置",
  file: "管理页添加",
  unknown: "来源未知",
});

export function normalizeMcpSource(raw) {
  const v = String(raw ?? "").trim().toLowerCase();
  if (v === "env") return MCP_SOURCE.ENV;
  if (v === "file") return MCP_SOURCE.FILE;
  return MCP_SOURCE.UNKNOWN;
}

export function sourceLabel(raw) {
  return MCP_SOURCE_LABEL[normalizeMcpSource(raw)];
}

/**
 * 认证方式。后端只给类型（none / bearer），令牌值永远不会下发。
 */
export function normalizeAuthType(raw) {
  const v = String(raw ?? "").trim().toLowerCase();
  if (v === "none" || v === "") return "none";
  if (v === "bearer") return "bearer";
  return "unknown";
}

export function authTypeLabel(raw) {
  const v = normalizeAuthType(raw);
  if (v === "bearer") return "Bearer Token";
  if (v === "none") return "无认证";
  return "未知认证";
}

/**
 * MCP Server 归一化。
 *
 * 字段缺失时一律给「空值 + unknown」，不猜测。
 * 统计字段（tool_count）为 null 表示后端没给，页面显示「—」而不是 0。
 */
export function normalizeMcpServer(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  const tools = Array.isArray(r.tools) ? r.tools.map(normalizeMcpTool) : null;
  const toolCountRaw = r.tool_count ?? r.toolCount ?? (tools ? tools.length : null);
  const toolCount = asNumberOrNull(toolCountRaw);
  const enabledRaw = r.enabled ?? r.is_enabled;
  return {
    id: asString(r.id ?? r.server_id ?? r.name),
    name: asString(r.name, "未命名 Server"),
    description: asString(r.description ?? r.desc),
    transport: normalizeTransport(r.transport ?? r.type),
    status: normalizeConnectionStatus(r.status ?? r.connection_status ?? r.state),
    toolCount,
    enabled: typeof enabledRaw === "boolean" ? enabledRaw : null,
    source: normalizeMcpSource(r.source),
    authType: normalizeAuthType(r.auth_type ?? r.authType),
    updatedAt: asString(r.updated_at ?? r.last_checked_at ?? r.checked_at),
    latencyMs: asNumberOrNull(r.latency_ms),
    lastError: asString(r.error ?? r.last_error),
    // 配置摘要：后端只应给「脱敏后的」键值，前端不再做任何补充
    configSummary:
      r.config_summary && typeof r.config_summary === "object"
        ? Object.fromEntries(
            Object.entries(r.config_summary).map(([k, v]) => [k, asString(v)])
          )
        : null,
    command: asString(r.command),
    url: asString(r.url),
    tools,
  };
}

export function normalizeMcpServerList(raw) {
  const list = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.items) ? raw.items : []);
  const items = list.map(normalizeMcpServer);
  const summary = (raw && raw.summary) || {};
  const total = asNumberOrNull(summary.total) ?? items.length;
  const connected = asNumberOrNull(summary.connected)
    ?? items.filter((s) => s.status === MCP_CONNECTION_STATUS.CONNECTED).length;
  const toolCount = asNumberOrNull(summary.tool_count ?? summary.toolCount)
    ?? items.reduce((sum, s) => sum + (s.toolCount || 0), 0);
  return { items, summary: { total, connected, toolCount } };
}

/** Tool 归一化；参数 schema 原样保留（渲染由 SchemaView 负责，不在这里改结构）。 */
export function normalizeMcpTool(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  const requiresConfirmationRaw = r.requires_confirmation ?? r.require_confirmation;
  return {
    id: asString(r.id ?? r.tool_id ?? r.name),
    name: asString(r.name, "未命名工具"),
    description: asString(r.description ?? r.desc),
    serverId: asString(r.server_id ?? r.serverId),
    serverName: asString(r.server_name ?? r.serverName),
    inputSchema:
      r.input_schema && typeof r.input_schema === "object"
        ? r.input_schema
        : r.inputSchema && typeof r.inputSchema === "object"
          ? r.inputSchema
          : null,
    permission: normalizeToolPermission(r.permission ?? r.permission_status ?? r.access),
    requiresConfirmation:
      typeof requiresConfirmationRaw === "boolean" ? requiresConfirmationRaw : null,
  };
}

export function normalizeMcpToolList(raw) {
  const list = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.items) ? raw.items : []);
  return { items: list.map(normalizeMcpTool) };
}

/** Skill 摘要归一化。 */
export function normalizeSkill(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  const enabledRaw = r.enabled ?? r.is_enabled;
  let availability = normalizeSkillAvailability(r.status ?? r.availability);
  if (availability === SKILL_AVAILABILITY.UNKNOWN && typeof enabledRaw === "boolean") {
    // 只有后端明确给了布尔开关时才据此收敛，仍然不猜成 available
    availability = enabledRaw ? SKILL_AVAILABILITY.AVAILABLE : SKILL_AVAILABILITY.UNAVAILABLE;
  }
  return {
    name: asString(r.name, "未命名 Skill"),
    description: asString(r.description ?? r.desc),
    scenarios: asStringArray(r.scenarios ?? r.use_cases),
    availability,
    source: asString(r.source ?? r.directory ?? r.path),
    updatedAt: asString(r.updated_at ?? r.updatedAt),
    reason: asString(r.reason ?? r.error),
    content: asString(r.content),
    steps: asStringArray(r.steps),
    constraints: asStringArray(r.constraints),
    tools: asStringArray(r.tools ?? r.tool_usage),
    outputs: asStringArray(r.outputs ?? r.output_requirements),
    notes: asStringArray(r.notes),
  };
}

export function normalizeSkillList(raw) {
  const list = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.items) ? raw.items : []);
  return { items: list.map(normalizeSkill) };
}

/* ==================== 页面派生逻辑 ==================== */

/**
 * Skill 前端搜索（名称 + 描述）。需求明确要求在前端完成，不新增后端接口。
 * 纯函数，便于单测。
 */
export function filterSkills(items, keyword) {
  const list = Array.isArray(items) ? items : [];
  const kw = String(keyword ?? "").trim().toLowerCase();
  if (!kw) return list.slice();
  return list.filter((s) => {
    const name = String(s.name || "").toLowerCase();
    const desc = String(s.description || "").toLowerCase();
    return name.includes(kw) || desc.includes(kw);
  });
}

/**
 * 构造聊天请求体。
 *
 * 🔴 这是「不破坏旧接口」的关键：没有选择 Skill 时，返回的对象与改造前**逐字节相同**，
 *    不会多出 `skill_name: null` 之类的字段。
 */
export function buildChatPayload({ question, threadId, skillName } = {}) {
  const payload = { question, thread_id: threadId };
  const name = String(skillName ?? "").trim();
  if (name) payload.skill_name = name;
  return payload;
}

/** 只把「可用」的 Skill 放进聊天选择器；不可用的不给用户选。 */
export function selectableSkills(items) {
  const list = Array.isArray(items) ? items : [];
  return list.filter((s) => s.availability === SKILL_AVAILABILITY.AVAILABLE);
}

/** 工具数量展示：null = 后端未提供，显示「—」而不是 0。 */
export function formatToolCount(value) {
  const n = asNumberOrNull(value);
  return n === null ? "—" : String(n);
}

/** 布尔展示：null = 未知。 */
export function formatBool(value, trueText = "是", falseText = "否") {
  if (value === true) return trueText;
  if (value === false) return falseText;
  return "—";
}
