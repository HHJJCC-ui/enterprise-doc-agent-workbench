<script setup>
/**
 * MCP Server 卡片。
 *
 * 🔴 连接状态、工具数、更新时间全部来自后端返回值：
 *    缺失时显示「状态未知 / —」，绝不默认成「已连接」。
 */
import { computed } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { formatDateTime } from "@/utils/format.js";
import {
  MCP_CONNECTION_STATUS,
  authTypeLabel,
  connectionMeta,
  formatBool,
  formatToolCount,
  sourceLabel,
  transportLabel,
} from "@/utils/extensions.js";

const props = defineProps({
  server: { type: Object, required: true },
  testing: { type: Boolean, default: false },
  disconnecting: { type: Boolean, default: false },
  // 🔴 同一 Server 上有任何操作在跑（测试/断开/删除）时，其余按钮必须禁用
  busy: { type: Boolean, default: false },
});

const emit = defineEmits(["detail", "test", "tools", "delete", "disconnect"]);

const meta = computed(() => connectionMeta(props.server.status));
const isError = computed(
  () =>
    props.server.status === MCP_CONNECTION_STATUS.ERROR ||
    props.server.status === MCP_CONNECTION_STATUS.INVALID
);
const isConnected = computed(() => props.server.status === MCP_CONNECTION_STATUS.CONNECTED);
const canTest = computed(
  () =>
    !props.busy &&
    props.server.status !== MCP_CONNECTION_STATUS.INVALID &&
    props.server.enabled !== false
);
// 运维在 MCP_SERVERS_JSON 里配置的 Server 不允许在管理页删除
const canDelete = computed(() => props.server.source !== "env");
const sourceText = computed(() => sourceLabel(props.server.source));
</script>

<template>
  <article class="mcp-card" :class="{ 'is-error': isError }">
    <header class="mcp-card-head">
      <div class="mcp-card-title">
        <span class="mcp-card-icon"><AppIcon name="cpu" :size="16" /></span>
        <div class="mcp-card-name">
          <strong>{{ server.name }}</strong>
          <span class="mcp-card-id mono">{{ server.id }}</span>
        </div>
      </div>
      <StatusBadge :tone="meta.tone" :label="meta.label" dot />
    </header>

    <p v-if="server.description" class="mcp-card-desc">{{ server.description }}</p>
    <p v-else class="mcp-card-desc faint">后端未提供说明。</p>

    <div class="mcp-card-meta">
      <span class="mcp-meta-item">
        <AppIcon name="link" :size="13" />
        {{ transportLabel(server.transport) }}
      </span>
      <span class="mcp-meta-item">
        <AppIcon name="layers" :size="13" />
        工具 {{ formatToolCount(server.toolCount) }}
      </span>
      <span class="mcp-meta-item">
        <AppIcon name="check-circle" :size="13" />
        启用 {{ formatBool(server.enabled) }}
      </span>
      <span v-if="server.transport === 'http'" class="mcp-meta-item">
        <AppIcon name="shield" :size="13" />
        {{ authTypeLabel(server.authType) }}
      </span>
      <span class="mcp-meta-item" :class="{ faint: server.source === 'unknown' }">
        <AppIcon name="info" :size="13" />
        {{ sourceText }}
      </span>
    </div>

    <div class="mcp-card-time">
      <AppIcon name="clock" :size="12" />
      <span v-if="server.updatedAt">最近更新 {{ formatDateTime(server.updatedAt) }}</span>
      <span v-else class="faint">暂无状态更新时间</span>
    </div>

    <p v-if="isError && server.lastError" class="mcp-card-error">
      <AppIcon name="alert-circle" :size="13" />
      {{ server.lastError }}
    </p>

    <footer class="mcp-card-actions">
      <BaseButton size="sm" icon="external-link" @click="emit('detail', server)">详情</BaseButton>
      <BaseButton
        size="sm"
        icon="play"
        :loading="testing"
        :disabled="!canTest"
        @click="emit('test', server)"
      >
        {{ testing ? "测试中…" : "测试连接" }}
      </BaseButton>
      <BaseButton size="sm" variant="ghost" icon="layers" @click="emit('tools', server)">
        查看工具
      </BaseButton>
      <BaseButton
        v-if="isConnected"
        size="sm"
        variant="ghost"
        icon="x"
        :loading="disconnecting"
        :disabled="busy"
        @click="emit('disconnect', server)"
      >
        {{ disconnecting ? "断开中…" : "断开" }}
      </BaseButton>
      <BaseButton
        v-if="canDelete"
        size="sm"
        variant="ghost"
        icon="trash"
        title="删除这个 Server 配置"
        :disabled="busy"
        @click="emit('delete', server)"
      >
        删除
      </BaseButton>
    </footer>
  </article>
</template>

<style scoped>
.mcp-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-xs);
  min-width: 0;
}
.mcp-card.is-error { border-color: var(--bad-border); }
.mcp-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--space-2); }
.mcp-card-title { display: flex; gap: var(--space-2); min-width: 0; }
.mcp-card-icon {
  display: grid; place-items: center;
  width: 30px; height: 30px; flex: 0 0 auto;
  border-radius: var(--radius-sm);
  background: var(--brand-soft);
  color: var(--brand-ink);
}
.mcp-card-name { display: flex; flex-direction: column; min-width: 0; line-height: 1.35; }
.mcp-card-name strong { font-size: var(--fs-14); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mcp-card-id { font-size: var(--fs-11); color: var(--faint); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mcp-card-desc { margin: 0; font-size: var(--fs-12); color: var(--muted); line-height: var(--lh-base); }
.mcp-card-meta { display: flex; flex-wrap: wrap; gap: var(--space-3); font-size: var(--fs-12); color: var(--muted); }
.mcp-meta-item { display: inline-flex; align-items: center; gap: 5px; }
.mcp-card-time { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-11); color: var(--faint); }
.mcp-card-error {
  display: flex; gap: 6px; align-items: flex-start;
  margin: 0; padding: 8px 10px;
  font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.mcp-card-actions { display: flex; flex-wrap: wrap; gap: var(--space-2); margin-top: auto; }
</style>
