/**
 * API Client —— 全前端唯一发请求的地方。
 *
 * 页面组件里不允许再出现裸 fetch()。
 *
 * 🔴 FE-01：API 基址解析**不再接受 URL 查询参数**。
 *   旧实现的第一优先级是 `?api=`，且不校验同源，配合无条件附加的
 *   `Authorization: Bearer <token>`，已登录用户点开一个构造链接就能把完整 JWT
 *   发到攻击者主机。现在：
 *     1. `?api=` 被彻底移除；
 *     2. localStorage 里保存的地址必须落在可信 origin 集合内，否则拒绝 / 忽略；
 *     3. 可信集合只能来自构建期配置（VITE_API_BASE / VITE_API_TRUSTED_ORIGINS）；
 *     4. 请求发出前再解析一次最终 URL 并复核 origin，不可信则直接抛错、
 *        连请求都不发 —— 不可信 origin 不可能收到 JWT。
 *   可信性判定的纯函数在 `src/utils/apiOrigin.js`，普通请求与 SSE 共用同一套规则。
 *
 * 基础地址解析优先级（修复后）：
 *   1. localStorage["aiProject.apiBase"]（必须通过可信校验，否则清除并回退）
 *   2. 构建期注入的 import.meta.env.VITE_API_BASE（生产环境用）
 *   3. ""（空字符串 → 相对路径 = 同源；开发环境由 Vite Proxy 转发到后端）
 */

import { assertIdempotencyKey, IDEMPOTENCY_HEADER } from "../utils/idempotency.js";
import {
  API_BASE_STORAGE_KEY,
  buildTrustedOrigins,
  isTrustedApiBase,
  resolveRequestTarget,
  trimSlash as trimSlashOrigin,
} from "../utils/apiOrigin.js";

const STORAGE_KEY = API_BASE_STORAGE_KEY;

/** 开发环境代理目标，仅用于界面展示说明。 */
export const DEV_PROXY_TARGET = "http://127.0.0.1:8000";

const trimSlash = trimSlashOrigin;

/**
 * 读取构建期环境变量。
 *
 * 🔴 必须用**静态属性访问** `import.meta.env.VITE_XXX`，Vite 才会做字面量替换；
 *   动态下标访问在生产构建里拿不到值。
 *   Node（测试脚本）里 `import.meta.env` 是 undefined，这里 try/catch 兜底。
 */
function readBuildEnv() {
  try {
    return {
      apiBase: import.meta.env.VITE_API_BASE,
      trustedOrigins: import.meta.env.VITE_API_TRUSTED_ORIGINS,
    };
  } catch {
    return { apiBase: undefined, trustedOrigins: undefined };
  }
}

/** 当前页面 href；Node 环境返回空串。 */
function pageHref() {
  try {
    return String(location.href || "");
  } catch {
    return "";
  }
}

/** 当前可信 origin 集合：页面自身 ∪ VITE_API_BASE ∪ VITE_API_TRUSTED_ORIGINS。 */
export function trustedApiOrigins() {
  const env = readBuildEnv();
  return buildTrustedOrigins({
    pageOrigin: pageHref(),
    envApiBase: env.apiBase,
    envTrustedOrigins: env.trustedOrigins,
  });
}

export function getApiBase() {
  const href = pageHref();
  const trusted = trustedApiOrigins();

  const stored = localStorage.getItem(STORAGE_KEY);
  if (stored && stored.trim()) {
    const clean = trimSlash(stored);
    if (isTrustedApiBase({ base: clean, pageHref: href, trusted })) return clean;
    // 🔴 存的是不可信跨源地址：清除并安全回退到同源，绝不把它当作 API 基址。
    localStorage.removeItem(STORAGE_KEY);
  }

  const fromEnv = readBuildEnv().apiBase;
  if (fromEnv && String(fromEnv).trim()) {
    const clean = trimSlash(fromEnv);
    if (isTrustedApiBase({ base: clean, pageHref: href, trusted })) return clean;
  }

  // 空 = 使用相对路径（同源；开发环境走 Vite Proxy）
  return "";
}

