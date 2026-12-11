/**
 * MCP 确认功能的纯逻辑断言（零依赖，`node tests/confirm.check.mjs`）。
 *
 * 覆盖两块最容易出错、且出错代价最高的地方：
 *   1. SSE 解析：confirm 帧会不会被当成 answer、分块到达会不会丢事件；
 *   2. 请求构造与状态机：字段名错一个后端就 422，过期了还让人点就是安全缺口。
 *
 * 不做 DOM 渲染断言（本项目没有组件测试框架），组件部分靠 build + 人工核对。
 */
import assert from "node:assert/strict";

import { isValidAnswerPayload, parseSseFrames } from "../src/api/client.js";
import {
  CONFIRM_STATUS,
  buildConfirmPayload,
  canSubmitConfirm,
  formatRemaining,
  isConfirmExpired,
  normalizeConfirmEvent,
  parseExpiry,
  remainingSeconds,
} from "../src/utils/confirm.js";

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

/* ==================== 一、SSE 解析 ==================== */

const CONFIRM_DATA = {
  request_id: "req-1",
  thread_id: "u7:conv-1",
  tool_name: "fs::read_file",
  server: "fs",
  arguments_hash: "abc123",
  reason: "该工具需要用户确认",
  expires_at: "2026-12-08T00:10:00",
  confirmation_required: true,
};

const CONFIRM_FRAME = `event: confirm\ndata: ${JSON.stringify(CONFIRM_DATA)}\n\n`;

test("confirm 帧能被解析出来，且事件名不是 answer", () => {
  const { frames, rest } = parseSseFrames(CONFIRM_FRAME);
  assert.equal(rest, "");
  assert.equal(frames.length, 1);
  assert.equal(frames[0].event, "confirm");
  assert.notEqual(frames[0].event, "answer");
});

test("confirm 帧的载荷字段完整", () => {
  const { frames } = parseSseFrames(CONFIRM_FRAME);
  const data = JSON.parse(frames[0].data);
  assert.equal(data.request_id, "req-1");
  assert.equal(data.thread_id, "u7:conv-1");
  assert.equal(data.tool_name, "fs::read_file");
  assert.equal(data.confirmation_required, true);
});

test("confirm + answer + done 连续到达时顺序正确", () => {
  const buf =
    CONFIRM_FRAME +
    'event: answer\ndata: {"answer":"该操作需要你确认后才能执行。","sources":[],"status":"confirmation_required"}\n\n' +
    'event: done\ndata: {"elapsed_ms":12,"confirmation_required":true}\n\n';

  const { frames } = parseSseFrames(buf);
  assert.deepEqual(frames.map((f) => f.event), ["confirm", "answer", "done"]);
  assert.equal(JSON.parse(frames[2].data).confirmation_required, true);
});

test("分块到达时不会丢帧（半帧留在 rest 里）", () => {
  const half = CONFIRM_FRAME.slice(0, 40);
  const first = parseSseFrames(half);
  assert.equal(first.frames.length, 0);
  assert.equal(first.rest, half);

  const second = parseSseFrames(first.rest + CONFIRM_FRAME.slice(40));
  assert.equal(second.frames.length, 1);
  assert.equal(second.frames[0].event, "confirm");
});

test("中文内容不会被截断或乱码", () => {
  const data = { ...CONFIRM_DATA, reason: "该工具会写入文件，需要你确认后才能执行。" };
  const { frames } = parseSseFrames(`event: confirm\ndata: ${JSON.stringify(data)}\n\n`);
  assert.equal(JSON.parse(frames[0].data).reason, data.reason);
});

test("确认提示文案是有效 answer 载荷（否则前端会误触发降级重试）", () => {
  // 后端在暂停时仍会发一帧 answer（提示文案），前端以它判断"本轮有没有拿到正文"。
  // 若这帧被判为无效，AgentView 会走 /chat/agent 降级，而那时记录是
  // awaiting_confirmation，降级只会拿到 409。
  assert.equal(isValidAnswerPayload({ answer: "该操作需要你确认后才能执行。" }), true);
  assert.equal(isValidAnswerPayload({ answer: "   " }), false);
});

