/**
 * 扩展能力纯逻辑的断言脚本（零依赖，直接 `node tests/extensions.check.mjs`）。
 *
 * 为什么不用 vitest：本项目没有测试框架，也没有装任何测试依赖；
 * 为一个纯函数模块引入一套框架 + 依赖，收益远小于成本。
 * 这里只依赖 Node 内置的 assert，跑的也是真实的 src 代码（不是复制一份）。
 *
 * 覆盖的是**最容易出错、且出错后果最严重**的部分：
 *   - 请求体是否会被多塞字段（会破坏旧聊天接口）；
 *   - 缺失字段是否会被猜成 connected / available（会造成假状态）。
 */
import assert from "node:assert/strict";

import {
  MCP_CONNECTION_STATUS,
  MCP_SERVER_ACTION,
  SKILL_AVAILABILITY,
  TOOL_PERMISSION,
  buildChatPayload,
  canStartServerAction,
  connectionMeta,
  filterSkills,
  formatBool,
  formatToolCount,
  normalizeConnectionStatus,
  normalizeMcpServer,
  normalizeMcpServerList,
  normalizeMcpTool,
  normalizeSkill,
  normalizeSkillList,
  normalizeTransport,
  selectableSkills,
  serverPendingAction,
  setServerPendingAction,
  transportLabel,
} from "../src/utils/extensions.js";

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

/* ==================== 聊天请求体（最关键） ==================== */

test("未选 Skill：请求体不含 skill_name 键", () => {
  const p = buildChatPayload({ question: "q", threadId: "t1", skillName: "" });
  assert.deepEqual(p, { question: "q", thread_id: "t1" });
  assert.equal(Object.prototype.hasOwnProperty.call(p, "skill_name"), false);
});

test("未选 Skill（undefined / null）：同样不含 skill_name", () => {
  assert.deepEqual(buildChatPayload({ question: "q", threadId: "t1" }), {
    question: "q",
    thread_id: "t1",
  });
  assert.deepEqual(buildChatPayload({ question: "q", threadId: "t1", skillName: null }), {
    question: "q",
    thread_id: "t1",
  });
});

test("纯空白 Skill 名视为未选择", () => {
  const p = buildChatPayload({ question: "q", threadId: "t1", skillName: "   " });
  assert.equal(Object.prototype.hasOwnProperty.call(p, "skill_name"), false);
});

test("选了 Skill：只多一个 skill_name，值已 trim", () => {
  const p = buildChatPayload({ question: "q", threadId: "t1", skillName: "  rag-evaluation " });
  assert.deepEqual(p, { question: "q", thread_id: "t1", skill_name: "rag-evaluation" });
});

test("请求体只传名称，不传 Skill 全文", () => {
  const p = buildChatPayload({ question: "q", threadId: "t1", skillName: "document-ingest" });
  assert.deepEqual(Object.keys(p).sort(), ["question", "skill_name", "thread_id"]);
  assert.equal(typeof p.skill_name, "string");
});

/* ==================== 状态归一化：不猜 ==================== */

test("连接状态：缺失/未知一律 unknown，不猜成 connected", () => {
  for (const v of [undefined, null, "", "   ", "whatever", 0, false]) {
    assert.equal(normalizeConnectionStatus(v), MCP_CONNECTION_STATUS.UNKNOWN, String(v));
  }
});

test("连接状态：同义值收敛", () => {
  assert.equal(normalizeConnectionStatus("CONNECTED"), MCP_CONNECTION_STATUS.CONNECTED);
  assert.equal(normalizeConnectionStatus("ok"), MCP_CONNECTION_STATUS.CONNECTED);
  assert.equal(normalizeConnectionStatus("offline"), MCP_CONNECTION_STATUS.DISCONNECTED);
  assert.equal(normalizeConnectionStatus("timeout"), MCP_CONNECTION_STATUS.ERROR);
});

test("状态徽标文案与色调齐全", () => {
  assert.equal(connectionMeta(MCP_CONNECTION_STATUS.CONNECTED).label, "已连接");
  assert.equal(connectionMeta(MCP_CONNECTION_STATUS.ERROR).tone, "bad");
  assert.equal(connectionMeta("不存在的状态").label, "状态未知");
});