export function setApiBase(value) {
  const clean = trimSlash(value);
  if (!clean) {
    localStorage.removeItem(STORAGE_KEY);
    return getApiBase();
  }
  if (!isTrustedApiBase({ base: clean, pageHref: pageHref(), trusted: trustedApiOrigins() })) {
    // 🔴 明确拒绝：不可信跨源地址绝不能被持久化成 API 基址。
    //    调用方（ConnectionPanel）已有 try/catch，会把 message 展示给用户。
    throw new ApiError("该后端地址不在可信白名单内，已拒绝保存", {
      status: 0,
      statusText: "UNTRUSTED_API_ORIGIN",
    });
  }
  localStorage.setItem(STORAGE_KEY, clean);
  return clean;
}

export function resetApiBase() {
  localStorage.removeItem(STORAGE_KEY);
  return getApiBase();
}

/**
 * 解析最终请求 URL；不可信 origin 直接抛错（**不发送任何请求**）。
 *
 * 🔴 普通 request() 与 streamSse() 共用这一份检查，
 *    不允许只修普通请求而遗漏 SSE。
 *
 * @param {string} path 以 / 开头的接口路径
 * @returns {string} 可信的绝对 URL
 * @throws {ApiError} 目标 origin 不可信
 */
function resolveTrustedUrl(path) {
  const target = resolveRequestTarget({
    base: getApiBase(),
    path,
    pageHref: pageHref(),
    trusted: trustedApiOrigins(),
  });
  if (!target.trusted) {
    throw new ApiError("后端地址不可信，已拒绝发送请求（不会携带登录令牌）", {
      status: 0,
      statusText: "UNTRUSTED_API_ORIGIN",
      url: target.url,
    });
  }
  return target.url;
}

/** 供界面展示：把空值解释成「开发代理」 */
export function describeApiBase() {
  const base = getApiBase();
  return base || `（Vite 代理 → ${DEV_PROXY_TARGET}）`;
}

/* ==================== 访问令牌（JWT） ==================== */

/** 令牌在 localStorage 中的键名（FE-04 跨标签页同步复用）。 */
export const TOKEN_KEY = "aiProject.token";

/**
 * 读取当前访问令牌。
 *
 * 为什么存 localStorage 而不是 Cookie：
 *   后端用的是 Authorization: Bearer <token> 的无状态 JWT，不依赖 Cookie，
 *   因此不存在 CSRF 问题（浏览器不会自动携带它）。
 *
 * ⚠️ 代价：localStorage 可被 XSS 读取。所以本项目有一条硬性约束 ——
 *    绝不用 v-html 渲染未清洗的内容（见总提示词前端规范）。
 */
export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(token) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
  return getToken();
}

export function clearToken() {
  localStorage.removeItem(TOKEN_KEY);
}

/** 令牌失效时广播的事件名，由 composables/useAuth.js 监听 */
export const AUTH_EXPIRED_EVENT = "aiProject:auth-expired";

/**
 * F-04-A：是否应把本次响应判为「令牌失效」并广播登出事件。
 *
 * 抽成纯函数是为了能在 Node 内存测试里直接验证「并发 401 / 旧令牌迟到 401 /
 * 403 / 用户取消 / 登录接口 401」这些分支，而不是只靠浏览器碰运气。
 * 返回 true 时调用方负责 clearToken() + dispatchEvent(AUTH_EXPIRED_EVENT)。
 *
 * @param {number} status HTTP 状态码（0/ABORTED 表示取消或网络错误，不是 401）
 * @param {boolean} sentAuth 本次请求是否携带了 Authorization
 * @param {string} tokenAtRequest 本次请求发出时读到的令牌
 * @param {string} tokenNow 响应到达时 localStorage 里的当前令牌
 * @returns {boolean}
 */
export function shouldExpireAuth(status, sentAuth, tokenAtRequest, tokenNow) {
  return status === 401
    && Boolean(sentAuth)
    && Boolean(tokenAtRequest)
    && tokenNow === tokenAtRequest;
}

/** 统一错误对象：带 HTTP 状态码与后端原始响应 */
export class ApiError extends Error {
  constructor(message, { status = 0, statusText = "", data = null, url = "", ms = 0 } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.statusText = statusText;
    this.data = data;
    this.url = url;
    this.ms = ms;
  }
  get isNetworkError() {
    return this.status === 0;
  }
  get isTimeout() {
    return this.status === 0 && this.statusText === "TIMEOUT";
  }
  get isAborted() {
    return this.status === 0 && this.statusText === "ABORTED";
  }
}