/* ==================== 二、事件规范化 ==================== */

test("合法 confirm 事件被规范化", () => {
  const conf = normalizeConfirmEvent(CONFIRM_DATA);
  assert.ok(conf);
  assert.equal(conf.requestId, "req-1");
  assert.equal(conf.threadId, "u7:conv-1");
  assert.equal(conf.toolName, "fs::read_file");
  assert.equal(conf.server, "fs");
  assert.equal(conf.argumentsHash, "abc123");
  assert.equal(conf.status, CONFIRM_STATUS.PENDING);
});

test("缺少 confirmation_required 的事件不当作确认", () => {
  const { confirmation_required, ...rest } = CONFIRM_DATA;
  assert.equal(normalizeConfirmEvent(rest), null);
});

test("confirmation_required 为假值时不当作确认", () => {
  assert.equal(normalizeConfirmEvent({ ...CONFIRM_DATA, confirmation_required: "true" }), null);
  assert.equal(normalizeConfirmEvent({ ...CONFIRM_DATA, confirmation_required: 1 }), null);
});

test("缺少 request_id 或 thread_id 时拒绝（无法绑定）", () => {
  assert.equal(normalizeConfirmEvent({ ...CONFIRM_DATA, request_id: "" }), null);
  assert.equal(normalizeConfirmEvent({ ...CONFIRM_DATA, thread_id: "" }), null);
});

test("非对象输入不会崩", () => {
  for (const bad of [null, undefined, "x", 1, []]) {
    assert.equal(normalizeConfirmEvent(bad), null);
  }
});

test("参数预览被规范化成可展示的行（后端已脱敏）", () => {
  const conf = normalizeConfirmEvent({
    ...CONFIRM_DATA,
    arguments: {
      path: "/etc/hosts",
      mode: "r",
      token: "***（已脱敏，长度 40）",
      nested: { a: 1, b: [1, 2] },
    },
  });
  assert.ok(conf);
  assert.equal(conf.arguments.length, 4);
  const byName = Object.fromEntries(conf.arguments.map((r) => [r.name, r]));
  assert.equal(byName.path.value, "/etc/hosts");
  assert.equal(byName.mode.value, "r");
  assert.equal(byName.nested.value, JSON.stringify({ a: 1, b: [1, 2] }, null, 2));
  // 后端脱敏占位必须被识别出来，UI 据此加提示
  assert.equal(byName.token.redacted, true);
  assert.equal(byName.path.redacted, false);
});

test("后端下发的脱敏占位里不含原值，前端也不得还原", () => {
  const conf = normalizeConfirmEvent({
    ...CONFIRM_DATA,
    arguments: { token: "***（已脱敏，长度 40）" },
  });
  const dumped = JSON.stringify(conf);
  assert.equal(dumped.includes("ghp_SECRET"), false);
  // 前端只做展示，不做任何"猜测原值"或二次脱敏
  assert.equal(conf.arguments[0].value, "***（已脱敏，长度 40）");
});

test("arguments 缺失 / 非对象 / 数组时给出空列表，不崩", () => {
  for (const bad of [undefined, null, "x", 1, []]) {
    const conf = normalizeConfirmEvent({ ...CONFIRM_DATA, arguments: bad });
    assert.ok(conf);
    assert.deepEqual(conf.arguments, [], String(bad));
  }
});

test("前端不修改参数值，也不把参数回传当执行依据", () => {
  const conf = normalizeConfirmEvent({
    ...CONFIRM_DATA,
    arguments: { path: "/tmp/a" },
  });
  const payload = buildConfirmPayload({
    threadId: conf.threadId,
    requestId: conf.requestId,
    approved: true,
    argumentsHash: conf.argumentsHash,
  });
  // 请求体里只有四个字段，参数原文不会被回传
  assert.deepEqual(Object.keys(payload).sort(), [
    "approved", "arguments_hash", "request_id", "thread_id",
  ]);
  assert.equal(JSON.stringify(payload).includes("/tmp/a"), false);
});

