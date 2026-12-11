/**
 * FE-03：reindex 在途时新上传文件的反馈（零依赖，`node tests/reindexBusy.check.mjs`）。
 *
 * 🔴 修复前：`reindexOne` 发现已有索引任务在途就 `return`，用户得不到任何提示，
 *    新上传的文件以为已经建好索引。
 *
 * 这里验证组件实际使用的纯函数 `planReindexStart`：
 *   · 没有在途任务 → 正常启动；
 *   · 已有全局 / 单文档索引在途 → 明确"本次未开始"，且不再发请求；
 *   · deleting 文档 → 拒绝并说明原因；
 *   · 提示文案绝不谎称"已开始 / 索引中"。
 */
import assert from "node:assert/strict";

import { planReindexStart, resolveReindexBusy } from "../src/utils/documentDeletion.js";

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

const READY_DOC = { id: 8, title: "新上传.pdf", status: "ready" };
const DELETING_DOC = { id: 9, title: "删除中.pdf", status: "deleting" };

test("没有在途任务：允许正常启动 reindex", () => {
  const plan = planReindexStart({ runningId: null, doc: READY_DOC });
  assert.equal(plan.action, "start");
});

test("已有全局 reindex：再次触发得到 busy，不发请求", () => {
  const plan = planReindexStart({ runningId: 3, doc: READY_DOC });
  assert.equal(plan.action, "busy");
  assert.equal(plan.runningId, "3");
  assert.match(plan.message, /#3/);
  assert.match(plan.message, /#8/);
});

test("单文档 reindex 在途时重复触发：仍是 busy（防重复提交）", () => {
  const plan = planReindexStart({ runningId: 8, doc: READY_DOC });
  assert.equal(plan.action, "busy");
  assert.equal(plan.status, "busy");
});

test("新文件上传遇到 reindex in-flight：反馈指向新文件且明确未开始", () => {
  const plan = planReindexStart({ runningId: 3, doc: READY_DOC });
  assert.equal(plan.feedback.docId, READY_DOC.id);
  assert.equal(plan.feedback.docTitle, READY_DOC.title);
  assert.equal(plan.feedback.tone, "warn");
  assert.match(plan.feedback.title, /尚未开始/);
  assert.match(plan.feedback.detail, /完成后请对 #8/);
});

test("提示文案不谎称已开始 / 索引中", () => {
  const plan = planReindexStart({ runningId: 3, doc: READY_DOC });
  assert.doesNotMatch(plan.feedback.title, /已开始|索引中/);
  assert.doesNotMatch(plan.message, /已为你开始|已进入索引/);
  assert.match(plan.message, /本次未开始/);
});

test("deleting 文档不能 reindex（RAG-01 保护不回归）", () => {
  const plan = planReindexStart({ runningId: null, doc: DELETING_DOC });
  assert.equal(plan.action, "deleted");
  assert.match(plan.message, /删除中/);
});

test("在途与 deleting 同时存在：都不会启动请求", () => {
  const plan = planReindexStart({ runningId: 3, doc: DELETING_DOC });
  assert.notEqual(plan.action, "start");
});

test("runningId 为 0 也视为在途（不能用假值判断）", () => {
  const plan = planReindexStart({ runningId: 0, doc: READY_DOC });
  assert.equal(plan.action, "busy");
});

test("resolveReindexBusy 的 feedback 与 message 使用同一组 id", () => {
  const busy = resolveReindexBusy({ requestedId: 12, runningId: 7, requestedTitle: "x.pdf" });
  assert.equal(busy.feedback.docId, 12);
  assert.match(busy.feedback.detail, /#7/);
  assert.match(busy.feedback.detail, /#12/);
  assert.match(busy.message, /#7/);
  assert.match(busy.message, /#12/);
});

if (failures.length) {
  console.error(`\nFE-03 reindex busy: ${passed} passed, ${failures.length} failed`);
  for (const f of failures) console.error(`  ✗ ${f.name}\n    ${f.message}`);
  process.exitCode = 1;
} else {
  console.log(`FE-03 reindex busy: ${passed} passed, 0 failed`);
}
