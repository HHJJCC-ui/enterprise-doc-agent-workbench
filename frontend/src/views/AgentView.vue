<script setup>
/**
 * Agent 智能问答工作台（Task 19 SSE + Task 20a 会话 CRUD）。
 *
 * 数据流（契约保持不变）：
 *   GET/POST/PATCH/DELETE /api/v1/conversations → 选中会话
 *   → POST /api/v1/chat/stream {question, thread_id} → SSE 帧 → 增量更新。
 *
 *   🔴 F-B02：本轮 SSE 与其降级共用同一个 `Idempotency-Key` Header（req.id），
 *      请求体仍只有 {question, thread_id}，不新增字段。
 *
 * 🔴 thread_id 由后端生成，前端只保存与回传，绝不自己拼 u{user_id}: 前缀。
 * 🔴 答案渲染只用结构化 Markdown 白名单，绝不用 v-html。
 * 🔴 执行过程只由真实 SSE 事件（stage / tool / answer / error / done）驱动，
 *    不伪造任何阶段、进度或状态。
 * 🔴 切换会话会从 GET /conversations/{id}/messages 回放历史（Task 20c），
 *    只回放服务端真实存在的 user/assistant 正文；sources / steps / model / time
 *    后端不返回，一律留空，不伪造。受 Task 18 裁剪限制最多最近 5 轮。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";

import { api, ApiError, confirmToolCall, isValidAnswerPayload, streamChat } from "@/api/client";
import {
  buildConfirmPayload,
  normalizeConfirmEvent,
} from "@/utils/confirm.js";
import { createConfirmController } from "@/utils/confirmRequest.js";
import { createRequestLifecycle, shouldSkipFallback } from "@/utils/requestLifecycle";
import { describeToolEvent } from "@/utils/toolEvent";
import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import ChatInput from "@/components/ChatInput.vue";
import ChatMessage from "@/components/ChatMessage.vue";
import ChatSessions from "@/components/ChatSessions.vue";
import McpConfirmCard from "@/components/McpConfirmCard.vue";
import SkillPicker from "@/components/SkillPicker.vue";
import { skillApi } from "@/api/skillApi.js";
import { MOCK_ENABLED } from "@/api/extensionsMock.js";
import { currentUser } from "@/composables/useAuth";
import { toast } from "@/composables/useToast";
import { buildChatPayload, selectableSkills } from "@/utils/extensions.js";

const MAX_Q = 500;
const STORAGE_PREFIX = "aiProject.agent.conv.";

const question = ref("");
const messages = ref([]);
const running = ref(false);

const conversations = ref([]);
const activeId = ref(null);
const ready = ref(false);
const historyLoading = ref(false);
const deleteTarget = ref(null);
const sessionsOpen = ref(false);
const chatScroll = ref(null);
const composer = ref(null);

/**
 * 本轮使用的 Skill（只存**名称**，不存全文）。
 *
 * 🔴 默认空字符串 = 默认 Agent，请求体里不会出现 skill_name 字段。
 * 🔴 这是「输入区的下一次发送设置」，不随会话切换而清空；
 *    每条消息自己保存发送时的快照（msg.skillName），展示以快照为准。
 */
const selectedSkill = ref("");
const skillList = ref([]);
const skillLoading = ref(false);
const skillError = ref("");

/**
 * F-03 请求状态与生命周期（详见 @/utils/requestLifecycle.js）：
 *   lifecycle.current() 当前在途请求 token（request_id / AbortController / assistant 消息）；
 *   ctrl                当前 AbortController 的共享镜像，权威引用是 req.ctrl；
 *   currentAssistant    当前正在生成的 assistant 消息对象（与 req.assistant 同一对象）；
 *   seq                 消息 / 步骤的本地渲染 ID，与 request_id 完全独立；
 *   historySeq          历史回放请求序号（Task 20c 既有机制，不受 F-03 影响）。
 * 🔴 ctrl / currentAssistant / running 只在 lifecycle.finish() 允许释放时清理，
 *    旧请求的 finally 不得清除新请求的状态。历史消息 ID 不受 request_id 影响。
 */
const lifecycle = createRequestLifecycle();
let ctrl = null;
let seq = 0;
let currentAssistant = null;
let historySeq = 0;
/**
 * F-04-C：被在途 Agent 请求推迟落地的历史票据（不重复发请求）。
 * 消费点不是 watch(running)，而是 F-03 finish() 的同步 release 返回值，
 * 见 applyHistory / flushDeferredHistory 的说明。
 */
let deferredHistory = null;

/**
 * F-04-B：身份键只取后端 UserRead 的 id（fallback username）。
 * 实测契约：`UserRead = {id, username, created_at}`，`id` 是数据库主键。
 * currentUser 是 ref，loadMe() 每次都会赋一个新对象；若按对象引用 watch，
 * 「同一用户的普通数据刷新」会被误判成切换账号，进而清空会话、废弃在途请求。
 */
function userIdentity(u) {
  if (!u) return null;
  return `${u.id ?? ""}:${u.username ?? ""}`;
}

const active = computed(() => conversations.value.find((c) => c.id === activeId.value) || null);
const threadId = computed(() => active.value?.thread_id || "");
const storageKey = computed(() => `${STORAGE_PREFIX}${currentUser.value?.id ?? 0}`);
const userInitial = computed(() => (currentUser.value?.username || "U").slice(0, 1).toUpperCase());