/** 把 FastAPI 的 422 校验错误拼成人话 */
function describeValidation(data) {
  const detail = data && data.detail;
  if (!Array.isArray(detail)) return null;
  return detail.map((d) => `${(d.loc || []).join(" → ")}：${d.msg}`).join("；");
}

/** 把 HTTP 状态码翻译成用户能懂的提示 */
function humanMessage(status, statusText, data) {
  const detail = data && typeof data.detail === "string" ? data.detail : "";
  if (status === 422) {
    const v = describeValidation(data);
    if (v) return `请求参数校验失败 —— ${v}`;
    return "请求参数校验失败（422）";
  }
  if (status === 404) return detail || "资源不存在（404）";
  if (status === 401) return detail || "未认证（401）";
  if (status === 403) return detail || "无权限（403）";
  if (status === 409) return detail || "资源冲突（409）";
  // 🔴 503 必须保留后端的安全摘要：MCP 配置损坏 / 技能目录缺失 / 上游模型不可用
  //    都会返回 503，笼统的"服务端错误"会让管理员完全查不出方向。
  //    这些 detail 由后端生成（不含正文/密钥），可以安全展示。
  if (status === 503) return detail || "服务暂时不可用（503）";
  // 🔴 其余 5xx 只给笼统提示：响应正文可能是未脱敏的内部异常
  if (status >= 500) return `服务端错误（${status}）`;
  return detail || `${status} ${statusText}`.trim();
}

const DEFAULT_TIMEOUT = 30000;

/**
 * 底层请求。
 * @param {string} method
 * @param {string} path
 * @param {object} [body]
 * @param {{timeout?: number, signal?: AbortSignal, idempotencyKey?: string}} [options]
 *        idempotencyKey 由 request() 写入固定的 `Idempotency-Key` Header；
 *        不开放通用 headers 合并，避免覆盖 Authorization / Content-Type。
 */
async function request(method, path, body, options = {}) {
  // 🔴 FE-01：先解析并复核 origin。不可信时在这里抛错 —— 请求不会发出，
  //    令牌也不会被读取/附加，因此不可信 origin 不可能收到 JWT。
  const url = resolveTrustedUrl(path);
  const init = { method, headers: { Accept: "application/json" } };
  // F-B02：只在显式传入时写固定 Header 名，绝不开放通用 headers 合并（防覆盖 Authorization）
  if (options.idempotencyKey !== undefined) {
    init.headers[IDEMPOTENCY_HEADER] = assertIdempotencyKey(options.idempotencyKey);
  }

  if (body !== undefined) {
    if (body instanceof FormData) {
      // 🔴 绝不能手动设 Content-Type：
      //    浏览器要自己写 multipart 的 boundary，手写 "multipart/form-data"
      //    会丢掉 boundary，后端解析直接 422。
      init.body = body;
    } else {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
  }

  // 有令牌就带上。登录 / 注册接口此时通常没有令牌，自然不带。
  const token = getToken();
  const sentAuth = Boolean(token);
  if (sentAuth) init.headers.Authorization = `Bearer ${token}`;

  // 超时控制：与外部传入的 signal 合并
  const timeout = options.timeout ?? DEFAULT_TIMEOUT;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(new DOMException("timeout", "TimeoutError")), timeout);
  if (options.signal) {
    if (options.signal.aborted) ctrl.abort();
    else options.signal.addEventListener("abort", () => ctrl.abort(), { once: true });
  }
  init.signal = ctrl.signal;

  const t0 = performance.now();
  let res;
  try {
    res = await fetch(url, init);
  } catch (cause) {
    clearTimeout(timer);
    const ms = performance.now() - t0;
    // 区分：用户主动取消 / 超时 / 真的连不上
    if (cause && cause.name === "AbortError") {
      const timedOut = ctrl.signal.reason instanceof DOMException &&
        ctrl.signal.reason.name === "TimeoutError";
      throw new ApiError(timedOut ? `请求超时（${timeout}ms）` : "请求已取消", {
        status: 0,
        statusText: timedOut ? "TIMEOUT" : "ABORTED",
        url,
        ms,
      });
    }
    // fetch 抛异常 = 连不上 / 被 CORS 拦截 / DNS 失败
    throw new ApiError("无法连接到后端服务", {
      status: 0,
      statusText: "NETWORK_ERROR",
      url,
      ms,
    });
  }
  clearTimeout(timer);
  const ms = performance.now() - t0;

  const text = await res.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }

  if (!res.ok) {
    // 带了令牌却被判 401 = 令牌已失效（过期 / 签名无效 / 用户已被删除）。
    // 没带令牌的 401（例如登录密码错误）与令牌无关，不清、不广播。
    // 🔴 F-04-A：只处理「本次请求用的那一个令牌」。
    //    多个并发请求同时 401 时，第一个清 token 并广播，其余因 getToken()
    //    已变而跳过 → 不会重复 toast / 重复跳转；用户重新登录后，旧令牌的
    //    迟到 401 也不会误清新令牌。403 是权限不足，严格按状态码排除。
    if (shouldExpireAuth(res.status, sentAuth, token, getToken())) {
      clearToken();
      window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
    }
    throw new ApiError(humanMessage(res.status, res.statusText, data), {
      status: res.status,
      statusText: res.statusText,
      data,
      url,
      ms,
    });
  }

  return { data, status: res.status, statusText: res.statusText, ms, url };
}

