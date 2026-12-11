/**
 * RAG-01 普通文档删除前端适配的断言脚本（零依赖，`node tests/documentDeletion.check.mjs`）。
 *
 * 与既有三个 check 脚本一致：不引入测试框架，直接跑真实的 src 代码。
 *
 * 覆盖：
 *   1. DocumentRead 能正确识别 deleting（且绝不把任何值猜成 ready）
 *   2. 列表 / 详情共用的状态映射显示「删除中」
 *   3. deleting 文档不能重新索引 / 编辑 / 更新
 *   4. 删除成功后的状态刷新决策
 *   5. 可重试的 503（后端固定文案）与不可重试 / 其它类型 503 的区分
 *   6. 网络超时 / 响应丢失后的状态重新查询
 *   7. 用户主动重试 + 重复点击防护
 *   8. 页面刷新后仍按服务端状态展示（不依赖任何前端内存标记）
 *   9. 组件源码级断言：列表与详情都接入了同一套守卫
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { STATUS_META, statusMetaOf } from "../src/utils/documentMeta.js";
import {
  DELETE_INCOMPLETE_DETAIL,
  DOC_STATUS,
  STATUS_FILTER_OPTIONS,
  canDelete,
  canEdit,
  canOperate,
  canReindex,
  canStartDelete,
  classifyDeleteFailure,
  isDeletingDoc,
  isDeletingStatus,
  normalizeDocumentStatus,
  resolveDeleteOutcome,
} from "../src/utils/documentDeletion.js";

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

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "../src");
const read = (p) => readFileSync(resolve(SRC, p), "utf8");

/* ==================== 1. 识别 deleting ==================== */

test("后端状态常量包含 deleting", () => {
  assert.equal(DOC_STATUS.DELETING, "deleting");
  assert.equal(DOC_STATUS.READY, "ready");
  assert.equal(DOC_STATUS.PENDING, "pending");
  assert.equal(DOC_STATUS.FAILED, "failed");
});

test("isDeletingStatus 只认 deleting，不误判", () => {
  assert.equal(isDeletingStatus("deleting"), true);
  assert.equal(isDeletingStatus("  deleting  "), true);
  for (const v of ["ready", "pending", "failed", "DELETING", "", null, undefined, 0, {}]) {
    assert.equal(isDeletingStatus(v), false, String(v));
  }
});

test("isDeletingDoc 只看后端 status 字段", () => {
  assert.equal(isDeletingDoc({ id: 1, status: "deleting" }), true);
  assert.equal(isDeletingDoc({ id: 1, status: "ready" }), false);
  assert.equal(isDeletingDoc(null), false);
  assert.equal(isDeletingDoc(undefined), false);
});

test("normalizeDocumentStatus 绝不把任何值提升为 ready", () => {
  assert.equal(normalizeDocumentStatus("deleting"), "deleting");
  assert.equal(normalizeDocumentStatus("failed"), "failed");
  assert.equal(normalizeDocumentStatus("  ready "), "ready");
  assert.equal(normalizeDocumentStatus(null), "");
  assert.equal(normalizeDocumentStatus(123), "");
  assert.equal(normalizeDocumentStatus("whatever"), "whatever");
});

/* ==================== 2. 列表 / 详情状态映射 ==================== */

test("状态映射包含删除中（列表与详情共用同一份）", () => {
  assert.equal(STATUS_META.deleting.text, "删除中");
  assert.equal(STATUS_META.deleting.tone, "info");
});

test("statusMetaOf：deleting 显示删除中，不显示可检索", () => {
  const meta = statusMetaOf("deleting");
  assert.equal(meta.text, "删除中");
  assert.notEqual(meta.text, STATUS_META.ready.text);
});

test("statusMetaOf：未知状态中性降级，绝不默认成功", () => {
  const meta = statusMetaOf("brand-new-status");
  assert.equal(meta.text, "brand-new-status");
  assert.equal(meta.tone, "");
  assert.notEqual(meta.tone, "ok");
});