/* ==================== 三、请求体 ==================== */

test("批准请求字段与后端 Schema 一致", () => {
  const payload = buildConfirmPayload({
    threadId: "u7:conv-1",
    requestId: "req-1",
    approved: true,
    argumentsHash: "abc123",
  });
  assert.deepEqual(payload, {
    thread_id: "u7:conv-1",
    request_id: "req-1",
    approved: true,
    arguments_hash: "abc123",
  });
});

test("拒绝请求 approved 为 false", () => {
  const payload = buildConfirmPayload({
    threadId: "t", requestId: "r", approved: false, argumentsHash: "h",
  });
  assert.equal(payload.approved, false);
});

test("没有 arguments_hash 时不发空串字段", () => {
  const payload = buildConfirmPayload({
    threadId: "t", requestId: "r", approved: true, argumentsHash: "",
  });
  assert.equal("arguments_hash" in payload, false);
});

test("不会凭空生成 user_id 或 tool_name 等后端不接受的字段", () => {
  const payload = buildConfirmPayload({ threadId: "t", requestId: "r", approved: true });
  assert.deepEqual(Object.keys(payload).sort(), ["approved", "request_id", "thread_id"]);
});

/* ==================== 四、过期与可点击 ==================== */

test("过期判定", () => {
  const now = Date.parse("2026-12-08T00:00:00");
  assert.equal(isConfirmExpired("2026-12-08T00:10:00", now), false);
  assert.equal(isConfirmExpired("2026-12-07T23:59:00", now), true);
});

test("没有可用时间时不判过期（交给后端 409 兜底）", () => {
  assert.equal(isConfirmExpired("", Date.now()), false);
  assert.equal(isConfirmExpired("not-a-date", Date.now()), false);
  assert.equal(parseExpiry(""), null);
});

test("剩余秒数不会为负", () => {
  const now = Date.parse("2026-12-08T00:00:00");
  assert.equal(remainingSeconds("2026-12-08T00:01:00", now), 60);
  assert.equal(remainingSeconds("2026-12-07T23:00:00", now), 0);
  assert.equal(remainingSeconds("", now), null);
});

test("剩余时间格式化", () => {
  assert.equal(formatRemaining(12), "12 秒");
  assert.equal(formatRemaining(65), "1 分 05 秒");
  assert.equal(formatRemaining(0), "0 秒");
  assert.equal(formatRemaining(null), "");
});

test("只有 pending 且未过期才能点", () => {
  const future = new Date(Date.now() + 60_000).toISOString();
  const past = new Date(Date.now() - 60_000).toISOString();

  assert.equal(canSubmitConfirm({ status: CONFIRM_STATUS.PENDING, expiresAt: future }), true);
  assert.equal(canSubmitConfirm({ status: CONFIRM_STATUS.PENDING, expiresAt: past }), false);
  for (const status of [
    CONFIRM_STATUS.SUBMITTING,
    CONFIRM_STATUS.APPROVED,
    CONFIRM_STATUS.REJECTED,
    CONFIRM_STATUS.EXPIRED,
    CONFIRM_STATUS.ERROR,
  ]) {
    assert.equal(canSubmitConfirm({ status, expiresAt: future }), false, status);
  }
  assert.equal(canSubmitConfirm(null), false);
});

/* ==================== 汇总 ==================== */

if (failures.length) {
  console.error(`\n✗ ${failures.length} 项失败 / ${passed + failures.length} 项：`);
  for (const f of failures) console.error(`  - ${f.name}\n    ${f.message}`);
  process.exit(1);
}
console.log(`✓ 全部通过：${passed} 项断言`);