/**
 * F-04-D：只有「当前正在生成的最后一条 assistant」才标 running / streaming。
 * 原实现 `running && m.role === 'assistant'` 会把历史 assistant 也标成生成中。
 * 不新增状态变量，直接由现有 messages / running 推导。
 */
const activeAssistantId = computed(() => {
  if (!running.value) return null;
  const last = messages.value[messages.value.length - 1];
  return last && last.role === "assistant" ? last.id : null;
});

const SUGGESTIONS = [
  "帮我总结知识库里关于文档切块的内容",
  "检索一下 RAG 的重排序是怎么做的",
  "Milvus 的距离度量应该选哪个？",
  "列出目前知识库中与 Agent 工具相关的信息",
];

function nowLabel() {
  return new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

function scrollToBottom() {
  nextTick(() => {
    const el = chatScroll.value;
    if (el) el.scrollTop = el.scrollHeight;
  });
}

/** 把上一条进行中的阶段标记为完成（真实事件驱动的状态推进）。 */
function finishPrevious(msg, tone = "done") {
  const last = msg.steps[msg.steps.length - 1];
  if (last && last.tone === "running") last.tone = tone;
}

function addStep(msg, step) {
  finishPrevious(msg);
  msg.steps.push({ id: ++seq, ...step });
  scrollToBottom();
}

/**
 * F-03：作废当前请求（用户停止 / 切换会话 / 组件卸载）。
 *
 * invalidate() 同步取消本轮身份并交出「当前请求」位置：
 *   - 之后该请求的 answer / error / done 帧、catch、finally 都不能再写页面；
 *   - 用户可在旧请求尚未 finally 时立刻发起新提问；
 *   - 旧 finally 只在「没有新请求接管」时清理共享状态。
 * 用户主动停止时「已停止生成」在这里同步落地，保证取消态可见且只写一次。
 */
function invalidateActive({ silent = false } = {}) {
  const req = lifecycle.invalidate();
  if (!req) return;
  req.ctrl?.abort();
  // 主动作废后立刻恢复可提交态：旧请求的 finally 可能要晚很久才到，
  // 若等它清 running，ChatInput 会一直显示「停止生成」而挡住用户重新提问。
  // 若期间已有新请求接管，旧 finally 的 release=false 不会清掉新请求的 running。
  running.value = false;
  const msg = req.assistant;
  // 🔴 ref([]) 的元素是响应式 Proxy，不能用 includes 与原始 aiMsg 做严格相等；按 id 判断。
  if (!silent && msg && messages.value.some((m) => m.id === msg.id)) {
    finishPrevious(msg, "cancelled");
    addStep(msg, { icon: "x", label: "已停止生成", detail: "", tone: "cancelled" });
    scrollToBottom();
  }
}

/** 停止生成：中止真实请求（answer 帧一帧给全文，无打字机状态需要收尾）。 */
function stopGeneration() {
  invalidateActive();
  // F-04-C：用户主动停止也是「请求结束」的确定时刻，同步消费暂存历史。
  // 组件卸载时 onBeforeUnmount 已先清空 deferredHistory，因此这里不会写已卸载页面。
  flushDeferredHistory();
}

function resetThread() {
  // F-04-C/B：先作废旧会话/旧用户的在途历史加载与暂存票据，再触碰请求状态。
  // ++historySeq 让迟到响应在 isCurrentHistory() 处失效，暂存直接清空。
  ++historySeq;
  deferredHistory = null;
  historyLoading.value = false;
  // 切换会话会清空气泡，不需要在旧消息上留「已停止生成」步骤。
  invalidateActive({ silent: true });
  messages.value = [];
  currentAssistant = null;
}

/**
 * F-04-C：历史加载的「身份票据」。
 * 一次加载同时绑定 会话 id + 用户身份 + 递增序号；任一变化都让该响应失效。
 */
function isCurrentHistory(ticket) {
  return ticket.seq === historySeq
    && activeId.value === ticket.convId
    && userIdentity(currentUser.value) === ticket.identity;
}

/**
 * 回放会话历史（Task 20c）。
 * 🔴 只填 role + text；time / sources / steps / model 后端不返回，一律留空，不伪造。
 *
 * F-04-C 补修：不再因为 messages.length > 0 丢弃历史响应。
 *   1. 票据失效（切会话 / 切用户 / 卸载 / 有更新的加载）→ 整个响应丢弃；
 *   2. 仍有在途 Agent 请求 → 把票据与结果一起暂存到 deferredHistory，
 *      由 flushDeferredHistory() 在「请求确定性结束」时合并，不重复发请求；
 *   3. 无在途请求 → 立即 applyHistory() 合并（即使本地已有消息）。
 * 落地一律用 unshift 前插：历史在前、本地消息在后，且复用已有消息对象引用，
 * 绝不重建正在生成的 assistant 消息（F-03 的 req.assistant 必须保持同一对象）。
 */
async function loadHistory(conv) {
  if (!conv) return;
  const ticket = {
    seq: ++historySeq,
    convId: conv.id,
    identity: userIdentity(currentUser.value),
    items: null,
    applied: false, // 防重：同一份历史响应只允许落地一次
  };
  deferredHistory = null;
  historyLoading.value = true;
  try {
    const res = await api.listConversationMessages(conv.id);
    if (!isCurrentHistory(ticket) || ticket.applied) return;

    const items = Array.isArray(res.data) ? res.data : [];
    // 渲染 ID 用模块级 ++seq（与本地消息/步骤共用同一个数字序列，全局唯一）。
    // 后端 MessageRead.id 不参与渲染；Vue v-for 按数组顺序渲染，:key 只做 diff。
    ticket.items = items.map((m) => ({
      id: ++seq,
      role: m.role === "user" ? "user" : "assistant",
      text: String(m.content ?? ""),
      time: "",
      steps: [],
      sources: [],
      model: "",
      error: "",
      notice: "",
      failed: false,
    }));

    if (lifecycle.current() !== null) {
      deferredHistory = ticket; // 在途请求 → 暂存，不是丢弃
      return;
    }
    applyHistory(ticket); // 无在途请求 → 立即合并（空数组也走这里，正确显示空态）
  } catch (err) {
    if (!isCurrentHistory(ticket)) return;
    toast("bad", "历史加载失败", err instanceof ApiError ? err.message : String(err));
  } finally {
    // 只有「本票据仍是最新一次加载」时才收 loading；被取代时由新加载收尾，
    // 组件卸载 / 切换会话时由 resetThread / onBeforeUnmount 显式恢复。
    if (ticket.seq === historySeq) historyLoading.value = false;
  }
}

/**
 * F-04-C：把一份历史响应合并进当前消息区。
 * 落地条件（全部满足才写页面）：
 *   - 票据未落地过（applied）且票据仍然有效（seq / 会话 / 用户身份）；
 *   - lifecycle.current() === null，即当前没有需要保护的在途 Agent 请求。
 * 用 unshift 原地前插，已有本地消息对象（含正在生成的 assistant）完全不动。
 * 不能用整体赋值重建数组 —— 那会让 F-03 req.assistant 指向的消息脱离页面。
 * @returns {boolean} 是否已落地（false 且票据有效时需保留暂存）
 */
function applyHistory(ticket) {
  if (!ticket || ticket.applied) return false;
  if (!isCurrentHistory(ticket)) return false;
  if (lifecycle.current() !== null) return false;
  ticket.applied = true;
  const items = ticket.items || [];
  if (items.length) messages.value.unshift(...items);
  scrollToBottom();
  return true;
}

/**
 * F-04-C：消费暂存历史的唯一入口。
 *
 * 🔴 为什么不用 watch(running)：Vue 的 watch 默认 flush:'pre'，同一 tick 内
 *    running false→true（上一请求结束、下一请求立刻接管）可能被合并，
 *    回调只看得到最终值 true，暂存会永远等不到消费；用 setTimeout 只是掩盖竞态。
 *    改用 F-03 lifecycle.finish(req) 的同步 release 返回值：finish() 返回 true 时
 *    active 必为 null，是「当前无在途请求」的权威信号，调用点确定且可证伪。
 *
 * 调用点：submit() 的 finally（release === true）、stopGeneration()。
 * 若仍有新请求接管，applyHistory 返回 false 且票据有效 → 保留暂存等下一次消费。
 */
function flushDeferredHistory() {
  const pending = deferredHistory;
  if (!pending) return;
  if (applyHistory(pending) || !isCurrentHistory(pending)) {
    deferredHistory = null; // 已落地，或票据已失效 → 清暂存
  }
  // 否则（新请求接管中）保留暂存，由该请求的 finish/finally 再消费
}

async function selectConversation(conv) {
  resetThread();
  activeId.value = conv.id;
  localStorage.setItem(storageKey.value, String(conv.id));
  sessionsOpen.value = false;
  await loadHistory(conv);
}

/**
 * 加载当前用户的会话：列表空 → 后端新建一个；localStorage 里存的上次会话仍在列表中 → 恢复它。
 * 🔴 不信任 localStorage 里的会话 id，真正的 thread_id 永远取自后端返回的会话对象。
 */
async function loadConversations() {
  resetThread();
  ready.value = false;
  // F-04-B/D：未登录（401 失效 / 主动登出 / 初始无 token）时只清本地状态，
  // 不发无 token 的请求 —— 否则会产生无意义的 401 与「会话加载失败」toast，
  // 也可能把上一个用户的会话数据留在页面上。
  if (!currentUser.value) {
    conversations.value = [];
    activeId.value = null;
    ready.value = true;
    return;
  }
  try {
    const res = await api.listConversations();
    conversations.value = Array.isArray(res.data) ? res.data : [];
    if (!conversations.value.length) {
      const created = await api.createConversation({});
      conversations.value = [created.data];
    }
    const savedId = Number(localStorage.getItem(storageKey.value));
    const hit = conversations.value.find((c) => c.id === savedId);
    const picked = hit || conversations.value[0];
    activeId.value = picked.id;
    localStorage.setItem(storageKey.value, String(picked.id));
    // 不 await：ready 只表示「会话列表就绪」，历史加载在后台进行并自带失败处理
    loadHistory(picked);
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String((err && err.message) || err));
    toast("bad", "会话加载失败", e.message);
  } finally {
    ready.value = true;
  }
}