test("状态筛选下拉包含删除中选项", () => {
  const values = STATUS_FILTER_OPTIONS.map((o) => o.value);
  assert.ok(values.includes("deleting"));
  assert.ok(values.includes("ready"));
  assert.ok(values.includes("pending"));
  assert.ok(values.includes("failed"));
  assert.ok(values.includes("all"));
});

/* ==================== 3. deleting 文档的操作限制 ==================== */

test("deleting 文档不能重新索引", () => {
  assert.equal(canReindex({ id: 1, status: "deleting" }), false);
  assert.equal(canReindex({ id: 1, status: "ready" }), true);
  assert.equal(canReindex({ id: 1, status: "failed" }), true);
  assert.equal(canReindex(null), false);
});

test("deleting 文档不能编辑 / 更新", () => {
  assert.equal(canEdit({ id: 1, status: "deleting" }), false);
  assert.equal(canEdit({ id: 1, status: "pending" }), true);
  assert.equal(canEdit(null), false);
});

test("deleting 文档可以再次发起删除（重试入口）", () => {
  assert.equal(canDelete({ id: 1, status: "deleting" }), true);
  assert.equal(canDelete({ id: 1, status: "ready" }), true);
  assert.equal(canDelete(null), false);
});

test("canOperate 汇总：deleting 一律不可操作", () => {
  assert.equal(canOperate({ id: 1, status: "deleting" }), false);
  assert.equal(canOperate({ id: 1, status: "ready" }), true);
});

/* ==================== 4. 删除失败分类 ==================== */

test("无错误 = 删除完成", () => {
  const r = classifyDeleteFailure(null);
  assert.equal(r.kind, "deleted");
  assert.equal(r.refetch, true);
});

test("503 + 后端固定文案 = 删除未完成、可重试", () => {
  const r = classifyDeleteFailure({
    status: 503,
    statusText: "Service Unavailable",
    data: { detail: DELETE_INCOMPLETE_DETAIL },
  });
  assert.equal(r.kind, "incomplete");
  assert.equal(r.retryable, true);
  assert.equal(r.refetch, true);
});

test("503 + 其它 detail = 不得当成删除已开始", () => {
  for (const detail of ["上游模型不可用", "", undefined, "网关超时"]) {
    const r = classifyDeleteFailure({
      status: 503,
      statusText: "Service Unavailable",
      data: detail === undefined ? {} : { detail },
    });
    assert.equal(r.kind, "other_503", String(detail));
    assert.equal(r.retryable, false, String(detail));
    assert.equal(r.refetch, true, String(detail));
  }
});

test("503 + 非 JSON 响应体 = 其它 503", () => {
  const r = classifyDeleteFailure({ status: 503, statusText: "Service Unavailable", data: "<html>" });
  assert.equal(r.kind, "other_503");
  assert.equal(r.retryable, false);
});

test("409 = 账号永久删除隔离（文档状态未改变）", () => {
  const r = classifyDeleteFailure({ status: 409, data: { detail: "该账号正在被永久删除" } });
  assert.equal(r.kind, "fenced");
  assert.equal(r.retryable, false);
  assert.equal(r.refetch, true);
});

test("404 = 文档不存在", () => {
  const r = classifyDeleteFailure({ status: 404, data: { detail: "文档不存在" } });
  assert.equal(r.kind, "not_found");
  assert.equal(r.refetch, true);
});

test("超时 / 网络错误 / 取消 分别归类，且都必须重新查询", () => {
  assert.equal(classifyDeleteFailure({ status: 0, statusText: "TIMEOUT" }).kind, "timeout");
  assert.equal(classifyDeleteFailure({ status: 0, statusText: "NETWORK_ERROR" }).kind, "network");
  assert.equal(classifyDeleteFailure({ status: 0, statusText: "ABORTED" }).kind, "aborted");
  for (const st of ["TIMEOUT", "NETWORK_ERROR", "ABORTED"]) {
    assert.equal(classifyDeleteFailure({ status: 0, statusText: st }).refetch, true, st);
  }
});