export const api = {
  /* ---------------- 认证 ---------------- */

  /** POST /api/v1/auth/register  body: {username, password} → 201 UserRead */
  register: (payload, opts) => request("POST", "/api/v1/auth/register", payload, opts),

  /** POST /api/v1/auth/login  body: {username, password} → 200 {access_token, token_type} */
  login: (payload, opts) => request("POST", "/api/v1/auth/login", payload, opts),

  /** GET /api/v1/auth/me → 200 UserRead（401 = 令牌无效） */
  me: (opts) => request("GET", "/api/v1/auth/me", undefined, opts),

  /* ---------------- 系统 ---------------- */

  /** GET /health */
  health: (opts) => request("GET", "/health", undefined, opts),

  /**
   * GET /openapi.json
   * 后端自描述的能力清单（唯一真相源）—— 用于「当前后端能力」表格，
   * 避免前端手写路由清单导致过时。
   */
  openapi: (opts) => request("GET", "/openapi.json", undefined, opts),

  /** POST /api/v1/documents  body: {title, content} */
  createDocument: (payload, opts) => request("POST", "/api/v1/documents", payload, opts),

  /**
   * GET /api/v1/documents?skip=&limit=
   * 返回倒序列表（后端已按 id desc 排序）
   */
  listDocuments: ({ skip = 0, limit = 50 } = {}, opts) =>
    request(
      "GET",
      `/api/v1/documents?skip=${encodeURIComponent(skip)}&limit=${encodeURIComponent(limit)}`,
      undefined,
      opts
    ),

  /** GET /api/v1/documents/{id} */
  getDocument: (id, opts) =>
    request("GET", `/api/v1/documents/${encodeURIComponent(id)}`, undefined, opts),

  /** PUT /api/v1/documents/{id}  body: {title, content} */
  updateDocument: (id, payload, opts) =>
    request("PUT", `/api/v1/documents/${encodeURIComponent(id)}`, payload, opts),

  /** DELETE /api/v1/documents/{id}  → 204（无响应体） */
  deleteDocument: (id, opts) =>
    request("DELETE", `/api/v1/documents/${encodeURIComponent(id)}`, undefined, opts),

  /**
   * POST /api/v1/documents/upload  multipart/form-data，字段名 file
   *
   * 🔴 只入库、不建索引 → 返回 status="pending"。要能被检索必须再调 reindexDocument()。
   * 实测：后端返回 **200**（不是 201，路由未声明 status_code）。
   * 前端不按状态码判断成功与否，只看 res.ok，所以不受影响。
   *
   * 后端限制：扩展名白名单 7 种、文件 ≤ 20 MiB、解析后正文 ≤ 1 MiB。
   * 超限返回 415 / 413 / 422，message 可直接展示给用户。
   */
  uploadDocument: (file, opts) => {
    const fd = new FormData();
    fd.append("file", file);
    // 上传要落盘 + 解析（PDF 可能几秒），给 120s
    return request("POST", "/api/v1/documents/upload", fd, { timeout: 120000, ...opts });
  },

  /**
   * POST /api/v1/documents/{id}/reindex  → 200 IngestResult
   *
   * 🔴 索引流水线失败**不抛异常**：返回 200 + status="failed" + detail。
   *    调用方必须检查 data.status，不能只看 res.ok。
   * 索引要调 embedding 并写 Milvus，给 180s。
   */
  reindexDocument: (id, opts) =>
    request(
      "POST",
      `/api/v1/documents/${encodeURIComponent(id)}/reindex`,
      undefined,
      { timeout: 180000, ...opts }
    ),

  /* ---------------- RAG（Task 12） ---------------- */

  /**
   * POST /api/v1/search  body: {question, k}
   *
   * 纯语义检索 —— **不调用大模型**，但会真实调用一次 embedding 服务，
   * 所以耗时通常是几百毫秒到数秒。给 60s 上限。
   * → 200 {question, sources[], elapsed_ms}
   *
   * k 默认 5：Task 12.0 体检实测 —— 冻结测试集下 k=3 命中 5/6，**k=5 命中 6/6**，
   * 代价只是上下文多约 430 字符。与后端 `SearchRequest.k` 的默认值保持一致。
   */
  search: ({ question, k = 5 } = {}, opts) =>
    request("POST", "/api/v1/search", { question, k }, { timeout: 60000, ...opts }),

  /**
   * POST /api/v1/chat/rag  body: {question, k}
   *
   * 检索 + 生成 —— 真实调用 embedding 与 LLM。`deepseek-flash` 是**推理模型**，
   * 实测 1.6~3.8 秒，但网络抖动 / 上游排队时可能更久，所以给足 180s，
   * 避免客户端在模型还在思考时就超时（那会白烧一次额度）。
   * → 200 {question, answer, sources[], model, elapsed_ms}
   */
  ragChat: ({ question, k = 5 } = {}, opts) =>
    request("POST", "/api/v1/chat/rag", { question, k }, { timeout: 180000, ...opts }),

  /**
   * POST /api/v1/chat/agent  body: {question, thread_id}
   * → 200 AgentAnswer{question, answer, sources, model, elapsed_ms, thread_id}
   *
   * 非流式 Agent 问答，是 SSE 断流时的降级路径（Task 20b-2）。
   * 一次 ainvoke 可能 5~15s（推理模型 + 多轮工具），给 180s。
   * 🔴 与 SSE 用同一套字段名 answer / sources / model，前端不做字段映射。
   *
   * F-B02：降级时可传 opts.idempotencyKey，由 request() 写入
   *        `Idempotency-Key` 请求头；请求体仍只有 {question, thread_id}。
   */
  agentChat: ({ question, thread_id } = {}, opts) =>
    request("POST", "/api/v1/chat/agent", { question, thread_id }, { timeout: 180000, ...opts }),

  /* ---------------- 会话（Task 20a） ---------------- */

  /**
   * GET /api/v1/conversations?skip=&limit=
   * → 200 ConversationRead[]，按 updated_at 倒序，只含当前用户的会话。
   */
  listConversations: ({ skip = 0, limit = 50 } = {}, opts) =>
    request(
      "GET",
      `/api/v1/conversations?skip=${encodeURIComponent(skip)}&limit=${encodeURIComponent(limit)}`,
      undefined,
      opts
    ),

  /** POST /api/v1/conversations  body: {title?}  → 201（thread_id 由后端生成） */
  createConversation: (payload = {}, opts) =>
    request("POST", "/api/v1/conversations", payload, opts),

  /** PATCH /api/v1/conversations/{id}  body: {title}  → 200 */
  renameConversation: (id, payload, opts) =>
    request("PATCH", `/api/v1/conversations/${encodeURIComponent(id)}`, payload, opts),

  /** DELETE /api/v1/conversations/{id}  → 204（无响应体） */
  deleteConversation: (id, opts) =>
    request("DELETE", `/api/v1/conversations/${encodeURIComponent(id)}`, undefined, opts),

  /**
   * GET /api/v1/conversations/{id}/messages?limit=
   * → 200 MessageRead[] {id, role: "user"|"assistant", content}
   *
   * 会话历史回放（Task 20c）。只返回服务端 checkpoint 里真实存在的正文，
   * 🔴 没有 sources / steps / model / time 字段 —— 前端不得伪造这些值。
   * 受 Task 18 历史裁剪限制，最多能取到最近 5 轮。
   */
  listConversationMessages: (id, { limit = 50 } = {}, opts) =>
    request(
      "GET",
      `/api/v1/conversations/${encodeURIComponent(id)}/messages?limit=${encodeURIComponent(limit)}`,
      undefined,
      opts
    ),
};