/**
 * F-04-B：只在「身份键」变化时重载会话，而不是 currentUser 对象一变就重载。
 * getter 返回字符串 → Vue 按值比较：同一用户被 loadMe() 换成新对象、或其普通
 * 属性发生响应式更新，都得到相同字符串，watch 不触发；只有登录 / 登出 / 换账号
 * 才会触发。身份变化时 resetThread() 复用 F-03 的 invalidateActive 废弃旧用户请求、
 * 作废在途历史加载；旧请求 finally 仍由 F-03 的 release 守卫保护，
 * 不会清理新用户或新请求的状态。
 */
watch(() => userIdentity(currentUser.value), loadConversations, { immediate: true });

/**
 * 加载可用 Skill 列表（只用于输入区选择器）。
 *
 * 🔴 失败不影响聊天：skillError 只显示在选择器里，用户仍可用默认 Agent 提问。
 * 🔴 后端未实现该接口（404）时同样只是「选不了 Skill」，不阻塞原有功能。
 */
async function loadSkills() {
  if (skillLoading.value) return;
  skillLoading.value = true;
  skillError.value = "";
  try {
    const res = await skillApi.listSkills();
    skillList.value = selectableSkills(res.data.items);
    // 选中的 Skill 若已不可用（后端下线/改名），立即清掉，避免带着失效名称发请求
    if (selectedSkill.value && !skillList.value.some((s) => s.name === selectedSkill.value)) {
      selectedSkill.value = "";
    }
  } catch (err) {
    skillList.value = [];
    skillError.value = err && err.message ? err.message : "Skill 列表加载失败";
  } finally {
    skillLoading.value = false;
  }
}

