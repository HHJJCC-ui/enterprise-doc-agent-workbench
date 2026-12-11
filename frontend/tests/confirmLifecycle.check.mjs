/**
 * FE-02：confirmToolCall 请求生命周期断言（零依赖，`node tests/confirmLifecycle.check.mjs`）。
 *
 * 覆盖修复点：
 *   · 确认请求必须经过 lifecycle.begin()，与普通提问共用同一把提交闸门；
 *   · AbortSignal 真实传递到传输层，用户取消 / 组件卸载能中止请求；
 *   · 旧请求（已作废 / 已被新请求接管）的迟到帧与 finally 不写新状态；
 *   · 取消不伪装成"服务端一定没执行"，409 仍如实提示冲突；
 *   · 请求结束后生命周期正确释放。
 */
import assert from "node:assert/strict";

import { ApiError } from "../src/api/client.js";
import { CONFIRM_STATUS, normalizeConfirmEvent } from "../src/utils/confirm.js";
import {
  CONFIRM_ABORT_NOTICE,
  CONFIRM_CONFLICT_NOTICE,
  createConfirmController,
} from "../src/utils/confirmRequest.js";
import { createRequestLifecycle } from "../src/utils/requestLifecycle.js";

let passed = 0;
const failures = [];

async function test(name, fn) {
  try {
    await fn();
    passed += 1;
  } catch (err) {
    failures.push({ name, message: err && err.message ? err.message : String(err) });
  }
}

const FUTURE = new Date(Date.now() + 5 * 60 * 1000).toISOString();

function makeMsg(overrides = {}) {
  const confirm = normalizeConfirmEvent({
    request_id: "req-1",
    thread_id: "u7:conv-1",
    tool_name: "fs::read_file",
    server: "fs",
    arguments_hash: "hash-1",
    reason: "需要确认",
    expires_at: FUTURE,
    confirmation_required: true,
    ...overrides,
  });
  return { id: 1, confirm };
}

function makeController(transportImpl) {
  const lifecycle = createRequestLifecycle();
  const calls = [];
  const transport = async (payload, opts) => {
    calls.push({ payload, opts });
    return transportImpl(payload, opts, calls.length);
  };
  const controller = createConfirmController({ lifecycle, transport });
  return { lifecycle, controller, calls };
}

const PAYLOAD = { thread_id: "u7:conv-1", request_id: "req-1", approved: true };