test("传输方式归一化", () => {
  assert.equal(normalizeTransport("stdio"), "stdio");
  assert.equal(normalizeTransport("streamable_http"), "http");
  assert.equal(normalizeTransport("Streamable HTTP"), "http");
  assert.equal(normalizeTransport("grpc"), "unknown");
  assert.equal(transportLabel("streamable_http"), "Streamable HTTP");
  assert.equal(transportLabel(undefined), "未知传输");
});

/* ==================== MCP Server / Tool ==================== */

test("空对象归一化：不伪造任何状态", () => {
  const s = normalizeMcpServer({});
  assert.equal(s.status, MCP_CONNECTION_STATUS.UNKNOWN);
  assert.equal(s.toolCount, null);
  assert.equal(s.enabled, null);
  assert.equal(s.updatedAt, "");
  assert.equal(s.configSummary, null);
});

test("tool_count 缺失 = null（显示「—」而不是 0）", () => {
  assert.equal(normalizeMcpServer({ name: "x" }).toolCount, null);
  assert.equal(normalizeMcpServer({ name: "x", tool_count: 0 }).toolCount, 0);
  assert.equal(formatToolCount(null), "—");
  assert.equal(formatToolCount(0), "0");
});

test("Server 列表统计：优先用后端 summary", () => {
  const res = normalizeMcpServerList({
    items: [{ name: "a", status: "connected", tool_count: 2 }],
    summary: { total: 9, connected: 4, tool_count: 20 },
  });
  assert.deepEqual(res.summary, { total: 9, connected: 4, toolCount: 20 });
});

test("Server 列表统计：没有 summary 时按真实条目推导", () => {
  const res = normalizeMcpServerList([
    { name: "a", status: "connected", tool_count: 2 },
    { name: "b", status: "error", tool_count: 1 },
    { name: "c", status: "unknown" },
  ]);
  assert.equal(res.summary.total, 3);
  assert.equal(res.summary.connected, 1);
  assert.equal(res.summary.toolCount, 3);
});

test("Tool 权限归一化", () => {
  assert.equal(normalizeMcpTool({ permission: "read_only" }).permission, TOOL_PERMISSION.ALLOWED);
  assert.equal(normalizeMcpTool({ permission: "write" }).permission, TOOL_PERMISSION.CONFIRM);
  assert.equal(normalizeMcpTool({ permission: "denied" }).permission, TOOL_PERMISSION.BLOCKED);
  assert.equal(normalizeMcpTool({}).permission, TOOL_PERMISSION.UNKNOWN);
});

test("Tool 是否需确认：缺失为 null，不默认 false", () => {
  assert.equal(normalizeMcpTool({}).requiresConfirmation, null);
  assert.equal(normalizeMcpTool({ requires_confirmation: true }).requiresConfirmation, true);
  assert.equal(formatBool(null), "—");
});

test("Tool 参数 schema 原样保留，缺失为 null", () => {
  const schema = { type: "object", properties: { a: { type: "string" } } };
  assert.deepEqual(normalizeMcpTool({ input_schema: schema }).inputSchema, schema);
  assert.equal(normalizeMcpTool({}).inputSchema, null);
});

/* ==================== Skill ==================== */

test("Skill 状态：缺失为 unknown，enabled 才收敛", () => {
  assert.equal(normalizeSkill({}).availability, SKILL_AVAILABILITY.UNKNOWN);
  assert.equal(normalizeSkill({ enabled: false }).availability, SKILL_AVAILABILITY.UNAVAILABLE);
  assert.equal(normalizeSkill({ enabled: true }).availability, SKILL_AVAILABILITY.AVAILABLE);
  assert.equal(normalizeSkill({ status: "invalid" }).availability, SKILL_AVAILABILITY.INVALID);
});

test("Skill 摘要字段归一化", () => {
  const s = normalizeSkill({
    name: "x",
    description: "d",
    scenarios: ["a", "b", ""],
    steps: "不是数组",
  });
  assert.deepEqual(s.scenarios, ["a", "b"]);
  assert.deepEqual(s.steps, []);
  assert.equal(s.content, "");
});