watch(() => userIdentity(currentUser.value), loadSkills, { immediate: true });

// F-04-C 补修：历史暂存**不再**由 watch(running) 消费。
// Vue watch 默认 flush:'pre'，running 在同 tick 内 false→true 可能被合并导致暂存永不落地；
// 确定性消费点已迁移到 flushDeferredHistory()（由 finish() 的 release 与 stopGeneration 触发）。
// 这里保留身份 watch 一条，它只负责「真正换账号」时重载会话。

async function newConversation() {
  try {
    const res = await api.createConversation({});
    conversations.value.unshift(res.data);
    selectConversation(res.data);
    toast("ok", "已新建会话", res.data.title || "");
  } catch (err) {
    toast("bad", "新建会话失败", err instanceof ApiError ? err.message : String(err));
  }
}

async function saveRename(conv, title) {
  const clean = String(title || "").trim();
  if (!clean || clean === conv.title) return;
  try {
    const res = await api.renameConversation(conv.id, { title: clean });
    const i = conversations.value.findIndex((c) => c.id === conv.id);
    if (i >= 0) conversations.value[i] = res.data;
    toast("ok", "会话已重命名", clean);
  } catch (err) {
    toast("bad", "改名失败", err instanceof ApiError ? err.message : String(err));
  }
}

function askDelete(conv) {
  deleteTarget.value = conv;
}
async function confirmDelete() {
  const conv = deleteTarget.value;
  if (!conv) return;
  deleteTarget.value = null;
  const wasActive = activeId.value === conv.id;
  try {
    await api.deleteConversation(conv.id);
    conversations.value = conversations.value.filter((c) => c.id !== conv.id);
    if (wasActive) {
      if (!conversations.value.length) {
        const res = await api.createConversation({});
        conversations.value = [res.data];
      }
      selectConversation(conversations.value[0]);
    }
    toast("ok", "会话已删除", conv.title);
  } catch (err) {
    toast("bad", "删除失败", err instanceof ApiError ? err.message : String(err));
  }
}

/** 真实 SSE 事件 → 执行步骤与消息内容。 */
/**
 * 提交一次工具确认（批准 / 拒绝）。
 *
 * 🔴 只做一件事：把用户的选择原样转达给后端。
 *    能不能执行由后端的安全策略 + CAS 决定，前端**不**改任何状态来"假装成功"。
 * 🔴 thread_id / request_id 用 confirm 事件带回来的原值，绝不重新生成。
 * 🔴 FE-02：确认请求与普通提问共用同一份请求生命周期（lifecycle），
 *    带 AbortSignal、可被卸载 / 停止中止，旧请求的迟到帧不会写新状态。
 */
const confirmController = createConfirmController({
  lifecycle,
  transport: (payload, opts) => confirmToolCall(payload, opts),
});

async function submitConfirmation(msg, approved) {
  const conf = msg.confirm;
  if (!conf) return;

  await confirmController.submit({
    msg,
    approved,
    payload: buildConfirmPayload({
      threadId: conf.threadId,
      requestId: conf.requestId,
      approved,
      argumentsHash: conf.argumentsHash,
    }),
    hooks: {
      onStart: (req) => {
        ctrl = req.ctrl;
        currentAssistant = msg;
        running.value = true;
        scrollToBottom();
      },
      // 确认接口返回的也是同一套 SSE 事件，复用同一个分发器
      onEvent: (event, data, target) => handleEvent(event, data, target),
      onSettled: (released) => {
        // 🔴 只有「没有新请求接管」时才清理共享状态（与 submit 的 finally 同一规则）。
        if (released) {
          running.value = false;
          ctrl = null;
          currentAssistant = null;
        }
        scrollToBottom();
      },
    },
  });
}

