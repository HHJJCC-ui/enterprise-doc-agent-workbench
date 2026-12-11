<script setup>
/**
 * MCP 管理页。
 *
 * 数据全部来自 `mcpApi`（GET /api/v1/mcp/servers 等）：
 *   🔴 统计数字由后端 summary 或真实列表推导，绝不写死；
 *   🔴 连接状态缺失 = 状态未知，不显示成「已连接」；
 *   🔴 后端接口未实现（404）与「真的没有 Server」是两种不同状态，必须区分。
 *
 * 页面不建立任何 MCP 连接，也不执行任何工具 —— 那是后端职责。
 */
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import EmptyState from "@/components/EmptyState.vue";
import ExtensionsDataNotice from "@/components/ExtensionsDataNotice.vue";
import LoadingState from "@/components/LoadingState.vue";
import McpServerCard from "@/components/McpServerCard.vue";
import McpServerDetailDialog from "@/components/McpServerDetailDialog.vue";
import McpServerFormDialog from "@/components/McpServerFormDialog.vue";
import PageHeader from "@/components/PageHeader.vue";
import { mcpApi } from "@/api/mcpApi.js";
import { MOCK_ENABLED } from "@/api/extensionsMock.js";
import { toast } from "@/composables/useToast.js";
import {
  MCP_CONNECTION_META,
  MCP_SERVER_ACTION,
  canStartServerAction,
  connectionMeta,
  normalizeConnectionStatus,
  serverPendingAction,
  setServerPendingAction,
} from "@/utils/extensions.js";

const servers = ref([]);
const summary = ref({ total: 0, connected: 0, toolCount: 0 });
const loading = ref(true);
const refreshing = ref(false);
const error = ref("");
const errorStatus = ref(0);
const notImplemented = ref(false);
const statusFilter = ref("all");
// 🔴 同一 Server 上的 Test / Disconnect / Delete 互斥：{ [serverId]: action }
const pending = ref({});
const detailServer = ref(null);
// 后端权限状态：只控制界面入口，不构成安全边界
const canManage = ref(false);
const permissionChecked = ref(false);

// 新增 Server
const formOpen = ref(false);
const creating = ref(false);
const createError = ref("");

// 删除确认
const delTarget = ref(null);
const deleteError = ref("");
const deleteErrorStatus = ref(0);

const STATUS_OPTIONS = [
  { value: "all", label: "全部状态" },
  ...Object.entries(MCP_CONNECTION_META).map(([value, meta]) => ({ value, label: meta.label })),
];

const visibleServers = computed(() => {
  if (statusFilter.value === "all") return servers.value;
  return servers.value.filter((s) => s.status === statusFilter.value);
});

const connectedCount = computed(() => summary.value.connected);
const toolCount = computed(() => summary.value.toolCount);

/** 某个 Server 正在执行的操作（空串 = 空闲）。 */
function actionOf(id) {
  return serverPendingAction(pending.value, id);
}

/** 开始一个操作；同一 Server 已有操作在跑时返回 false（调用方直接 return）。 */
function beginAction(id, action) {
  if (!canStartServerAction(pending.value, id)) return false;
  pending.value = setServerPendingAction(pending.value, id, action);
  return true;
}

function endAction(id) {
  pending.value = setServerPendingAction(pending.value, id, "");
}

/** 删除确认弹窗里的"进行中"状态（与卡片共用同一份 pending）。 */
const deleteBusy = computed(
  () => Boolean(delTarget.value) && actionOf(delTarget.value.id) === MCP_SERVER_ACTION.DELETE
);

async function load({ silent = false } = {}) {
  // 🔴 非管理员不请求管理列表：后端会返回 403，界面提前给出明确提示
  if (!canManage.value) {
    loading.value = false;
    refreshing.value = false;
    return;
  }
  if (silent) refreshing.value = true;
  else loading.value = true;
  error.value = "";
  notImplemented.value = false;
  try {
    const res = await mcpApi.listServers();
    servers.value = res.data.items;
    summary.value = res.data.summary;
  } catch (err) {
    errorStatus.value = (err && err.status) || 0;
    notImplemented.value = errorStatus.value === 404;
    error.value = err && err.message ? err.message : "MCP Server 列表加载失败";
  } finally {
    loading.value = false;
    refreshing.value = false;
  }
}

