/**
 * FE-01 安全断言（零依赖，`node tests/apiOrigin.check.mjs`）。
 *
 * 缺陷：旧实现把 URL 查询参数 `?api=` 作为 API 基址的第一优先级且不校验同源，
 * 并无条件附加 `Authorization: Bearer <token>` —— 已登录用户点开一个构造链接
 * 就能把完整 JWT 发到攻击者主机。
 *
 * 这里跑的是真实的 `src/utils/apiOrigin.js`（不是复制一份），
 * 覆盖 6 组场景：
 *   A  恶意 query 参数 `?api=https://evil.example`
 *   B  恶意 localStorage
 *   C  setApiBase 拒绝未授权跨源地址
 *   D  同源请求正常携带 Authorization
 *   E  SSE 与普通请求共用同一套校验
 *   F  显式配置的可信 origin 白名单
 *
 * 另外断言 client.js 源码里已经**不存在** `?api=` 解析与裸拼接，
 * 防止有人把漏洞改回去。
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import {
  API_BASE_STORAGE_KEY,
  buildTrustedOrigins,
  isTrustedApiBase,
  parseOrigin,
  resolveRequestTarget,
  trimSlash,
} from "../src/utils/apiOrigin.js";

let passed = 0;
const failures = [];

function test(name, fn) {
  try { fn(); passed += 1; }
  catch (err) { failures.push({ name, message: err?.message || String(err) }); }
}

const PAGE = "https://app.example/dashboard#/chat";
const PAGE_ORIGIN = "https://app.example";

/** 默认可信集合：只有页面自身 origin（VITE_API_BASE / VITE_API_TRUSTED_ORIGINS 留空）。 */
const defaultTrusted = buildTrustedOrigins({ pageOrigin: PAGE });

/* ==================== A：恶意 query 参数 ==================== */

test("A1 可信集合默认只含页面自身 origin", () => {
  assert.deepEqual([...defaultTrusted], [PAGE_ORIGIN]);
});

test("A2 ?api=https://evil.example 解析出的目标不可信", () => {
  const t = resolveRequestTarget({
    base: "https://evil.example",
    path: "/api/v1/auth/me",
    pageHref: PAGE,
    trusted: defaultTrusted,
  });
  assert.equal(t.origin, "https://evil.example");
  assert.equal(t.trusted, false);
  assert.equal(t.reason, "untrusted_api_origin");
});

test("A3 不可信目标不会作为 API 基址被接受", () => {
  assert.equal(
    isTrustedApiBase({ base: "https://evil.example", pageHref: PAGE, trusted: defaultTrusted }),
    false
  );
});

test("A4 协议相对地址 //evil.example 同样不可信", () => {
  const t = resolveRequestTarget({
    base: "//evil.example",
    path: "/api/v1/auth/me",
    pageHref: PAGE,
    trusted: defaultTrusted,
  });
  assert.equal(t.trusted, false);
});

test("A5 javascript: / data: 一律不可信", () => {
  for (const base of ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd"]) {
    const t = resolveRequestTarget({
      base, path: "/api/v1/auth/me", pageHref: PAGE, trusted: defaultTrusted,
    });
    assert.equal(t.trusted, false, `${base} 必须不可信`);
  }
});