function onApproveConfirm(msg) {
  submitConfirmation(msg, true);
}

function onRejectConfirm(msg) {
  submitConfirmation(msg, false);
}

function handleEvent(event, data, msg) {
  if (event === "stage") {
    const name = data.name || "";
    const icon = name === "thinking" ? "sparkles" : name === "retrieving" ? "database" : name === "generating" ? "cpu" : "loader";
    const detail = name === "retrieving" && data.calls !== undefined ? `调用 ${data.calls} 个工具` : "";
    addStep(msg, { icon, label: data.label || name || "执行中", detail, tone: "running" });
  } else if (event === "tool") {
    // P0-03：status=error / ok=false 必须显示为检索失败，不能显示「命中 0 条」
    addStep(msg, describeToolEvent(data));
  } else if (event === "answer") {
    // 🔴 R-01/R-08：与 streamChat 共用同一份有效性判据。
    //    无效载荷（空串 / 缺字段 / null / 非字符串）不写入正文，
    //    否则会覆盖掉本轮前面已经拿到的有效答案，还会被误判成成功。
    if (!isValidAnswerPayload(data)) return;
    finishPrevious(msg);
    msg.sources = Array.isArray(data.sources) ? data.sources : [];
    // Task 20b-2 契约统一为 answer；保留 text 作为过渡期兼容，后端稳定后可删
    msg.text = String(data.answer ?? data.text ?? "");
    msg.model = String(data.model ?? "");
    scrollToBottom();
  } else if (event === "error") {
    finishPrevious(msg, "error");
    // 🔴 R-02：这里只记录事实，不立即弹 toast。
    //    本轮可能稍后靠非流式降级成功，最终状态由 submit 的 finally 统一判定，
    //    避免「先报生成失败、最后却给出答案」。
    msg.error = String(data.message || "生成失败");
  } else if (event === "confirm") {
    // 🔴 这不是"回答"，是"暂停等待用户决定"。
    //    不能写进 msg.text，也不能 finishPrevious —— 本轮还没结束。
    const conf = normalizeConfirmEvent(data);
    if (!conf) return;
    // 只接受本轮的确认：request_id 对不上说明是别的请求，不挂到这条消息上
    if (msg.requestId && conf.requestId !== msg.requestId) return;
    msg.confirm = conf;
    scrollToBottom();
  } else if (event === "done") {
    finishPrevious(msg);
    if (data.confirmation_required) {
      // 暂停不是完成：如实显示"等待确认"，不要让用户以为已经答完了
      addStep(msg, {
        icon: "shield",
        label: "已暂停，等待你确认工具调用",
        detail: "",
        tone: "running",
      });
    } else {
      addStep(msg, {
        icon: "check-circle",
        label: `完成 · ${data.elapsed_ms ?? "?"} ms`,
        detail: "",
        tone: "done",
      });
    }
  }
}

/**
 * F-03 B：唯一的非流式降级调用入口。
 *
 * claimFallback(req) 是本轮幂等的唯一开关：重复异常、重复回调、已有有效答案、
 * 已取消、已被新请求接管、降级已发出，都无法再发出第二次 /chat/agent。
 * 降级请求与 SSE 请求共用同一个 req（同一个 Idempotency-Key、同一个 AbortController），
 * 因此它不代表一次新的用户提问。
 *
 * 🔴 请求体保持后端契约 {question, thread_id}；F-B02 只把 req.id 放进
 *    `Idempotency-Key` 请求头，不新增字段、不改事件格式。
 * 🔴 D7=A 下后端断流会冻结 thread，此请求可能返回 409；这是「明确拒绝
 *    重复执行」，不是传输故障，绝不因此再重试一次。
 */
async function runFallback(req, q, tid, reason) {
  if (!lifecycle.claimFallback(req)) return;
  const aiMsg = req.assistant;
  finishPrevious(aiMsg, "error");
  addStep(aiMsg, {
    icon: "loader",
    label: "流式连接中断，改用非流式重试…",
    // SSE 可能已经到达后端并写入 checkpoint，前端无法确认，如实提示、不误导用户。
    detail: `${reason} · 本次可能已在服务端执行，请留意重复提问`,
    tone: "running",
  });
  try {
    const res = await api.agentChat(
      // 降级与 SSE 必须是同一轮请求：Skill 也保持一致
      buildChatPayload({ question: q, threadId: tid, skillName: req.skillName }),
      { signal: req.ctrl.signal, idempotencyKey: req.id },
    );
    // 降级期间用户停止 / 切换会话 / 新请求接管 → 迟到的降级结果一律丢弃。
    if (!lifecycle.isLive(req)) return;
    const d = res.data || {};
    const fallbackText = String(d.answer ?? "");
    if (fallbackText.trim()) {
      finishPrevious(aiMsg);
      aiMsg.text = fallbackText;
      aiMsg.sources = Array.isArray(d.sources) ? d.sources : [];
      aiMsg.model = String(d.model ?? "");
      aiMsg.error = "";
      addStep(aiMsg, {
        icon: "check-circle",
        label: `非流式回答完成 · ${d.elapsed_ms ?? "?"} ms`,
        detail: "",
        tone: "done",
      });
    } else {
      // R-01 延伸：降级接口返回空正文也不能算成功。
      finishPrevious(aiMsg, "error");
      aiMsg.error = "非流式接口未返回有效回答";
    }
  } catch (fallbackErr) {
    if (!lifecycle.isLive(req)) return;
    const fe =
      fallbackErr instanceof ApiError
        ? fallbackErr
        : new ApiError(String((fallbackErr && fallbackErr.message) || fallbackErr));
    finishPrevious(aiMsg, fe.isAborted ? "cancelled" : "error");
    if (fe.isAborted) {
      addStep(aiMsg, { icon: "x", label: "已停止生成", detail: "", tone: "cancelled" });
    } else if (fe.status === 409) {
      // F-B02：同 key 撞上 processing / 冻结 / 冲突 —— 后端已明确拒绝，
      // 不重试、不新建会话，只如实展示后端 detail（含「请新建会话」）。
      aiMsg.error = fe.message;
      addStep(aiMsg, {
        icon: "x",
        label: "本轮已被服务端拒绝（409）",
        detail: "同一提问不会重复执行；如提示会话已冻结，请新建会话后再问。",
        tone: "error",
      });
    } else {
      // R-02：只记录，toast 由 finally 按最终状态统一弹一次；降级失败不再重试。
      aiMsg.error = fe.message;
    }
  }
}

