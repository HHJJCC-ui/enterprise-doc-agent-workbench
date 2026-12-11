<script setup>
/**
 * 工作台首页 —— 品牌欢迎区 + 核心功能入口 + 真实系统状态 + 使用引导。
 *
 * 🔴 数据真实性：所有数据来自真实接口 GET /health、GET /openapi.json 与认证态 currentUser。
 *    不展示文档数 / 知识库数 / 问答次数 / Token 等任何统计数字。
 * 🔴 后端没有「最近活动 / 历史消息 / 检索记录」接口，因此不展示最近活动，
 *    改为仅指向真实页面的「三步开始使用」引导，绝不伪造时间线或活动数据。
 * 🔴 能力分组由 /openapi.json 真实暴露的 paths 推导，清单读取失败时为空。
 * 🔴 API 调用方式、请求参数、响应消费与 setBackendStatus 全部沿用原实现。
 */
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import { api, ApiError, getApiBase } from "@/api/client";
import DashboardQuickActions from "@/components/DashboardQuickActions.vue";
import DashboardSystemStatus from "@/components/DashboardSystemStatus.vue";
import DashboardWelcome from "@/components/DashboardWelcome.vue";
import { refreshApiBaseDisplay } from "@/composables/useApiBase";
import { currentUser } from "@/composables/useAuth";
import { setBackendStatus } from "@/composables/useBackendStatus";
import { toast } from "@/composables/useToast";
import { formatClock, formatMs, prettyJson } from "@/utils/format";

const router = useRouter();

/* ---------------- 系统状态：GET /health ---------------- */

const health = ref({
  state: "idle", status: null, statusText: "", ms: null, at: "",
  body: "点击「重新检查」发起真实请求…",
});

const healthBadge = computed(() => {
  switch (health.value.state) {
    case "busy": return { tone: "", text: "检查中…" };
    case "ok": return { tone: "ok", text: "服务正常" };
    case "bad": return { tone: "bad", text: health.value.status === 0 ? "连接失败" : `异常 ${health.value.status}` };
    default: return { tone: "", text: "未检查" };
  }
});

async function checkHealth({ silent = false } = {}) {
  health.value = { ...health.value, state: "busy", status: null, statusText: "", ms: null, body: "…" };
  setBackendStatus("busy", "检查中…");

  try {
    const res = await api.health();
    health.value = {
      state: "ok", status: res.status, statusText: res.statusText, ms: res.ms,
      at: formatClock(new Date()), body: prettyJson(res.data),
    };
    setBackendStatus("ok", "后端服务正常");
    // 页面进入时的自动检查不弹 Toast，避免首页一加载就被浮层遮挡；手动刷新仍给反馈
    if (!silent) toast("ok", "后端服务正常", `GET /health → ${res.status}`);
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    health.value = {
      state: "bad", status: e.status, statusText: e.statusText, ms: e.ms,
      at: formatClock(new Date()), body: `${e.message}\n\n请求地址：${e.url}`,
    };
    setBackendStatus("bad", e.isNetworkError ? "后端未连接" : `异常 ${e.status}`);
    // 失败必须给明确反馈，即使自动检查也不静默
    toast("bad", "后端检查失败", e.message);
  }
}

/* ---------------- 后端能力清单：GET /openapi.json ---------------- */

const caps = ref({ state: "loading", rows: [], status: null, ms: null, error: "" });

function flattenPaths(openapi) {
  const rows = [];
  const paths = (openapi && openapi.paths) || {};
  for (const [path, ops] of Object.entries(paths)) {
    for (const [method, op] of Object.entries(ops || {})) {
      rows.push({ method: method.toUpperCase(), path, desc: (op && op.summary) || "" });
    }
  }
  const order = { GET: 0, POST: 1, PUT: 2, PATCH: 3, DELETE: 4 };
  rows.sort((a, b) => a.path.localeCompare(b.path) || (order[a.method] ?? 9) - (order[b.method] ?? 9));
  return rows;
}

async function loadCapabilities() {
  caps.value = { state: "loading", rows: [], status: null, ms: null, error: "" };
  try {
    const res = await api.openapi();
    caps.value = { state: "ok", rows: flattenPaths(res.data), status: res.status, ms: res.ms, error: "" };
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    caps.value = { state: "error", rows: [], status: e.status, ms: e.ms, error: e.message };
  }
}

const capsBadge = computed(() => {
  if (caps.value.state === "loading") return { tone: "", text: "加载中…" };
  if (caps.value.state === "error") return { tone: "bad", text: caps.value.status === 0 ? "连接失败" : `异常 ${caps.value.status}` };
  return { tone: "ok", text: `${caps.value.rows.length} 个端点` };
});

/**
 * 由真实 openapi paths 推导能力分组。只统计确实存在的路径，
 * 不在前端硬编码"已实现"结论；未匹配到的路径归入「其他接口」。
 */
const CAPABILITY_RULES = [
  { label: "认证与账户", match: (p) => p.startsWith("/api/v1/auth/") },
  { label: "文档接入与索引", match: (p) => p.startsWith("/api/v1/documents") },
  { label: "检索与生成", match: (p) => p === "/api/v1/search" || p === "/api/v1/chat/rag" },
  { label: "会话与 Agent 流式", match: (p) => p.startsWith("/api/v1/conversations") || p === "/api/v1/chat/stream" },
  { label: "健康检查与其他", match: () => true },
];

const capabilityGroups = computed(() => {
  if (caps.value.state !== "ok") return [];
  const paths = [...new Set(caps.value.rows.map((r) => r.path))].sort();
  const used = new Set();
  const groups = [];
  for (const rule of CAPABILITY_RULES) {
    const hit = paths.filter((p) => !used.has(p) && rule.match(p));
    if (!hit.length) continue;
    hit.forEach((p) => used.add(p));
    groups.push({ label: rule.label, count: hit.length, paths: hit });
  }
  return groups;
});

const apiBase = computed(() => refreshApiBaseDisplay() || getApiBase());
const username = computed(() => (currentUser.value ? currentUser.value.username : ""));

function go(name) {
  router.push({ name });
}

onMounted(() => {
  checkHealth({ silent: true });
  loadCapabilities();
});
</script>

<template>
  <div class="db-page">
    <DashboardWelcome :username="username" @start="go('agent')" />
    <DashboardQuickActions @go="go" />
    <DashboardSystemStatus
      :health="health"
      :health-badge="healthBadge"
      :caps="caps"
      :caps-badge="capsBadge"
      :capability-groups="capabilityGroups"
      :api-base="apiBase"
      @refresh="checkHealth()"
    />
  </div>
</template>

<style scoped>
.db-page {
  width: 100%;
  max-width: 1180px;
  margin: 0 auto;
}
@media (max-width: 760px) {
  .db-page { max-width: 100%; }
}
</style>