test("A6 client.js 源码中已不存在 ?api= 解析", () => {
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  // 允许在注释里提到 ?api=（说明它已被移除），但不允许出现实际解析代码
  assert.equal(
    /new URLSearchParams\(location\.search\)\.get\(\s*["']api["']\s*\)/.test(src),
    false,
    "client.js 不得再从 URL 查询参数读取 api 基址"
  );
  assert.equal(
    /getApiBase\(\)\}\$\{path\}/.test(src),
    false,
    "client.js 不得再裸拼接 getApiBase() + path"
  );
  assert.equal(
    /fetch\(\s*`\$\{getApiBase\(\)\}/.test(src),
    false,
    "streamSse 不得再裸拼接 getApiBase()"
  );
});

/* ==================== B：恶意 localStorage ==================== */

test("B1 localStorage 里的不可信跨源地址被拒绝", () => {
  assert.equal(
    isTrustedApiBase({ base: "https://evil.example", pageHref: PAGE, trusted: defaultTrusted }),
    false
  );
  assert.equal(
    isTrustedApiBase({ base: "http://127.0.0.1:8000", pageHref: PAGE, trusted: defaultTrusted }),
    false,
    "未列入白名单的 localhost 也不可信（跨源）"
  );
});

test("B2 存储键名与 client.js 共用同一个常量", () => {
  assert.equal(API_BASE_STORAGE_KEY, "aiProject.apiBase");
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  assert.equal(/API_BASE_STORAGE_KEY/.test(src), true);
});

/* ==================== C：setApiBase 拒绝 ==================== */

test("C1 setApiBase 对不可信地址抛 ApiError", () => {
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  // setApiBase 必须在写入 localStorage **之前** 做可信校验
  const body = src.slice(
    src.indexOf("export function setApiBase"),
    src.indexOf("export function resetApiBase")
  );
  assert.ok(body.length > 0, "必须能找到 setApiBase");
  const guardIdx = body.indexOf("isTrustedApiBase");
  const writeIdx = body.indexOf("localStorage.setItem");
  assert.ok(guardIdx >= 0, "setApiBase 必须调用 isTrustedApiBase");
  assert.ok(writeIdx >= 0, "setApiBase 必须写入 localStorage");
  assert.ok(guardIdx < writeIdx, "可信校验必须发生在写入之前");
  assert.ok(/throw new ApiError/.test(body), "不可信地址必须抛错而不是静默忽略");
});

/* ==================== D：同源请求 ==================== */

test("D1 空基址（相对路径）解析后必然同源且可信", () => {
  const t = resolveRequestTarget({
    base: "", path: "/api/v1/auth/me", pageHref: PAGE, trusted: defaultTrusted,
  });
  assert.equal(t.origin, PAGE_ORIGIN);
  assert.equal(t.trusted, true);
  assert.equal(t.url, "https://app.example/api/v1/auth/me");
});

test("D2 页面同源的绝对基址同样可信（保留 /api 代理结构）", () => {
  const t = resolveRequestTarget({
    base: "https://app.example", path: "/api/v1/chat/stream",
    pageHref: PAGE, trusted: defaultTrusted,
  });
  assert.equal(t.trusted, true);
  assert.equal(t.url, "https://app.example/api/v1/chat/stream");
});

test("D3 同源判定不依赖路径与 hash", () => {
  for (const href of [
    "https://app.example/",
    "https://app.example/settings",
    "https://app.example/dashboard#/chat",
  ]) {
    const trusted = buildTrustedOrigins({ pageOrigin: href });
    const t = resolveRequestTarget({
      base: "", path: "/health", pageHref: href, trusted,
    });
    assert.equal(t.trusted, true, href);
  }
});

test("D4 trimSlash 语义与旧实现一致", () => {
  assert.equal(trimSlash("  https://a.example///  "), "https://a.example");
  assert.equal(trimSlash(""), "");
  assert.equal(trimSlash(null), "");
  assert.equal(trimSlash(undefined), "");
});

/* ==================== E：SSE 共用同一套校验 ==================== */

test("E1 streamSse 必须先 resolveTrustedUrl 再 fetch", () => {
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  const start = src.indexOf("async function streamSse");
  const end = src.indexOf("export { request }");
  assert.ok(start >= 0 && end > start, "必须能找到 streamSse");
  const body = src.slice(start, end);
  const resolveIdx = body.indexOf("resolveTrustedUrl(path)");
  const tokenIdx = body.indexOf("getToken()");
  const fetchIdx = body.indexOf("await fetch(");
  assert.ok(resolveIdx >= 0, "streamSse 必须调用 resolveTrustedUrl");
  assert.ok(tokenIdx >= 0, "streamSse 必须读取令牌");
  assert.ok(fetchIdx >= 0, "streamSse 必须 fetch");
  assert.ok(
    resolveIdx < tokenIdx,
    "必须先校验 origin 再读取令牌 —— 不可信时连令牌都不该被读"
  );
  assert.ok(resolveIdx < fetchIdx, "必须先校验 origin 再发请求");
});

test("E2 普通 request 同样先校验再读令牌", () => {
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  const start = src.indexOf("async function request(");
  const end = src.indexOf("export const api = {");
  const body = src.slice(start, end);
  const resolveIdx = body.indexOf("resolveTrustedUrl(path)");
  const tokenIdx = body.indexOf("getToken()");
  assert.ok(resolveIdx >= 0, "request 必须调用 resolveTrustedUrl");
  assert.ok(resolveIdx < tokenIdx, "必须先校验 origin 再读取令牌");
});

test("E3 resolveTrustedUrl 不可信时抛错且不发请求", () => {
  const src = readFileSync(
    fileURLToPath(new URL("../src/api/client.js", import.meta.url)), "utf8"
  );
  const start = src.indexOf("function resolveTrustedUrl");
  const end = src.indexOf("async function request(");
  const body = src.slice(start, end);
  assert.ok(/if \(!target\.trusted\)/.test(body), "必须显式判断 target.trusted");
  assert.ok(/throw new ApiError/.test(body), "不可信必须抛错");
  assert.equal(/fetch\(/.test(body), false, "校验函数内不得发请求");
});

/* ==================== F：显式配置的可信白名单 ==================== */

test("F1 VITE_API_BASE 的 origin 自动进入可信集合", () => {
  const trusted = buildTrustedOrigins({
    pageOrigin: PAGE, envApiBase: "https://api.example.com",
  });
  assert.ok(trusted.has(PAGE_ORIGIN));
  assert.ok(trusted.has("https://api.example.com"));
  assert.equal(trusted.has("https://evil.example"), false);
});

test("F2 VITE_API_TRUSTED_ORIGINS 支持逗号分隔多项", () => {
  const trusted = buildTrustedOrigins({
    pageOrigin: PAGE,
    envTrustedOrigins: "https://api.example.com, https://api2.example.com ,",
  });
  assert.ok(trusted.has("https://api.example.com"));
  assert.ok(trusted.has("https://api2.example.com"));
});

test("F3 白名单内的 origin 可以接收令牌（trusted=true）", () => {
  const trusted = buildTrustedOrigins({
    pageOrigin: PAGE, envTrustedOrigins: "https://api.example.com",
  });
  const t = resolveRequestTarget({
    base: "https://api.example.com", path: "/api/v1/auth/me",
    pageHref: PAGE, trusted,
  });
  assert.equal(t.trusted, true);
  assert.equal(t.url, "https://api.example.com/api/v1/auth/me");
});

test("F4 不在白名单内的 origin 一律拒绝", () => {
  const trusted = buildTrustedOrigins({
    pageOrigin: PAGE, envTrustedOrigins: "https://api.example.com",
  });
  for (const base of [
    "https://evil.example",
    "https://api.example.com.evil.example",
    "https://api.example.com:8443",
    "http://api.example.com",
  ]) {
    const t = resolveRequestTarget({
      base, path: "/api/v1/auth/me", pageHref: PAGE, trusted,
    });
    assert.equal(t.trusted, false, `${base} 必须被拒绝`);
  }
});

test("F5 端口与协议不同即视为不同 origin", () => {
  assert.equal(parseOrigin("https://api.example.com:8443"), "https://api.example.com:8443");
  assert.equal(parseOrigin("http://api.example.com"), "http://api.example.com");
  assert.notEqual(parseOrigin("http://api.example.com"), parseOrigin("https://api.example.com"));
});

test("F6 白名单里的非法项被忽略而不是抛错", () => {
  const trusted = buildTrustedOrigins({
    pageOrigin: PAGE,
    envTrustedOrigins: "not-a-url, , javascript:alert(1), https://api.example.com",
  });
  assert.equal(trusted.has("https://api.example.com"), true);
  assert.equal(trusted.size, 2, "只有页面 origin 与合法白名单项");
});

test("F7 白名单不得来自运行时输入", () => {
  // buildTrustedOrigins 只接受 pageOrigin / envApiBase / envTrustedOrigins 三个入参，
  // 不读 location / localStorage —— 因此 URL query 与用户输入无法增删可信 origin。
  // 先剥掉注释，避免把文档里提到的名字误判成实际调用。
  const src = readFileSync(
    fileURLToPath(new URL("../src/utils/apiOrigin.js", import.meta.url)), "utf8"
  )
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:])\/\/.*$/gm, "$1");
  assert.equal(/localStorage\s*[.[]/.test(src), false, "纯函数模块不得读 localStorage");
  assert.equal(/\blocation\s*\./.test(src), false, "纯函数模块不得读 location");
  assert.equal(/import\.meta\.env/.test(src), false, "纯函数模块不得读 import.meta.env");
  assert.equal(/URLSearchParams/.test(src), false, "纯函数模块不得读 URL 查询参数");
});

if (failures.length) {
  console.error("失败：");
  for (const f of failures) console.error(`- ${f.name}: ${f.message}`);
  process.exit(1);
}
console.log(`✓ FE-01 安全断言全部通过：${passed} 项`);