/** SSE 首帧超时：只约束「第一帧到达」，流开始后不再砍长回答。 */
const FIRST_BYTE_TIMEOUT = 60000;

/**
 * 从缓冲区里切出完整的 SSE 帧。
 *
 * 🔴 TCP 分包 ≠ 帧边界：一次 reader.read() 可能拿到半帧、一帧、或多帧粘在一起。
 *    所以返回 { frames, rest }，rest 必须留到下次拼接。
 * 同时兼容 \n\n 与 \r\n\r\n 两种分隔。
 *
 * 抽成纯函数是为了能单测 —— 这段代码错了，页面会表现为「偶尔丢事件」，很难复现。
 * @param {string} buf
 * @returns {{frames: Array<{event: string, data: string}>, rest: string}}
 */
export function parseSseFrames(buf) {
  const frames = [];
  const sep = /\r?\n\r?\n/;
  let rest = buf;
  let m;
  while ((m = sep.exec(rest)) !== null) {
    const raw = rest.slice(0, m.index);
    rest = rest.slice(m.index + m[0].length);
    let event = "message";
    let data = "";
    for (const line of raw.split(/\r?\n/)) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data += line.slice(5).trim();
    }
    if (data) frames.push({ event, data });
  }
  return { frames, rest };
}

/**
 * 判断一个 `answer` 帧是否真的携带了可展示的正文。
 *
 * 🔴 F-02 补修（R-01）：收到 `answer` 事件 ≠ 拿到答案。空串、纯空白、
 *    null、缺失字段或非字符串载荷都不能算成功，否则本轮会既不显示答案
 *    也不进入降级，只留下一句「未返回回答正文」。
 *    保留 `text` 兼容是因为 Task 20b-2 之前的老契约仍可能被代理/旧版本发出，
 *    但主字段 `answer` 存在且为空时不会回退到 `text`。
 *
 * 传输层（streamChat 的成败判据）、编排层（submit 的 gotAnswer）、
 * 渲染层（handleEvent 是否覆盖正文）共用这一份定义，避免三套判据漂移。
 *
 * @param {unknown} data 已解析的帧载荷
 * @returns {boolean}
 */
