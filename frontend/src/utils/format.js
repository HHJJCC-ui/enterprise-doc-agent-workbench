/**
 * 格式化工具（由原 js/ui.js 迁移）。
 *
 * 注意：Vue 模板插值 {{ }} 默认会转义 HTML，
 * 因此常规展示不需要手动转义。escapeHtml 保留用于：
 *   - 拼接字符串后再渲染的场景
 *   - 任何必须使用 v-html 的地方（应先清洗）
 */

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

/** ISO 时间 -> 本地可读时间 */
export function formatDateTime(value) {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(
    d.getMinutes()
  )}:${pad(d.getSeconds())}`;
}

/** 相对时间，用于「最后检查时间」 */
export function formatClock(value) {
  const d = value instanceof Date ? value : new Date(value);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatMs(ms) {
  return ms == null ? "—" : `${Number(ms).toFixed(1)} ms`;
}

export function prettyJson(data) {
  if (data === null || data === undefined) return "（无响应体）";
  return typeof data === "string" ? data : JSON.stringify(data, null, 2);
}