/**
 * 一轮提问 = 一个 Idempotency-Key（req.id）= 一个 AbortController（req.ctrl）
 *          = 一个 assistant 消息对象（req.assistant）。
 * F-B02：SSE 与它的降级请求共用同一个 req.id，后端据此识别为同一轮。
 */
async function submit() {
  const q = question.value.trim();
  const tid = threadId.value;
  // F-03 D：函数内部闸门。按钮 disabled / ChatInput.trySend 的 prop 都是响应式的，
  // 连续点击或键盘连发可能在 DOM 更新前再次进入 submit；这里用非响应式的
  // lifecycle.current() 做同步判定，不依赖任何 UI 状态。
  if (!q || !tid || lifecycle.current() !== null) return;

  const req = lifecycle.begin(); // 每次用户主动提交生成新的 Idempotency-Key
  req.ctrl = new AbortController();
  ctrl = req.ctrl;
  question.value = "";

  // 本轮请求体：没有选 Skill 时与改造前**逐字节相同**（不含 skill_name 键）
  const payload = buildChatPayload({
    question: q,
    threadId: tid,
    skillName: selectedSkill.value,
  });
  // 快照：SSE 与其降级必须带同一个 Skill，展示也只认这个值
  req.skillName = payload.skill_name || "";

  // F-04-D：乐观插入的用户消息先置 failed=false；SSE 与降级都没拿到正文
  // 且非用户主动取消时，在 finally 里标记失败，不静默保留成「已送达」。
  const userMsg = {
    id: ++seq,
    role: "user",
    text: q,
    time: nowLabel(),
    failed: false,
    // 记录**实际提交**的 Skill；历史回放的消息没有这个字段，展示时留空
    skillName: req.skillName,
  };
  const aiMsg = {
    id: ++seq,
    role: "assistant",
    text: "",
    time: nowLabel(),
    steps: [],
    sources: [],
    model: "",
    error: "",
    notice: "",
    // 🔴 记录本轮 request_id：confirm 事件回来时要核对"是不是这一轮的确认"，
    //    否则可能把别的请求的卡片挂到这条消息上。
    requestId: req.id,
    // 待确认的工具调用（收到 confirm 事件后才会有值）
    confirm: null,
  };
  req.assistant = aiMsg;
  currentAssistant = aiMsg;
  messages.value.push(userMsg, aiMsg);
  running.value = true;
  scrollToBottom();

  let aborted = false;
  // 提升到 try 外，供 finally 统一判定本轮最终状态（R-02）。
  let streamResult = null;
  try {
    streamResult = await streamChat(
      payload, // 🔴 仅在选了 Skill 时多一个 skill_name；幂等键仍只走 Header
      {
        signal: req.ctrl.signal,
        idempotencyKey: req.id, // F-B02：与 runFallback 共用同一把钥匙
        onEvent: (event, data) => {
          // F-03 C：旧请求 / 已取消请求的迟到帧一律丢弃，不写正文、不加步骤、不计 seq。
          if (!lifecycle.isLive(req)) return;
          // R-01：与 streamChat / handleEvent 共用同一份「有效答案」判据，
          //    保证「传输层判失败」时编排层不会误以为已有答案而拒绝降级。
          if (event === "answer" && isValidAnswerPayload(data)) req.gotAnswer = true;
          handleEvent(event, data, aiMsg);
        },
      },
    );
  } catch (err) {
    // F-03 C：本轮已被切换会话作废、或已被新请求接管 → 不写页面、不降级、不弹 toast。
    if (!lifecycle.isActive(req)) return;
    const e = err instanceof ApiError ? err : new ApiError(String((err && err.message) || err));
    if (e.isAborted) {
      aborted = true;
      // 主动停止已在 invalidateActive() 同步写过取消态；这里覆盖其余 AbortError。
      if (req.phase !== "cancelled") {
        finishPrevious(aiMsg, "cancelled");
        addStep(aiMsg, { icon: "x", label: "已停止生成", detail: "", tone: "cancelled" });
      }
    } else if (shouldSkipFallback(e.status)) {
      // 🔴 R-04 + F-B02：401/403 是认证授权问题（client.js 已清 token 并广播）；
      //    409 是后端已判定冲突 / 冻结。三类都不是「流式通道故障」，
      //    降级重试只会再撞一次，且 401 时带着已清空的 token 必然再 401。
      //    绝不调用 /chat/agent，只如实展示后端 detail。
      finishPrevious(aiMsg, "error");
      aiMsg.error = e.message;
    } else if (!req.gotAnswer) {
      // 🔴 只在「一个有效 answer 帧都没收到」时进入降级入口；是否真正发出
      //    /chat/agent 由 runFallback 的 claimFallback 统一裁决（同一轮最多一次）。
      await runFallback(req, q, tid, e.message);
    } else {
      // 已有有效答案后才异常：不降级，避免同一 thread 重复执行 Agent。
      finishPrevious(aiMsg, "error");
      aiMsg.error = e.message;
    }
  } finally {
    // ownsView：本轮是否仍负责页面展示。切换会话作废、或已被新请求接管时为 false，
    // 此时旧请求不写 notice / error、不弹 toast，不污染新一轮。
    const ownsView = lifecycle.isActive(req);
    // 🔴 F-03 C：只有「没有新请求接管」时才允许释放共享状态，
    //    旧请求的 finally 绝不清除新请求的 running / ctrl / currentAssistant。
    const release = lifecycle.finish(req);

    if (ownsView && !aborted) {
      // 🔴 R-02：本轮最终状态的唯一判定点（F-02 原有逻辑，未改动）。
      //    有有效正文 → 不显示红框，曾经的 error / 缺 done 统一转成 notice 说明
      //    （信息不隐藏，但不再出现「答案 + 红色错误框」或「成功却弹失败 toast」）。
      //    无正文 → 保留错误（红框 + 至多一次 toast）；连错误都没有才提示未返回正文。
      const hasText = Boolean(String(aiMsg.text || "").trim());
      if (hasText) {
        const notes = [];
        if (aiMsg.error) {
          notes.push("本轮曾收到服务端错误或连接异常，回答可能不完整，请核对引用来源。");
        }
        if (streamResult && !streamResult.done) {
          notes.push("本次未收到服务端的完成事件（done）。");
        }
        aiMsg.notice = notes.join(" ");
        aiMsg.error = "";
      } else if (!aiMsg.error) {
        aiMsg.notice = "本次执行未返回回答正文，可展开上方执行过程查看，或重新提问。";
      }
      if (aiMsg.error) toast("bad", "请求失败", aiMsg.error);
      // F-04-D：两次请求都没有有效正文 → 明确标记这条用户消息未送达。
      if (!hasText) userMsg.failed = true;
    }

    if (release) {
      running.value = false;
      ctrl = null;
      currentAssistant = null;
      // F-04-C：release === true 表示 finish(req) 已把 active 置 null，
      // 即此刻确实没有在途 Agent 请求 —— 消费暂存历史的确定性时刻。
      // 若新请求已接管（release === false），暂存保留，由该请求的 finally 再消费。
      flushDeferredHistory();
    }
    scrollToBottom();
  }
}

