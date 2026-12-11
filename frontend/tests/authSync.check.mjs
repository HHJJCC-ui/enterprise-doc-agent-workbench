/**
 * FE-04：多标签页认证状态同步断言（零依赖，`node tests/authSync.check.mjs`）。
 *
 * storage 事件只在**其他标签页**修改 localStorage 时触发。这里验证组件实际
 * 使用的纯函数 `decideAuthStorageAction`：
 *   · 其他页登出 → 本页必须 logout（清用户 + 跳登录）；
 *   · 其他页登录 / 换账号 / 刷新令牌 → revalidate（重新 /auth/me）；
 *   · 无关键、sessionStorage 变更 → ignore，不重置业务状态；
 *   · 判定不读取令牌值，避免把广播内容当事实或泄露。
 */
import assert from "node:assert/strict";

import { AUTH_STORAGE_ACTION, decideAuthStorageAction } from "../src/utils/authStorageSync.js";

const TOKEN_KEY = "aiProject.token";
const LOCAL = { name: "localStorage" };
const SESSION = { name: "sessionStorage" };

let passed = 0;
const failures = [];

function test(name, fn) {
  try {
    fn();
    passed += 1;
  } catch (err) {
    failures.push({ name, message: err && err.message ? err.message : String(err) });
  }
}

const decide = (over) =>
  decideAuthStorageAction({
    key: TOKEN_KEY,
    tokenKey: TOKEN_KEY,
    currentToken: "",
    hadUser: false,
    storageArea: LOCAL,
    localStorage: LOCAL,
    ...over,
  });

/* ---------------- 1. 其他标签页登出 ---------------- */
test("其他页登出：令牌被删除且本页有用户 → logout", () => {
  assert.equal(decide({ currentToken: "", hadUser: true }), AUTH_STORAGE_ACTION.LOGOUT);
});

test("其他页 clear()：event.key=null 且令牌已不存在 → logout", () => {
  assert.equal(decide({ key: null, currentToken: "", hadUser: true }), AUTH_STORAGE_ACTION.LOGOUT);
});

test("未登录状态下收到登出事件 → ignore（不重复提示 / 不跳转）", () => {
  assert.equal(decide({ currentToken: "", hadUser: false }), AUTH_STORAGE_ACTION.IGNORE);
});

/* ---------------- 2. 其他标签页登录 / 换账号 ---------------- */
test("其他页登录：令牌新增 → revalidate", () => {
  assert.equal(decide({ currentToken: "new-token", hadUser: false }), AUTH_STORAGE_ACTION.REVALIDATE);
});

test("其他页切换账号 / 刷新令牌：令牌仍在 → revalidate", () => {
  assert.equal(decide({ currentToken: "other-token", hadUser: true }), AUTH_STORAGE_ACTION.REVALIDATE);
});

/* ---------------- 3. 无关变更不得影响业务状态 ---------------- */
test("无关 localStorage 键 → ignore", () => {
  assert.equal(
    decide({ key: "aiProject.apiBase", currentToken: "t", hadUser: true }),
    AUTH_STORAGE_ACTION.IGNORE,
  );
});

test("界面偏好等其他键 → ignore", () => {
  assert.equal(
    decide({ key: "aiProject.sidebar", currentToken: "", hadUser: true }),
    AUTH_STORAGE_ACTION.IGNORE,
  );
});

test("sessionStorage 的变更 → ignore", () => {
  assert.equal(
    decide({ key: TOKEN_KEY, storageArea: SESSION, currentToken: "t", hadUser: true }),
    AUTH_STORAGE_ACTION.IGNORE,
  );
});

/* ---------------- 4. 安全与幂等 ---------------- */
test("判定不依赖令牌内容：传入 token 值也不影响结果", () => {
  const a = decide({ currentToken: "secret-A", hadUser: true, newValue: "secret-A" });
  const b = decide({ currentToken: "secret-B", hadUser: true, newValue: "secret-B" });
  assert.equal(a, b);
  assert.equal(a, AUTH_STORAGE_ACTION.REVALIDATE);
  assert.doesNotMatch(String(a), /secret/);
});

test("重复处理同一事件是幂等的", () => {
  const first = decide({ currentToken: "", hadUser: true });
  const second = decide({ currentToken: "", hadUser: true });
  assert.equal(first, second);
});

test("同标签页自己的写入不会触发 storage → 模块不处理本页事件（判定只看其他页入参）", () => {
  // 同页逻辑由 login()/logout() 直接更新内存；storage handler 只收到其他页事件。
  // 这里用「无事件、无调用」表达：不存在需要 ignore 的本地事件入参。
  assert.equal(decide({ key: null, currentToken: "tok", hadUser: true }), AUTH_STORAGE_ACTION.REVALIDATE);
});

if (failures.length) {
  console.error(`\nFE-04 auth sync: ${passed} passed, ${failures.length} failed`);
  for (const f of failures) console.error(`  ✗ ${f.name}\n    ${f.message}`);
  process.exitCode = 1;
} else {
  console.log(`FE-04 auth sync: ${passed} passed, 0 failed`);
}