export function isValidAnswerPayload(data) {
  if (!data || typeof data !== "object") return false;
  const raw = data.answer ?? data.text;
  return typeof raw === "string" && raw.trim().length > 0;
}

/**
 * POST /api/v1/chat/stream —— SSE 流式 Agent 问答（Task 19）。
 *
 * 🔴 为什么不走 request()：它 await res.text()，会等流结束才返回，
 *    流式会退化成「等全部生成完一次性显示」。
 * 🔴 为什么不用 EventSource：只支持 GET，且不能带 Authorization；
 *    本接口是 POST + Bearer JWT，只能用 fetch + ReadableStream。
 * 🔴 超时语义与 request() 不同：这里只在首帧前计时，流开始后清掉定时器。
 *    沿用 180s 整请求超时会把正在生成的长回答砍断。
 *
 * @param {{question: string, thread_id: string}} payload
 * @param {{signal?: AbortSignal, onEvent?: (event: string, data: object) => void, idempotencyKey?: string}} [options]
 * @returns {Promise<{answer: boolean, done: boolean, error: boolean}>} 本轮实际收到的关键帧
 *
 * 🔴 F-02：HTTP 200 + 流被「正常」读完，不等于本轮回答成功。
 *    后端流内异常只 yield 一个 error 帧就结束流（stream.py 的 except 分支），
 *    TCP 也可能在没有 done 帧时干净关闭；两种情况下 reader.read() 都会
 *    返回 done:true，函数会 resolve，调用方的 catch 永远等不到异常。
 *    因此这里按「是否收到携带有效正文的 answer 帧」判定本轮是否拿到答案：
 *      - 无有效 answer（含 error 帧 / 无 done 的干净断流 / 空 answer / 缺 answer 字段）
 *        → 抛 ApiError，交给调用方降级；
 *      - 有有效 answer 但无 done → resolve 并返回 done:false，由调用方如实提示「未确认结束」，
 *        不重试（避免同一 thread 重复执行 Agent）。
 *    🔴 补修（R-03）：流结束时缓冲区里可能还留着「只缺末尾空行」的最后一帧，
 *      必须补分隔符再解析一次；JSON 本身被截断的残片会在 JSON.parse 处被丢弃，
 *      不会被误当成有效答案。
 *    首帧超时 / 网络中断 / 用户主动取消本来就会在下面的 catch 里抛 ApiError，
 *    与上述判据一起构成完整的失败入口。
 * @throws {ApiError} 未拿到有效答案、首帧超时、连接中断或用户取消
 */
