<script setup>
/**
 * MCP Server 详情弹窗。
 *
 * 🔴 敏感信息双重防护：
 *    1. 后端只应返回脱敏后的 config_summary；
 *    2. 前端再做一次 key 级过滤 —— 命中 password / secret / token / key 等
 *       一律显示「已隐藏」，即使后端漏脱敏也不会打到界面上。
 * 🔴 STDIO 启动命令只读展示，**不提供任何执行入口**。
 */
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import LoadingState from "@/components/LoadingState.vue";
import McpToolItem from "@/components/McpToolItem.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { mcpApi } from "@/api/mcpApi.js";
import { formatDateTime } from "@/utils/format.js";
import {
  connectionMeta,
  formatBool,
  formatToolCount,
  transportLabel,
} from "@/utils/extensions.js";

const props = defineProps({
  server: { type: Object, required: true },
});

const emit = defineEmits(["close"]);

const SENSITIVE_KEY = /(pass(word|wd)?|secret|token|api[-_]?key|credential|authorization|private[-_]?key|pwd)/i;

const tools = ref([]);
const loading = ref(true);
const error = ref("");

const meta = computed(() => connectionMeta(props.server.status));

const configRows = computed(() => {
  const cfg = props.server.configSummary;
  if (!cfg || typeof cfg !== "object") return [];
  return Object.entries(cfg).map(([k, v]) => ({
    key: k,
    value: SENSITIVE_KEY.test(k) ? "已隐藏（敏感配置不展示）" : String(v ?? "—"),
    masked: SENSITIVE_KEY.test(k),
  }));
});

onMounted(async () => {
  loading.value = true;
  error.value = "";
  try {
    const res = await mcpApi.listServerTools(props.server.id);
    tools.value = res.data.items;
  } catch (err) {
    error.value = err && err.message ? err.message : "工具列表加载失败";
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <BaseDialog :title="`MCP Server · ${server.name}`" icon="cpu" size="lg" @close="emit('close')">
    <div class="mcp-detail">
      <div class="kv">
        <div class="kv-row">
          <span class="k">Server 名称</span>
          <span class="v"><strong>{{ server.name }}</strong></span>
        </div>
        <div class="kv-row">
          <span class="k">标识</span>
          <span class="v"><code>{{ server.id }}</code></span>
        </div>
        <div class="kv-row">
          <span class="k">传输方式</span>
          <span class="v">{{ transportLabel(server.transport) }}</span>
        </div>
        <div class="kv-row">
          <span class="k">连接状态</span>
          <span class="v">
            <StatusBadge :tone="meta.tone" :label="meta.label" dot />
            <span v-if="server.latencyMs !== null" class="faint"> · {{ server.latencyMs }} ms</span>
          </span>
        </div>
        <div class="kv-row">
          <span class="k">工具数量</span>
          <span class="v">{{ formatToolCount(server.toolCount) }}</span>
        </div>
        <div class="kv-row">
          <span class="k">是否启用</span>
          <span class="v">{{ formatBool(server.enabled) }}</span>
        </div>
        <div class="kv-row">
          <span class="k">最近更新</span>
          <span class="v">
            <span v-if="server.updatedAt">{{ formatDateTime(server.updatedAt) }}</span>
            <span v-else class="faint">暂无</span>
          </span>
        </div>
      </div>

      <div v-if="configRows.length" class="mcp-detail-block">
        <div class="section-label">配置摘要（已脱敏）</div>
        <div class="kv">
          <div v-for="row in configRows" :key="row.key" class="kv-row">
            <span class="k">{{ row.key }}</span>
            <span class="v" :class="{ 'is-masked': row.masked }">{{ row.value }}</span>
          </div>
        </div>
      </div>

      <div v-if="server.command" class="mcp-detail-block">
        <div class="section-label">STDIO 启动命令（只读展示，前端不执行）</div>
        <pre class="code mcp-command">{{ server.command }}</pre>
      </div>

      <div v-if="server.url" class="mcp-detail-block">
        <div class="section-label">服务地址</div>
        <pre class="code mcp-command">{{ server.url }}</pre>
      </div>

      <p v-if="server.lastError" class="mcp-detail-error">
        <AppIcon name="alert-circle" :size="14" />
        {{ server.lastError }}
      </p>

      <div class="mcp-detail-block">
        <div class="section-label">工具列表</div>
        <LoadingState v-if="loading" title="正在加载工具列表…" />
        <div v-else-if="error" class="error-state">
          <strong>工具列表加载失败</strong>
          <span class="code">{{ error }}</span>
        </div>
        <div v-else-if="!tools.length" class="empty-state is-compact">
          <div class="state-icon"><AppIcon name="inbox" :size="18" /></div>
          <strong>该 Server 暂未提供可用工具</strong>
          <span>可能是尚未连接，或后端未暴露工具清单。</span>
        </div>
        <div v-else>
          <McpToolItem v-for="tool in tools" :key="tool.id" :tool="tool" :show-server="false" />
        </div>
      </div>
    </div>

    <template #footer>
      <span class="mcp-detail-foot-hint">
        <AppIcon name="info" :size="13" />
        工具的实际调用由后端负责，前端不建立 STDIO 连接。
      </span>
      <span class="grow" />
      <button type="button" class="btn" @click="emit('close')">关闭</button>
    </template>
  </BaseDialog>
</template>

<style scoped>
.mcp-detail { display: grid; gap: var(--space-5); }
.mcp-detail-block { display: grid; gap: var(--space-2); }
.mcp-detail-error {
  display: flex; gap: 6px; align-items: flex-start; margin: 0;
  padding: 8px 10px; font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.mcp-command { margin: 0; white-space: pre-wrap; word-break: break-all; font-size: var(--fs-12); }
.is-masked { color: var(--faint); font-style: italic; }
.mcp-detail-foot-hint { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-11); color: var(--faint); }
.grow { flex: 1; }
</style>