test("Skill 列表兼容数组与 {items}", () => {
  assert.equal(normalizeSkillList([{ name: "a" }]).items.length, 1);
  assert.equal(normalizeSkillList({ items: [{ name: "a" }, { name: "b" }] }).items.length, 2);
});

test("前端搜索：名称与描述都能命中，大小写不敏感", () => {
  const items = [
    { name: "rag-evaluation", description: "评测检索效果" },
    { name: "document-ingest", description: "文档入库规范" },
    { name: "legacy-report", description: "旧版周报" },
  ];
  assert.equal(filterSkills(items, "RAG").length, 1);
  assert.equal(filterSkills(items, "评测").length, 1);
  assert.equal(filterSkills(items, "  ").length, 3);
  assert.equal(filterSkills(items, "不存在的关键词").length, 0);
});

test("搜索不修改原数组", () => {
  const items = [{ name: "a", description: "" }];
  const out = filterSkills(items, "");
  assert.notEqual(out, items);
  assert.deepEqual(out, items);
});

test("只有可用 Skill 能进聊天选择器", () => {
  const items = [
    { name: "a", availability: SKILL_AVAILABILITY.AVAILABLE },
    { name: "b", availability: SKILL_AVAILABILITY.UNAVAILABLE },
    { name: "c", availability: SKILL_AVAILABILITY.INVALID },
    { name: "d", availability: SKILL_AVAILABILITY.UNKNOWN },
  ];
  assert.deepEqual(selectableSkills(items).map((s) => s.name), ["a"]);
});

/* ==================== 同一 Server 的操作互斥 ==================== */

test("没有进行中的操作时允许开始", () => {
  assert.equal(canStartServerAction({}, "s1"), true);
  assert.equal(canStartServerAction(null, "s1"), true);
  assert.equal(serverPendingAction({}, "s1"), "");
});

test("同一 Server 有操作在跑时禁止并发开始", () => {
  const pending = setServerPendingAction({}, "s1", MCP_SERVER_ACTION.TEST);
  assert.equal(canStartServerAction(pending, "s1"), false);
  assert.equal(serverPendingAction(pending, "s1"), "test");
});

test("不同 Server 之间互不阻塞", () => {
  const pending = setServerPendingAction({}, "s1", MCP_SERVER_ACTION.TEST);
  assert.equal(canStartServerAction(pending, "s2"), true);
});

test("测试与断开不能同时占用同一个 Server", () => {
  let pending = setServerPendingAction({}, "s1", MCP_SERVER_ACTION.TEST);
  // 模拟 onDisconnect：拿不到锁就直接返回，不会覆盖掉正在跑的 test
  if (canStartServerAction(pending, "s1")) {
    pending = setServerPendingAction(pending, "s1", MCP_SERVER_ACTION.DISCONNECT);
  }
  assert.equal(serverPendingAction(pending, "s1"), "test");
});

test("结束操作后可以重新开始；状态对象不可变", () => {
  const first = setServerPendingAction({}, "s1", MCP_SERVER_ACTION.DISCONNECT);
  const cleared = setServerPendingAction(first, "s1", "");
  assert.equal(serverPendingAction(first, "s1"), "disconnect"); // 旧对象不被改写
  assert.equal(serverPendingAction(cleared, "s1"), "");
  assert.equal(canStartServerAction(cleared, "s1"), true);
});

test("数字 id 与字符串 id 视为同一个 Server", () => {
  const pending = setServerPendingAction({}, 7, MCP_SERVER_ACTION.TEST);
  assert.equal(canStartServerAction(pending, "7"), false);
  assert.equal(serverPendingAction(pending, 7), "test");
});

/* ==================== 汇总 ==================== */

if (failures.length) {
  console.error(`\n✗ ${failures.length} 项失败 / ${passed + failures.length} 项：`);
  for (const f of failures) console.error(`  - ${f.name}\n    ${f.message}`);
  process.exit(1);
}
console.log(`✓ 全部通过：${passed} 项断言`);