test("其它 5xx / 4xx 归类", () => {
  assert.equal(classifyDeleteFailure({ status: 500 }).kind, "server_error");
  assert.equal(classifyDeleteFailure({ status: 502 }).kind, "server_error");
  assert.equal(classifyDeleteFailure({ status: 422 }).kind, "client_error");
  assert.equal(classifyDeleteFailure({ status: 200 }).kind, "unknown");
});

/* ==================== 5. 删除后的展示决策 ==================== */

test("服务端确认行已消失 → 删除完成（无论前端请求成败）", () => {
  for (const kind of ["deleted", "incomplete", "timeout", "network", "other_503"]) {
    const d = resolveDeleteOutcome({ kind }, { state: "gone", doc: null });
    assert.equal(d.closeDialog, true, kind);
    assert.equal(d.clearDetail, true, kind);
    assert.equal(d.reloadList, true, kind);
    assert.equal(d.keepRow, false, kind);
    assert.equal(d.offerRetry, false, kind);
    assert.equal(d.tone, "ok", kind);
  }
});

test("删除成功后的状态刷新：204 + 服务端已消失", () => {
  const d = resolveDeleteOutcome({ kind: "deleted" }, { state: "gone", doc: null });
  assert.equal(d.title, "文档已删除");
  assert.equal(d.keepRow, false);
});

test("503 可重试 + 服务端仍是 deleting → 保留记录 + 提供重试", () => {
  const d = resolveDeleteOutcome(
    { kind: "incomplete" },
    { state: "present", doc: { id: 1, status: "deleting" } },
  );
  assert.equal(d.keepRow, true);
  assert.equal(d.offerRetry, true);
  assert.equal(d.closeDialog, true);
  assert.equal(d.clearDetail, false);
  assert.equal(d.reloadList, true);
  assert.equal(d.tone, "warn");
});

test("超时后服务端仍是 deleting → 保留删除中状态并提供重试", () => {
  const d = resolveDeleteOutcome(
    { kind: "timeout" },
    { state: "present", doc: { id: 1, status: "deleting" } },
  );
  assert.equal(d.keepRow, true);
  assert.equal(d.offerRetry, true);
});

test("超时后服务端已删完 → 按删除完成展示（不以前端请求判断）", () => {
  const d = resolveDeleteOutcome({ kind: "timeout" }, { state: "gone", doc: null });
  assert.equal(d.keepRow, false);
  assert.equal(d.tone, "ok");
});

test("重新查询也失败 → 不移除记录，如实报错", () => {
  const d = resolveDeleteOutcome({ kind: "timeout" }, { state: "unknown", doc: null });
  assert.equal(d.keepRow, true);
  assert.equal(d.closeDialog, false);
  assert.equal(d.reloadList, false);
  assert.equal(d.tone, "bad");
  assert.equal(d.offerRetry, true);
});

test("其它 503 + 服务端不是 deleting → 不得误导为删除已开始", () => {
  const d = resolveDeleteOutcome(
    { kind: "other_503" },
    { state: "present", doc: { id: 1, status: "ready" } },
  );
  assert.equal(d.tone, "bad");
  assert.equal(d.offerRetry, false);
  assert.equal(d.keepRow, true);
  assert.equal(d.title, "删除失败");
});

test("409 fenced + 服务端不是 deleting → 文档状态未改变", () => {
  const d = resolveDeleteOutcome(
    { kind: "fenced" },
    { state: "present", doc: { id: 1, status: "ready" } },
  );
  assert.equal(d.closeDialog, false);
  assert.equal(d.offerRetry, false);
  assert.equal(d.keepRow, true);
});

test("404 + 服务端已消失 → 按已不存在处理", () => {
  const d = resolveDeleteOutcome({ kind: "not_found" }, { state: "gone", doc: null });
  assert.equal(d.keepRow, false);
  assert.equal(d.tone, "ok");
});

test("204 但服务端仍能查到 → 如实提示不一致，不擅自移除", () => {
  const d = resolveDeleteOutcome(
    { kind: "deleted" },
    { state: "present", doc: { id: 1, status: "ready" } },
  );
  assert.equal(d.keepRow, true);
  assert.equal(d.tone, "warn");
  assert.equal(d.reloadList, true);
});