async function main() {
  /* ---------------- 1. 正常确认 ---------------- */
  await test("正常确认：调用传输层、带 AbortSignal、状态 APPROVED、生命周期释放", async () => {
    const { lifecycle, controller, calls } = makeController(async () => ({ answer: true }));
    const msg = makeMsg();
    const result = await controller.submit({ msg, approved: true, payload: PAYLOAD });

    assert.equal(result.started, true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].payload, PAYLOAD);
    assert.ok(calls[0].opts.signal instanceof AbortSignal, "signal 必须是 AbortSignal");
    assert.equal(msg.confirm.status, CONFIRM_STATUS.APPROVED);
    assert.equal(lifecycle.current(), null);
  });

  /* ---------------- 2. AbortSignal 真实传递 ---------------- */
  await test("AbortSignal：lifecycle 作废时会中止确认请求", async () => {
    let captured = null;
    const { lifecycle, controller } = makeController(
      (payload, opts) => new Promise((resolve, reject) => {
        captured = opts.signal;
        opts.signal.addEventListener("abort", () =>
          reject(new ApiError("请求已取消", { status: 0, statusText: "ABORTED" })));
        setTimeout(resolve, 50);
      }),
    );
    const msg = makeMsg();
    const task = controller.submit({ msg, approved: true, payload: PAYLOAD });
    const req = lifecycle.current();
    lifecycle.invalidate();
    req.ctrl.abort();
    const result = await task;
    assert.equal(captured.aborted, true);
    assert.equal(result.started, true);
  });

  /* ---------------- 3. 用户主动取消 ---------------- */
  await test("用户取消：回到 PENDING 并如实提示，不伪装成普通失败", async () => {
    const { controller } = makeController(async () => {
      throw new ApiError("请求已取消", { status: 0, statusText: "ABORTED" });
    });
    const msg = makeMsg();
    const result = await controller.submit({ msg, approved: true, payload: PAYLOAD });

    assert.equal(result.aborted, true);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.PENDING);
    assert.equal(msg.confirm.error, CONFIRM_ABORT_NOTICE);
    assert.match(msg.confirm.error, /可能已受理/);
  });

  /* ---------------- 4. 组件卸载 ---------------- */
  await test("组件卸载：作废后旧请求的迟到事件不再写状态", async () => {
    let release;
    const { lifecycle, controller } = makeController(
      () => new Promise((resolve) => { release = resolve; }),
    );
    const msg = makeMsg();
    const seen = [];
    const task = controller.submit({
      msg,
      approved: true,
      payload: PAYLOAD,
      hooks: { onEvent: (event) => seen.push(event) },
    });
    // 组件卸载路径：invalidate + abort
    const req = lifecycle.invalidate();
    req.ctrl.abort();
    release();
    const result = await task;

    assert.equal(result.stale, true);
    assert.deepEqual(seen, []);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.PENDING);
  });

  /* ---------------- 5. 请求未完成时再次点击 ---------------- */
  await test("重复点击：确认在途时第二次提交被拒绝，传输层只调用一次", async () => {
    const { controller, calls } = makeController(
      () => new Promise((resolve) => setTimeout(resolve, 30)),
    );
    const msg = makeMsg();
    const first = controller.submit({ msg, approved: true, payload: PAYLOAD });
    const second = await controller.submit({ msg, approved: true, payload: PAYLOAD });

    assert.equal(second.started, false);
    assert.ok(["busy", "not-submittable"].includes(second.reason));
    assert.equal(calls.length, 1);
    await first;
  });

  /* ---------------- 6. 完成后生命周期结束 ---------------- */
  await test("正常结束后：running 释放、可立即发起下一轮", async () => {
    const { lifecycle, controller } = makeController(async () => ({}));
    const msg = makeMsg();
    let released = null;
    await controller.submit({
      msg,
      approved: false,
      payload: PAYLOAD,
      hooks: { onSettled: (value) => { released = value; } },
    });
    assert.equal(released, true);
    assert.equal(lifecycle.current(), null);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.REJECTED);
  });

  /* ---------------- 7. 取消后的迟到帧 ---------------- */
  await test("取消后旧请求不再写组件状态（迟到 onEvent 被丢弃）", async () => {
    let emit;
    const { lifecycle, controller } = makeController(
      (payload, opts) => new Promise((resolve) => { emit = opts.onEvent; setTimeout(resolve, 20); }),
    );
    const msg = makeMsg();
    const seen = [];
    const task = controller.submit({
      msg, approved: true, payload: PAYLOAD,
      hooks: { onEvent: (event) => seen.push(event) },
    });
    emit("answer", { answer: "迟到回答" });     // 在途：应当被处理
    lifecycle.invalidate();                     // 取消 / 卸载
    emit("answer", { answer: "更迟的回答" });   // 作废后：必须丢弃
    await task;
    assert.deepEqual(seen, ["answer"]);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.PENDING);
  });

  /* ---------------- 8. 服务端已执行但前端超时 ---------------- */
  await test("前端超时：回到 PENDING，不宣称服务端一定未执行", async () => {
    const { controller } = makeController(async () => {
      throw new ApiError("首字节超时（60000ms）", { status: 0, statusText: "TIMEOUT" });
    });
    const msg = makeMsg();
    const result = await controller.submit({ msg, approved: true, payload: PAYLOAD });
    assert.equal(result.aborted, false);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.PENDING);
    assert.ok(msg.confirm.error.length > 0);
    assert.doesNotMatch(msg.confirm.error, /一定没有执行|未执行/);
  });

  /* ---------------- 9. MCP-03 指纹漂移 409 ---------------- */
  await test("MCP-03：指纹漂移 409 如实显示冲突，不自动重试", async () => {
    const { controller, calls } = makeController(async () => {
      throw new ApiError("工具定义已变化或无法核对", { status: 409, statusText: "Conflict" });
    });
    const msg = makeMsg();
    await controller.submit({ msg, approved: true, payload: PAYLOAD });
    assert.equal(calls.length, 1);
    assert.equal(msg.confirm.status, CONFIRM_STATUS.ERROR);
    assert.ok(msg.confirm.error.includes(CONFIRM_CONFLICT_NOTICE));
  });

  /* ---------------- 10. 旧请求不影响新请求 ---------------- */
  await test("旧确认不影响新确认：新请求接管后旧结果被丢弃", async () => {
    const pending = [];
    const { lifecycle, controller } = makeController(
      () => new Promise((resolve) => pending.push(resolve)),
    );
    const msgA = makeMsg();
    const taskA = controller.submit({ msg: msgA, approved: true, payload: PAYLOAD });
    lifecycle.invalidate();                 // 旧请求作废

    const msgB = makeMsg();
    const taskB = controller.submit({ msg: msgB, approved: false, payload: PAYLOAD });
    pending.forEach((resolve) => resolve({}));
    await Promise.all([taskA, taskB]);

    assert.equal(msgA.confirm.status, CONFIRM_STATUS.PENDING);  // 旧卡片不被写
    assert.equal(msgB.confirm.status, CONFIRM_STATUS.REJECTED); // 新卡片正常结算
    assert.equal(lifecycle.current(), null);
  });

  /* ---------------- 11. 过期卡片 / 重复状态 ---------------- */
  await test("不可提交的卡片（已终态 / 已过期）不发起请求", async () => {
    const { controller, calls } = makeController(async () => ({}));
    const expired = makeMsg({ expires_at: new Date(Date.now() - 1000).toISOString() });
    const expiredResult = await controller.submit({ msg: expired, approved: true, payload: PAYLOAD });

    const done = makeMsg();
    done.confirm.status = CONFIRM_STATUS.APPROVED;
    const doneResult = await controller.submit({ msg: done, approved: true, payload: PAYLOAD });

    assert.equal(expiredResult.started, false);
    assert.equal(doneResult.started, false);
    assert.equal(calls.length, 0);
  });

  /* ---------------- 12. 生效中的新确认卡片不被旧结果覆盖 ---------------- */
  await test("确认后模型又要求新确认：旧卡片结果不覆盖新卡片", async () => {
    let resolveTransport;
    const { controller } = makeController(
      () => new Promise((resolve) => { resolveTransport = resolve; }),
    );
    const msg = makeMsg();
    const confA = msg.confirm;
    const task = controller.submit({ msg, approved: true, payload: PAYLOAD });
    // 流内又来了一个新的 confirm（同一个消息对象）
    const confB = normalizeConfirmEvent({
      request_id: "req-2", thread_id: "u7:conv-1", tool_name: "fs::write",
      server: "fs", arguments_hash: "hash-2", expires_at: FUTURE,
      confirmation_required: true,
    });
    msg.confirm = confB;
    resolveTransport({});
    await task;

    assert.equal(confA.status, CONFIRM_STATUS.SUBMITTING); // 旧卡片保持原态，不误标 approved
    assert.equal(confB.status, CONFIRM_STATUS.PENDING);    // 新卡片等待用户处理
  });

  /* ---------------- 汇总 ---------------- */
  if (failures.length) {
    console.error(`\nFE-02 confirm lifecycle: ${passed} passed, ${failures.length} failed`);
    for (const f of failures) console.error(`  ✗ ${f.name}\n    ${f.message}`);
    process.exitCode = 1;
    return;
  }
  console.log(`FE-02 confirm lifecycle: ${passed} passed, 0 failed`);
}

main();