function useSuggestion(text) {
  question.value = text;
  composer.value?.focus();
}

onBeforeUnmount(() => {
  // F-04-D：作废在途历史加载与排队结果，避免组件卸载后仍写页面状态或永久 loading。
  ++historySeq;
  deferredHistory = null;
  historyLoading.value = false;
  stopGeneration();
});
</script>

<template>
  <div class="chat-workspace">
    <!-- ==================== 左：会话导航（独立组件，CRUD 仍由本页调用真实 API） ==================== -->
    <ChatSessions
      :conversations="conversations"
      :active-id="activeId"
      :ready="ready"
      :open="sessionsOpen"
      @create="newConversation"
      @select="selectConversation"
      @rename="saveRename"
      @delete="askDelete"
      @close="sessionsOpen = false"
    />
    <div v-if="sessionsOpen" class="chat-sessions-backdrop" @click="sessionsOpen = false" />

    <!-- ==================== 中：对话工作区 + 底部输入 ==================== -->
    <section class="chat-main">
      <header class="chat-topbar">
        <div class="chat-topbar-left">
          <button class="btn ghost icon sm chat-mobile-toggle" type="button" title="打开会话列表" aria-label="打开会话列表" @click="sessionsOpen = !sessionsOpen">
            <AppIcon name="panel-left" :size="16" />
          </button>
          <span class="chat-topbar-mark"><BrandLogo :size="20" decorative /></span>
          <div class="chat-topbar-info">
            <strong class="chat-topbar-title" :title="active?.title || '会话'">{{ active?.title || "会话" }}</strong>
            <span class="chat-topbar-sub">Agent 智能工作台 · {{ messages.length ? `${messages.length} 条消息` : "新会话" }}</span>
          </div>
        </div>
        <div class="chat-topbar-right">
          <span class="chat-status" :class="running ? 'is-running' : 'is-ready'">
            <span class="chat-status-dot" />
            {{ running ? "生成中" : "就绪" }}
          </span>
        </div>
      </header>

      <div ref="chatScroll" class="chat-scroll">
        <div v-if="messages.length" class="chat-thread">
          <template v-for="m in messages" :key="m.id">
            <ChatMessage
              :role="m.role"
              :text="m.text"
              :time="m.time"
              :steps="m.steps || []"
              :sources="m.sources || []"
              :model="m.model || ''"
              :error="m.error || ''"
              :notice="m.notice || ''"
              :running="m.id === activeAssistantId"
              :streaming="m.id === activeAssistantId && !m.text"
              :failed="Boolean(m.failed)"
              :user-initial="userInitial"
              :skill-name="m.skillName || ''"
            />
            <!-- 待确认的工具调用：紧跟在触发它的那条 assistant 消息之后 -->
            <McpConfirmCard
              v-if="m.confirm"
              :confirmation="m.confirm"
              @approve="onApproveConfirm(m)"
              @reject="onRejectConfirm(m)"
            />
          </template>
        </div>

        <div v-else-if="historyLoading" class="chat-empty">
          <div class="chat-empty-inner">
            <div class="chat-empty-mark"><BrandLogo :size="38" decorative /></div>
            <p class="chat-empty-desc">正在加载这个会话的历史消息…</p>
          </div>
        </div>

        <div v-else class="chat-empty">
          <div class="chat-empty-inner">
            <div class="chat-empty-mark"><BrandLogo :size="38" decorative /></div>
            <div class="chat-empty-brand">知枢 <em>ZHISHU</em></div>
            <h2>让知识可检索，让智能体可执行。</h2>
            <p class="chat-empty-desc">
              向 Agent 提问，它会自主检索知识库、调用工具，并给出可溯源的回答。
            </p>
            <div class="chat-empty-session">
              <AppIcon name="message" :size="13" />
              当前会话：<strong>{{ active?.title || "加载中…" }}</strong>
            </div>
            <div class="chat-empty-label">试试这样提问</div>
            <div class="chat-suggestions">
              <button
                v-for="(s, i) in SUGGESTIONS"
                :key="i"
                class="chat-suggestion"
                type="button"
                :disabled="!ready || !threadId"
                @click="useSuggestion(s)"
              >
                <span class="chat-suggestion-index">{{ String(i + 1).padStart(2, "0") }}</span>
                <span>{{ s }}</span>
                <AppIcon name="arrow-right" :size="13" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <ChatInput
        ref="composer"
        v-model="question"
        :running="running"
        :ready="ready && Boolean(threadId)"
        :max-length="MAX_Q"
        placeholder="向知识库提问，Enter 发送…"
        :hint="running ? 'Agent 正在执行，可随时停止生成' : `会话 ${threadId ? '已就绪' : '加载中…'}`"
        @send="submit"
        @stop="stopGeneration"
      >
        <template #toolbar>
          <SkillPicker
            v-model="selectedSkill"
            :skills="skillList"
            :loading="skillLoading"
            :error="skillError"
            :disabled="running"
            :demo="MOCK_ENABLED"
            @reload="loadSkills"
          />
          <span class="chat-skill-hint">
            {{
              selectedSkill
                ? `本轮将使用 Skill「${selectedSkill}」，仅名称随请求发送`
                : "未选择 Skill，使用默认 Agent 行为"
            }}
          </span>
        </template>
      </ChatInput>
    </section>

    <!-- ==================== 删除确认 ==================== -->
    <BaseDialog
      v-if="deleteTarget"
      title="删除会话"
      icon="trash"
      icon-tone="danger"
      @close="deleteTarget = null"
    >
      <p>确定要删除会话「{{ deleteTarget.title }}」吗？此操作不可撤销，服务端会话记录也会被删除。</p>
      <template #footer>
        <BaseButton @click="deleteTarget = null">取消</BaseButton>
        <BaseButton variant="danger-solid" @click="confirmDelete">确认删除</BaseButton>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