async function onTest(server) {
  // 🔴 同一 Server 已有操作（测试/断开/删除）时不并发发起
  if (!beginAction(server.id, MCP_SERVER_ACTION.TEST)) return;
  try {
    const res = await mcpApi.testConnection(server.id);
    // 归一化后展示：后端给不认识的状态时显示「状态未知」，不擅自说成「未连接」
    const status = normalizeConnectionStatus(res.data.status);
    const meta = connectionMeta(status);
    const detail = [res.data.message, res.data.latencyMs !== null ? `${res.data.latencyMs} ms` : ""]
      .filter(Boolean)
      .join(" · ");
    toast(res.data.status === "connected" ? "ok" : "warn", `连接测试：${meta.label}`, detail);
    // 测试会改变后端记录的状态，重新拉一次列表，保证界面与后端一致
    await load({ silent: true });
  } catch (err) {
    toast("bad", "连接测试失败", err && err.message ? err.message : "未知错误");
  } finally {
    endAction(server.id);
  }
}

function openDetail(server) {
  detailServer.value = server;
}

function openCreate() {
  createError.value = "";
  formOpen.value = true;
}

async function onCreate(payload) {
  if (creating.value) return;
  creating.value = true;
  createError.value = "";
  try {
    const res = await mcpApi.createServer(payload);
    toast("ok", "已添加 MCP Server", `${res.data.name} · 当前状态：未连接`);
    formOpen.value = false;
    // 🔴 必须回后端重新拉：创建只登记配置，连接状态要以后端为准
    await load({ silent: true });
  } catch (err) {
    // 422 的 detail 是数组时，client.js 已经拼成可读文案
    createError.value = err && err.message ? err.message : "添加失败";
  } finally {
    creating.value = false;
  }
}

function openDelete(server) {
  // 该 Server 有操作在跑时不允许进入删除流程（避免测试中把连接删掉）
  if (!canStartServerAction(pending.value, server.id)) return;
  deleteError.value = "";
  deleteErrorStatus.value = 0;
  delTarget.value = server;
}

async function confirmDelete() {
  if (!delTarget.value) return;
  const id = delTarget.value.id;
  if (!beginAction(id, MCP_SERVER_ACTION.DELETE)) return;
  deleteError.value = "";
  deleteErrorStatus.value = 0;
  try {
    await mcpApi.deleteServer(id);
    toast("ok", "已删除 MCP Server", delTarget.value.name);
    delTarget.value = null;
    await load({ silent: true });
  } catch (err) {
    deleteErrorStatus.value = (err && err.status) || 0;
    deleteError.value = err && err.message ? err.message : "删除失败";
  } finally {
    endAction(id);
  }
}

function closeDelete() {
  if (delTarget.value && actionOf(delTarget.value.id) === MCP_SERVER_ACTION.DELETE) return;
  delTarget.value = null;
}

async function onDisconnect(server) {
  // 🔴 与 Test 共用同一把锁：同一 Server 不会同时测试和断开
  if (!beginAction(server.id, MCP_SERVER_ACTION.DISCONNECT)) return;
  try {
    const res = await mcpApi.disconnectServer(server.id);
    // 后端可能返回"已停止调用但底层清理失败"：这种不能报成完全成功
    const cleanupFailed = Boolean(res.data.message && res.data.message.includes("清理失败"));
    toast(
      cleanupFailed ? "warn" : "ok",
      cleanupFailed ? "已断开（清理未完成）" : "已断开连接",
      res.data.message || server.name
    );
    await load({ silent: true });
  } catch (err) {
    toast("bad", "断开失败", err && err.message ? err.message : "未知错误");
  } finally {
    endAction(server.id);
  }
}