export async function streamChat(payload, { signal, onEvent, idempotencyKey } = {}) {
  return streamSse("/api/v1/chat/stream", payload, { signal, onEvent, idempotencyKey });
}

/**
 * POST /api/v1/chat/confirm —— 确认或拒绝一次待执行的 MCP 工具调用。
 *
 * 响应同样是 SSE 流（批准后后端会恢复原 Graph 继续生成），
 * 所以复用同一套读取与事件分发逻辑，不另写一份解析器。
 *
 * 🔴 不带 Idempotency-Key：确认接口靠 B-02 的 CAS 保证"只有一次生效"，
 *    不需要（也不应该）再用请求头去模拟幂等。
 *
 * @param {{thread_id: string, request_id: string, approved: boolean, arguments_hash?: string}} payload
 * @param {{signal?: AbortSignal, onEvent?: (event: string, data: object) => void}} [options]
 */
export async function confirmToolCall(payload, { signal, onEvent } = {}) {
  return streamSse("/api/v1/chat/confirm", payload, { signal, onEvent });
}

/**
 * 通用 SSE 读取：发一个 POST，逐帧回调，返回本轮收到的关键帧。
 *
 * 抽出来的目的只是让 /chat/stream 与 /chat/confirm 共用一份实现；
 * 两者的成败判据一致（必须收到携带有效正文的 answer 帧），
 * 所以 `streamChat` 的对外行为与抽取前**完全一致**。
 */
