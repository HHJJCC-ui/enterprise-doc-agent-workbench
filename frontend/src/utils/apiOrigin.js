/**
 * API 地址可信性判定（FE-01 修复）。
 *
 * 🔴 缺陷背景
 * ------------------------------------
 * 旧实现里 API 基址的第一优先级是 URL 查询参数 `?api=`，且不校验同源；
 * `request()` / `streamSse()` 无条件把 `Authorization: Bearer <token>` 附加到
 * 该基址。于是「已登录用户点开一个构造链接」就能把完整 JWT 发到攻击者主机
 * （`https://app.example/?api=https://evil.example`）—— 单次点击即账号接管。
 *
 * 修复模型
 * ------------------------------------
 *   可信 origin 集合 = { 页面自身 origin }
 *                    ∪ { VITE_API_BASE 的 origin }
 *                    ∪ { VITE_API_TRUSTED_ORIGINS 里的每个 origin }
 *
 *   * `?api=` 被**彻底移除**：URL 查询参数是不可信输入，绝不能控制认证请求目标。
 *   * localStorage 里保存的地址必须落在可信集合内，否则 `setApiBase()` 拒绝、
 *     `getApiBase()` 忽略并清除，安全回退到同源。
 *   * 可信集合只能来自**构建期配置**（部署方显式决定），
 *     绝不来自 URL query、用户输入或未经验证的 localStorage。
 *   * 请求发出前再解析一次最终 URL 并复核 origin；不可信则**直接抛错**，
 *     连请求都不发 —— 因此不可信 origin 不可能收到 JWT。
 *
 * 为什么单独抽成纯函数模块
 * ------------------------------------
 *   本项目没有前端测试框架，只有 `node tests/*.check.mjs` 零依赖断言脚本。
 *   这里不读 `location` / `localStorage` / `import.meta.env`，全部由调用方显式传入，
 *   因此可以在 Node 里直接断言全部安全分支，不需要浏览器。
 */

/** localStorage 中保存 API 基址的键名（与 client.js 共用）。 */
export const API_BASE_STORAGE_KEY = "aiProject.apiBase";

/** 只允许 http / https；javascript: / data: / file: 一律视为不可信。 */
const ALLOWED_PROTOCOLS = new Set(["http:", "https:"]);

/** 与 client.js 原有 trimSlash 语义逐字一致。 */
export function trimSlash(v) {
  return String(v ?? "").trim().replace(/\/+$/, "");
}

/**
 * 解析一个值并返回它的 origin；非法或协议不允许时返回 null。
 * @param {unknown} value
 * @returns {string|null}
 */
export function parseOrigin(value) {
  const raw = String(value ?? "").trim();
  if (!raw) return null;
  let u;
  try {
    u = new URL(raw);
  } catch {
    return null;
  }
  if (!ALLOWED_PROTOCOLS.has(u.protocol)) return null;
  return u.origin;
}

/**
 * 计算可信 origin 集合。
 *
 * @param {{pageOrigin?: string, envApiBase?: string, envTrustedOrigins?: string}} input
 *        pageOrigin         页面自身 origin（浏览器里 = location.origin）
 *        envApiBase         构建期 VITE_API_BASE
 *        envTrustedOrigins  构建期 VITE_API_TRUSTED_ORIGINS，逗号分隔
 * @returns {Set<string>}
 */
export function buildTrustedOrigins({
  pageOrigin = "",
  envApiBase = "",
  envTrustedOrigins = "",
} = {}) {
  const trusted = new Set();

  const page = parseOrigin(pageOrigin);
  if (page) trusted.add(page);

  const fromApiBase = parseOrigin(envApiBase);
  if (fromApiBase) trusted.add(fromApiBase);

  for (const raw of String(envTrustedOrigins ?? "").split(",")) {
    const origin = parseOrigin(raw);
    if (origin) trusted.add(origin);
  }

  return trusted;
}

/**
 * 解析最终请求 URL，并判定它是否落在可信集合内。
 *
 * @param {{base?: string, path: string, pageHref: string, trusted: Set<string>}} input
 * @returns {{url: string, origin: string, trusted: boolean, reason: string}}
 */
export function resolveRequestTarget({ base = "", path = "", pageHref = "", trusted }) {
  const raw = `${trimSlash(base)}${path}`;
  let u;
  try {
    u = new URL(raw, pageHref);
  } catch {
    return { url: "", origin: "", trusted: false, reason: "invalid_url" };
  }
  if (!ALLOWED_PROTOCOLS.has(u.protocol)) {
    return { url: u.toString(), origin: u.origin, trusted: false, reason: "unsupported_scheme" };
  }
  const set = trusted instanceof Set ? trusted : new Set(trusted || []);
  const ok = set.has(u.origin);
  return {
    url: u.toString(),
    origin: u.origin,
    trusted: ok,
    reason: ok ? "" : "untrusted_api_origin",
  };
}

/**
 * 判定一个 API 基址是否可以被接受（用于 getApiBase / setApiBase）。
 *
 * 空字符串 = 相对路径 = 必然同源，永远可信。
 *
 * @param {{base?: string, pageHref: string, trusted: Set<string>}} input
 * @returns {boolean}
 */
export function isTrustedApiBase({ base = "", pageHref = "", trusted }) {
  const clean = trimSlash(base);
  if (!clean) return true;
  return resolveRequestTarget({ base: clean, path: "/", pageHref, trusted }).trusted;
}