/* Skill 选择条由 ChatInput 的 toolbar 插槽承载，宽度自动与输入框对齐 */
.chat-skill-hint {
  font-size: var(--fs-11);
  color: var(--faint);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
@media (max-width: 700px) {
  .chat-skill-hint { display: none; }
}
/* 顶栏为 Agent 页专属信息层级，其余样式统一在 styles/chat.css */
.chat-topbar { height: 60px; padding: 0 var(--space-5); }
.chat-topbar-left, .chat-topbar-right { display: flex; align-items: center; gap: var(--space-3); min-width: 0; }
.chat-topbar-info { display: flex; flex-direction: column; min-width: 0; line-height: 1.35; }
.chat-topbar-title { font-size: var(--fs-13); font-weight: 600; }
.chat-topbar-sub { font-size: var(--fs-11); color: var(--faint); }
.chat-mobile-toggle { display: none; }
@media (max-width: 900px) {
  .chat-topbar { padding: 0 var(--space-4); }
}
@media (max-width: 700px) {
  .chat-mobile-toggle { display: inline-grid; }
  .chat-topbar { height: 54px; padding: 0 var(--space-3); }
  .chat-topbar-mark { display: none; }
  .chat-topbar-title { max-width: 46vw; }
  .chat-topbar-sub { display: none; }
}
</style>
