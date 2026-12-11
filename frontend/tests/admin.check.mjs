/**
 * 管理员中心纯逻辑断言（零依赖，node tests/admin.check.mjs）。
 * 只验证前端体验逻辑；真正的授权与最后管理员保护在后端。
 */
import assert from "node:assert/strict";

import {
  canRunConfirm,
  isAdminUser,
  matchesDeleteUsername,
  normalizeAdminUser,
  userActionState,
  userRoleLabel,
  userStatusLabel,
} from "../src/utils/admin.js";

let passed = 0;
const failures = [];
function test(name, fn) {
  try { fn(); passed += 1; }
  catch (err) { failures.push({ name, message: err?.message || String(err) }); }
}

test("管理员身份要求 is_admin=true 且未停用", () => {
  assert.equal(isAdminUser({ is_admin: true, is_active: true }), true);
  assert.equal(isAdminUser({ is_admin: true, is_active: false }), false);
  assert.equal(isAdminUser({ is_admin: false, is_active: true }), false);
  assert.equal(isAdminUser(null), false);
});

test("用户归一化不猜测缺失状态", () => {
  const u = normalizeAdminUser({ id: 2, username: "test", is_admin: false, is_active: true });
  assert.deepEqual(u, { id: 2, username: "test", isAdmin: false, isActive: true, createdAt: "" });
});

test("正常用户显示停用与永久删除，不显示恢复", () => {
  const current = { id: 1 };
  const normal = normalizeAdminUser({ id: 3, username: "c", is_admin: false, is_active: true });
  const state = userActionState(current, normal, 2);
  assert.equal(state.canGrant, true);
  assert.equal(state.canRevoke, false);
  assert.equal(state.canDeactivate, true);
  assert.equal(state.canPermanentDelete, true);
  assert.equal(state.canRestore, false);
});

test("已停用用户显示恢复与永久删除，不显示停用", () => {
  const gone = normalizeAdminUser({ id: 4, username: "d", is_admin: false, is_active: false });
  const state = userActionState({ id: 1 }, gone, 2);
  assert.equal(state.canRestore, true);
  assert.equal(state.canDeactivate, false);
  assert.equal(state.canPermanentDelete, true);
  assert.equal(state.canRevoke, false);
});

test("自己不能停用/永久删除/恢复", () => {
  const current = { id: 1 };
  const self = normalizeAdminUser({ id: 1, username: "admin", is_admin: true, is_active: true });
  const state = userActionState(current, self, 2);
  assert.equal(state.canDeactivate, false);
  assert.equal(state.canPermanentDelete, false);
  assert.equal(state.canRevoke, false);

  const selfInactive = normalizeAdminUser({ id: 1, username: "admin", is_admin: true, is_active: false });
  const s2 = userActionState(current, selfInactive, 2);
  assert.equal(s2.canRestore, false);
});

test("最后一个有效管理员不能被停用/永久删除/撤销，但可被恢复", () => {
  const current = { id: 1 };
  const otherAdmin = normalizeAdminUser({ id: 2, username: "b", is_admin: true, is_active: true });
  const active = userActionState(current, otherAdmin, 1);
  assert.equal(active.canDelete, undefined); // 旧字段不再存在
  assert.equal(active.canDeactivate, false);
  assert.equal(active.canPermanentDelete, false);
  assert.equal(active.canRevoke, false);

  const inactiveAdmin = normalizeAdminUser({ id: 2, username: "b", is_admin: true, is_active: false });
  const inactive = userActionState(current, inactiveAdmin, 1);
  assert.equal(inactive.canRestore, true); // 恢复会增加管理员，不违反保护
});

test("永久删除用户名二次确认必须完全一致（区分大小写）", () => {
  assert.equal(matchesDeleteUsername("alice", "alice"), true);
  assert.equal(matchesDeleteUsername("Alice", "alice"), false);
  assert.equal(matchesDeleteUsername("alic", "alice"), false);
  assert.equal(matchesDeleteUsername("", "alice"), false);
  assert.equal(matchesDeleteUsername(null, "alice"), false);
});

test("删除过程中禁止重复点击（busy 时一律不可提交）", () => {
  const user = normalizeAdminUser({ id: 2, username: "alice", is_active: true });
  assert.equal(canRunConfirm({ kind: "deactivate", user, busy: false }), true);
  assert.equal(canRunConfirm({ kind: "deactivate", user, busy: true }), false);
  assert.equal(canRunConfirm({
    kind: "permanent", user, busy: true, deleteUsername: "alice",
  }), false);
});

test("永久删除：错误用户名不可确认，正确用户名允许确认", () => {
  const user = normalizeAdminUser({ id: 2, username: "alice", is_active: true });
  assert.equal(canRunConfirm({
    kind: "permanent", user, busy: false, deleteUsername: "alic",
  }), false);
  assert.equal(canRunConfirm({
    kind: "permanent", user, busy: false, deleteUsername: "alice",
  }), true);
});

test("状态与角色文案：不再把停用说成逻辑删除", () => {
  assert.equal(userStatusLabel(true), "正常使用");
  assert.equal(userStatusLabel(false), "已停用");
  assert.equal(userRoleLabel(true), "管理员");
  assert.equal(userRoleLabel(false), "普通用户");
});

test("空目标返回全部不可操作", () => {
  const state = userActionState({ id: 1 }, null, 2);
  assert.equal(state.canGrant, false);
  assert.equal(state.canDeactivate, false);
  assert.equal(state.canRestore, false);
  assert.equal(state.canPermanentDelete, false);
});

if (failures.length) {
  console.error("失败：");
  for (const f of failures) console.error(`- ${f.name}: ${f.message}`);
  process.exit(1);
}
console.log(`✓ admin 全部通过：${passed} 项断言`);