test("deleting 文档绝不会被展示决策改成 ready", () => {
  const d = resolveDeleteOutcome(
    { kind: "incomplete" },
    { state: "present", doc: { id: 1, status: "deleting" } },
  );
  assert.equal(d.keepRow, true);
  assert.notEqual(d.tone, "ok");
});

/* ==================== 6. 重试与重复点击 ==================== */

test("canStartDelete：无文档 / 在途请求时拒绝", () => {
  assert.equal(canStartDelete({ doc: { id: 1 }, submitting: false }), true);
  assert.equal(canStartDelete({ doc: { id: 1 }, submitting: true }), false);
  assert.equal(canStartDelete({ doc: null, submitting: false }), false);
  assert.equal(canStartDelete(null), false);
  assert.equal(canStartDelete(undefined), false);
});

test("用户主动重试：deleting 文档仍可发起删除", () => {
  const doc = { id: 7, status: "deleting" };
  assert.equal(canDelete(doc), true);
  assert.equal(canStartDelete({ doc, submitting: false }), true);
});

/* ==================== 7. 页面刷新后仍按服务端状态 ==================== */

test("刷新后仅凭服务端数据即可识别删除中（无任何前端内存标记）", () => {
  const freshFromServer = { id: 3, title: "t", status: "deleting", status_detail: "vectors:RuntimeError" };
  assert.equal(isDeletingDoc(freshFromServer), true);
  assert.equal(canReindex(freshFromServer), false);
  assert.equal(canEdit(freshFromServer), false);
  assert.equal(statusMetaOf(freshFromServer.status).text, "删除中");
});

/* ==================== 8. 组件源码级断言 ==================== */

test("DocumentItem 接入状态守卫并禁用不适用操作", () => {
  const src = read("components/DocumentItem.vue");
  assert.ok(src.includes("canReindex"), "列表行必须用 canReindex 禁用重新索引");
  assert.ok(src.includes("canEdit"), "列表行必须用 canEdit 禁用编辑");
  assert.ok(src.includes("isDeletingDoc"), "列表行必须识别后端 deleting");
  assert.ok(src.includes("statusMetaOf"), "列表行必须用共享状态映射");
  assert.ok(src.includes("重试删除"), "列表行必须提供重试入口");
});

test("DocumentsView 详情面板与列表保持同一套守卫", () => {
  const src = read("views/DocumentsView.vue");
  assert.ok(src.includes("canReindex(detail.doc)"), "详情必须用 canReindex");
  assert.ok(src.includes("canEdit(detail.doc)"), "详情必须用 canEdit");
  assert.ok(src.includes("isDeletingDoc(detail.doc)"), "详情必须识别 deleting");
  assert.ok(src.includes("重试删除"), "详情必须提供重试入口");
});

test("DocumentsView 删除后必须重新查询服务端状态", () => {
  const src = read("views/DocumentsView.vue");
  assert.ok(src.includes("refetchDocumentState"), "必须实现重新查询");
  assert.ok(src.includes("classifyDeleteFailure"), "必须分类失败类型");
  assert.ok(src.includes("resolveDeleteOutcome"), "必须按服务端状态决定展示");
  assert.ok(src.includes("canStartDelete(del)"), "必须防重复点击");
});

test("DocumentsView 不得本地先删列表", () => {
  const src = read("views/DocumentsView.vue");
  assert.ok(!src.includes("docs.value.splice"), "不得本地移除数组元素");
  assert.ok(!src.includes("docs.value = docs.value.filter"), "不得本地过滤删除");
});

test("前端不得伪造 ready 状态", () => {
  for (const p of ["components/DocumentItem.vue", "views/DocumentsView.vue"]) {
    const src = read(p);
    assert.ok(!/status\s*[:=]\s*["']ready["']/.test(src), `${p} 不得写入 ready`);
  }
});

/* ==================== 汇总 ==================== */

if (failures.length) {
  console.error(`\n✗ ${failures.length} 项失败 / ${passed + failures.length} 项：`);
  for (const f of failures) console.error(`  - ${f.name}\n    ${f.message}`);
  process.exit(1);
}
console.log(`✓ 全部通过：${passed} 项断言`);