async function streamSse(path, payload, { signal, onEvent, idempotencyKey } = {}) {
  // 🔴 FE-01：SSE 与普通请求**共用同一套可信校验**，不允许只修普通请求。
  //    不可信时在这里抛错 —— 请求不会发出，令牌也不会被读取/附加。
  const url = resolveTrustedUrl(path);
  const token = getToken();
  const headers = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  if (token) headers.Authorization = `Bearer ${token}`;
  // F-B02：与降级共用同一把钥匙；Authorization 已在前赋值，此处只写固定 Header 名
  if (idempotencyKey !== undefined) {
    headers[IDEMPOTENCY_HEADER] = assertIdempotencyKey(idempotencyKey);
  }

  const ctrl = new AbortController();
  if (signal) {
    if (signal.aborted) ctrl.abort();
    else signal.addEventListener("abort", () => ctrl.abort(), { once: true });
  }
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    ctrl.abort(new DOMException("timeout", "TimeoutError"));
  }, FIRST_BYTE_TIMEOUT);

  const isAbort = (cause) => Boolean(cause && cause.name === "AbortError");
  const abortError = () =>
    new ApiError(timedOut ? `首字节超时（${FIRST_BYTE_TIMEOUT}ms）` : "请求已取消", {
      status: 0,
      statusText: timedOut ? "TIMEOUT" : "ABORTED",
    });

  let res;
  try {
    res = await fetch(url, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: ctrl.signal,
    });
  } catch (cause) {
    clearTimeout(timer);
    if (isAbort(cause)) throw abortError();
    throw new ApiError("无法连接到后端服务", { status: 0, statusText: "NETWORK_ERROR" });
  }

  if (!res.ok) {
    clearTimeout(timer);
    let detail = null;
    try {
      detail = await res.json();
    } catch {
      // 非 JSON 错误响应，交给 humanMessage 兜底
    }
    // F-04-A：与 request() 共用同一份 401 判定（只认本次请求携带的令牌）。
    if (shouldExpireAuth(res.status, Boolean(token), token, getToken())) {
      clearToken();
      window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
    }
    throw new ApiError(humanMessage(res.status, res.statusText, detail), {
      status: res.status,
      statusText: res.statusText,
      data: detail,
    });
  }
  if (!res.body) {
    clearTimeout(timer);
    throw new ApiError("浏览器不支持流式响应", { status: 0 });
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let gotFirst = false;

  // F-02：显式记录关键帧，不能只依赖「有没有抛异常」判断本轮成败。
  let sawAnswer = false;
  let sawDone = false;
  let sawError = false;

  /** 处理一帧：清首帧定时器 → 解析 JSON → 记录关键帧 → 交给调用方渲染。 */
  const consumeFrame = (frame) => {
    if (!gotFirst) {
      gotFirst = true;
      clearTimeout(timer);
    }
    let parsed;
    try {
      parsed = JSON.parse(frame.data);
    } catch {
      return; // 坏帧跳过，不打断整条流
    }
    if (frame.event === "answer" && isValidAnswerPayload(parsed)) sawAnswer = true;
    else if (frame.event === "done") sawDone = true;
    else if (frame.event === "error") sawError = true;
    if (typeof onEvent === "function") onEvent(frame.event, parsed);
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      // 这里只是「连接结束」，不是「回答完成」；判据在循环结束后统一做。
      if (done) break;
      // AGT-05：心跳是 SSE 注释帧（只有 `: ping`，没有 data），不会进入
      // consumeFrame。"首字节超时"应理解为收到**任意字节**，否则一条只靠
      // 心跳保活的长等待流会被 60s 定时器误杀。
      if (!gotFirst && value && value.length > 0) {
        gotFirst = true;
        clearTimeout(timer);
      }
      buf += decoder.decode(value, { stream: true });

      const { frames, rest } = parseSseFrames(buf);
      buf = rest;
      for (const frame of frames) consumeFrame(frame);
    }

    // 🔴 R-03：SSE 规范用空行分隔帧，但流结束前最后一帧可能没来得及带空行。
    //    先 flush TextDecoder 的多字节残留，再补一个分隔符尝试解析剩余内容。
    //    只缺分隔符的完整帧会被正常消费；真正被截断的残片会在
    //    consumeFrame 的 JSON.parse / parseSseFrames 的 if (data) 处被丢弃。
    buf += decoder.decode();
    if (buf.trim()) {
      const { frames } = parseSseFrames(`${buf}\n\n`);
      for (const frame of frames) consumeFrame(frame);
    }
  } catch (cause) {
    if (isAbort(cause)) throw abortError();
    throw new ApiError("流式连接中断", { status: 0, statusText: "STREAM_ERROR" });
  } finally {
    clearTimeout(timer);
    reader.releaseLock();
  }

  // 🔴 F-02：没有「携带有效正文的 answer 帧」= 本轮没有答案。
  //    覆盖：error 帧后正常结束、无 done 的干净断流、只发了 stage/tool、
  //    以及空 answer / 缺 answer 字段 / answer 帧被截断。
  //    统一抛错，由 AgentView 的 catch 走非流式降级；调用方用同一份
  //    isValidAnswerPayload 判定，不会出现「传输层判失败、编排层判成功」。
  if (!sawAnswer) {
    throw new ApiError(
      sawError ? "生成失败（服务端返回 error 事件）" : "流式响应未返回答案且未正常结束",
      { status: 0, statusText: "SSE_INCOMPLETE" }
    );
  }
  return { answer: sawAnswer, done: sawDone, error: sawError };
}

export { request };
