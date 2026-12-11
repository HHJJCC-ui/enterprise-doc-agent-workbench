/**
 * MCP 工具确认的纯逻辑（无 Vue、无 fetch）。
 *
 * 为什么单独抽出来：
 *   1. 事件字段校验、请求体构造、过期判断都是纯函数，可以在 Node 里直接断言，
 *      不需要浏览器（本项目没有前端测试框架，见 tests/confirm.check.mjs）；
 *   2. 这三件事一旦写错就是安全问题（把别的事件当确认、少传 thread_id、
 *      过期了还让人点），集中在一处便于审查。
 *
 * 🔴 本文件不决定"工具能不能执行"：
 *    能不能执行只由后端的安全策略 + /chat/confirm 的 CAS 决定，
 *    前端只负责把用户的选择如实转达。
 */

/** 确认卡片的状态机取值 */
export const CONFIRM_STATUS = Object.freeze({
  PENDING: "pending",       // 等待用户选择
  SUBMITTING: "submitting", // 请求已发出
  APPROVED: "approved",     // 用户批准（不代表工具已执行成功）
  REJECTED: "rejected",     // 用户拒绝
  EXPIRED: "expired",       // 本地判定已过期
  ERROR: "error",           // 服务端拒绝 / 冲突
});

/**
 * 把后端下发的 `arguments` 规范化成"参数名 → 展示文本"的列表。
 *
 * 🔴 MCP-02：后端现在会下发**已脱敏**的参数预览（敏感值已被替换成
 *    `***（已脱敏，长度 N）`）。前端只负责如实展示，不做二次脱敏判断 ——
 *    脱敏责任在后端，前端猜不出来哪个字段敏感。
 *
 * 🔴 前端**不得**修改参数值，也**不得**把参数回传给后端当执行依据：
 *    执行依据只有 checkpoint 里的原始参数，绑定靠 arguments_hash。
 *
 * @param {unknown} raw 后端 confirm 事件里的 arguments 字段
 * @returns {Array<{name: string, value: string, redacted: boolean}>}
 */
export function normalizeConfirmArguments(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return [];
  const out = [];
  for (const [name, value] of Object.entries(raw)) {
    const text = formatArgumentValue(value);
    out.push({
      name: String(name),
      value: text,
      // 后端脱敏占位形如 ***（已脱敏，长度 N）
      redacted: text.startsWith("***（已脱敏"),
    });
  }
  return out;
}

/** 把一个参数值格式化成可展示的文本（不猜类型、不丢信息）。 */
function formatArgumentValue(value) {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/**
 * 校验并规范化后端下发的 `confirm` 事件。
 *
 * 🔴 必须要求 `confirmation_required === true`：
 *    否则任何形状相近的事件（或者半截帧）都会被渲染成确认卡片，
 *    用户点下去才发现后端根本没在等确认。
 *
 * @param {unknown} data SSE `confirm` 帧的 JSON 载荷
 * @returns {object|null} 规范化后的对象；不合法返回 null
 */
export function normalizeConfirmEvent(data) {
  if (!data || typeof data !== "object") return null;
  if (data.confirmation_required !== true) return null;

  const requestId = String(data.request_id ?? "").trim();
  const threadId = String(data.thread_id ?? "").trim();
  // 没有这两个 id 就没法绑定，宁可不显示卡片
  if (!requestId || !threadId) return null;

  return {
    requestId,
    threadId,
    toolName: String(data.tool_name ?? ""),
    server: String(data.server ?? ""),
    // 🔴 只保留摘要：它让服务端能验证"要执行的就是当初那个调用"。
    argumentsHash: String(data.arguments_hash ?? ""),
    // 🔴 MCP-02：后端已脱敏的参数预览，用于让用户看清自己批准的是什么。
    arguments: normalizeConfirmArguments(data.arguments),
    reason: String(data.reason ?? ""),
    expiresAt: String(data.expires_at ?? ""),
    status: CONFIRM_STATUS.PENDING,
    error: "",
  };
}

/**
 * 构造 `POST /api/v1/chat/confirm` 的请求体。
 *
 * 🔴 只发后端 Schema 里有的四个字段；thread_id / request_id 一律用事件里带回来的原值，
 *    绝不重新生成 —— 换了 id 就等于在确认另一个请求。
 *
 * @param {{threadId: string, requestId: string, approved: boolean, argumentsHash?: string}} input
 */
export function buildConfirmPayload({ threadId, requestId, approved, argumentsHash } = {}) {
  const payload = {
    thread_id: String(threadId ?? ""),
    request_id: String(requestId ?? ""),
    approved: Boolean(approved),
  };
  // 后端字段可选，但只要拿到了就一定要带上：它让服务端能验证
  // "要执行的就是当初那个调用"，防止确认后偷换参数。
  const hash = String(argumentsHash ?? "").trim();
  if (hash) payload.arguments_hash = hash;
  return payload;
}

/**
 * 解析后端的过期时间。
 *
 * ⚠️ 已知限制：后端 `expires_at` 是**不带时区**的本地时间字符串
 *    （`datetime.now().isoformat(timespec="seconds")`），
 *    JS 会按浏览器本地时区解析。前后端同机时准确；跨时区会偏移。
 *    所以本地过期只用来**禁用按钮**，真正的过期判定仍由后端 409 兜底。
 */
export function parseExpiry(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** 是否已过期。没有可用时间时返回 false（交给后端判定）。 */
export function isConfirmExpired(expiresAt, now = Date.now()) {
  const date = parseExpiry(expiresAt);
  if (!date) return false;
  return date.getTime() <= now;
}

/** 剩余秒数；没有可用时间时返回 null。 */
export function remainingSeconds(expiresAt, now = Date.now()) {
  const date = parseExpiry(expiresAt);
  if (!date) return null;
  return Math.max(0, Math.ceil((date.getTime() - now) / 1000));
}

/** 把剩余秒数格式化成 "4 分 05 秒" / "12 秒"。 */
export function formatRemaining(seconds) {
  if (seconds === null || seconds === undefined) return "";
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes <= 0) return `${rest} 秒`;
  return `${minutes} 分 ${String(rest).padStart(2, "0")} 秒`;
}

/**
 * 卡片当前是否还能点击。
 *
 * 🔴 只有 pending 且未过期才允许点：
 *    submitting 防重复点击；approved/rejected/expired/error 都是终态。
 */
export function canSubmitConfirm(confirmation, now = Date.now()) {
  if (!confirmation) return false;
  if (confirmation.status !== CONFIRM_STATUS.PENDING) return false;
  return !isConfirmExpired(confirmation.expiresAt, now);
}