onMounted(async () => {
  loading.value = true;
  try {
    const res = await mcpApi.getPermissions();
    canManage.value = res.data && res.data.can_manage === true;
  } catch {
    // 权限查询失败时按"无权限"处理（默认拒绝），不尝试管理列表
    canManage.value = false;
  } finally {
    permissionChecked.value = true;
  }
  if (canManage.value) await load();
  else loading.value = false;
});
</script>

<template>
  <div class="mcp-page">
    <PageHeader
      eyebrow="工作区"
      title="MCP 管理"
      subtitle="管理外部 MCP Server，查看可用工具并了解连接状态。"
    >
      <template #actions">
        <BaseButton
          v-if="canManage"
          icon="refresh"
          :loading="refreshing"
          @click="load({ silent: true })"
        >
          刷新状态
        </BaseButton>
        <BaseButton v-if="canManage" variant="primary" icon="plus" @click="openCreate">
          添加 Server
        </BaseButton>
      </template>
    </PageHeader>

    <ExtensionsDataNotice v-if="MOCK_ENABLED" scope="MCP Server 与工具" />

    <!-- ==================== 统计 ==================== -->
    <div class="mcp-stats">
      <div class="mcp-stat">
        <span class="mcp-stat-label">Server 总数</span>
        <strong class="mcp-stat-value">{{ loading || error ? "—" : summary.total }}</strong>
      </div>
      <div class="mcp-stat">
        <span class="mcp-stat-label">已连接</span>
        <strong class="mcp-stat-value" :class="{ 'is-ok': !loading && !error && connectedCount > 0 }">
          {{ loading || error ? "—" : connectedCount }}
        </strong>
      </div>
      <div class="mcp-stat">
        <span class="mcp-stat-label">可用工具</span>
        <strong class="mcp-stat-value">{{ loading || error ? "—" : toolCount }}</strong>
      </div>
      <div class="mcp-stat-note">
        <AppIcon name="info" :size="13" />
        统计来自后端返回，未连接状态不会被计入「已连接」。
      </div>
    </div>

    <!-- ==================== 列表 ==================== -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2>MCP Server</h2>
          <span class="card-head-sub">
            {{ loading ? "加载中…" : `共 ${servers.length} 个，当前显示 ${visibleServers.length} 个` }}
          </span>
        </div>
        <div class="mcp-toolbar">
          <select v-model="statusFilter" class="select-field" aria-label="按连接状态筛选">
            <option v-for="opt in STATUS_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </div>
      </div>

      <div class="card-body">
        <div v-if="permissionChecked && !canManage" class="error-state">
          <strong>没有 MCP / Skill 管理权限</strong>
          <span>请联系管理员在「管理中心」为你授予管理员权限（users.is_admin）。</span>
        </div>

        <LoadingState v-else-if="loading" skeleton :rows="4" />

        <div v-else-if="error" class="error-state">
          <strong v-if="notImplemented">后端接口不可用</strong>
          <strong v-else>MCP Server 列表加载失败</strong>
          <span>{{ error }}</span>
          <span v-if="errorStatus" class="code">HTTP {{ errorStatus }}</span>
          <p v-if="notImplemented" class="mcp-hint">
            当前后端没有提供 <code>GET /api/v1/mcp/servers</code>（可能是版本不匹配），
            请确认前后端版本一致后重试。
          </p>
          <div class="state-actions">
            <BaseButton size="sm" icon="refresh" @click="load()">重试</BaseButton>
          </div>
        </div>

        <EmptyState
          v-else-if="!servers.length"
          icon="cpu"
          title="暂无 MCP Server"
          desc="后端还没有配置任何 MCP Server，或尚未返回 Server 列表。"
        >
          <template #actions>
            <BaseButton size="sm" icon="refresh" @click="load()">重新加载</BaseButton>
          </template>
        </EmptyState>

        <EmptyState
          v-else-if="!visibleServers.length"
          icon="filter"
          title="没有符合筛选条件的 Server"
          desc="换一个连接状态再试。"
        >
          <template #actions>
            <BaseButton size="sm" @click="statusFilter = 'all'">清除筛选</BaseButton>
          </template>
        </EmptyState>

        <div v-else class="mcp-grid">
          <McpServerCard
            v-for="server in visibleServers"
            :key="server.id"
            :server="server"
            :busy="actionOf(server.id) !== ''"
            :testing="actionOf(server.id) === MCP_SERVER_ACTION.TEST"
            :disconnecting="actionOf(server.id) === MCP_SERVER_ACTION.DISCONNECT"
            @detail="openDetail"
            @tools="openDetail"
            @test="onTest"
            @delete="openDelete"
            @disconnect="onDisconnect"
          />
        </div>
      </div>
    </section>

    <McpServerDetailDialog
      v-if="detailServer"
      :server="detailServer"
      @close="detailServer = null"
    />

    <McpServerFormDialog
      v-if="formOpen"
      :submitting="creating"
      :error="createError"
      @close="formOpen = false"
      @submit="onCreate"
    />

    <!-- ==================== 删除确认 ==================== -->
    <BaseDialog
      v-if="delTarget"
      title="删除 MCP Server"
      icon="trash"
      icon-tone="danger"
      @close="closeDelete"
    >
      <p>确定要删除下面这个 MCP Server 配置吗？会同时断开它当前的连接。</p>
      <div class="del-target">
        <strong>{{ delTarget.name }}</strong>
        <span class="mono">{{ delTarget.id }}</span>
      </div>
      <p v-if="deleteError" class="del-error">{{ deleteError }}</p>
      <p v-if="deleteErrorStatus === 409" class="del-note">
        后端拒绝了这次删除：可能是该 Server 还有未完成请求（请稍后重试），
        或配置来自环境变量 <code>MCP_SERVERS_JSON</code>（只能由运维删除）。
      </p>
      <p v-if="deleteErrorStatus === 503" class="del-note">
        MCP 配置文件当前不可用（损坏或正被占用），后端不会覆盖它。
        请先修复 <code>backend/data/mcp_servers.json</code> 或稍后重试。
      </p>
      <p class="del-note">
        来源为「运维配置」（MCP_SERVERS_JSON）的 Server 不能在这里删除，需要运维修改环境变量并重启。
      </p>
      <template #footer>
        <span class="grow" />
        <BaseButton :disabled="deleteBusy" @click="closeDelete">取消</BaseButton>
        <BaseButton variant="danger-solid" :loading="deleteBusy" @click="confirmDelete">
          确认删除
        </BaseButton>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.mcp-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
  align-items: stretch;
  margin-bottom: var(--space-5);
}
.mcp-stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-xs);
}
.mcp-stat-label { font-size: var(--fs-11); color: var(--faint); font-weight: 600; letter-spacing: 0.02em; }
.mcp-stat-value { font-size: var(--fs-22); font-weight: 700; color: var(--text-strong); line-height: 1.2; }
.mcp-stat-value.is-ok { color: var(--ok); }
.mcp-stat-note {
  grid-column: 1 / -1;
  display: inline-flex; align-items: center; gap: 6px;
  font-size: var(--fs-11); color: var(--faint);
}
.mcp-toolbar { display: flex; gap: var(--space-2); align-items: center; }
.mcp-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: var(--space-4);
}
.mcp-hint { margin: var(--space-2) 0 0; font-size: var(--fs-12); color: var(--muted); max-width: 640px; }
.del-target {
  display: grid; gap: 2px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
}
.del-target .mono { font-size: var(--fs-11); color: var(--faint); }
.del-error {
  margin: var(--space-2) 0 0; padding: 8px 10px;
  font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.del-note { margin: var(--space-2) 0 0; font-size: var(--fs-11); color: var(--faint); }
.grow { flex: 1; }
@media (max-width: 760px) {
  .mcp-stats { grid-template-columns: 1fr; }
  .mcp-grid { grid-template-columns: 1fr; }
}
</style>
