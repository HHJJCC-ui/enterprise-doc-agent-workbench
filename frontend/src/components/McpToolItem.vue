<script setup>
/**
 * 单个 MCP Tool 条目：默认收起，点开展示参数 Schema。
 *
 * 🔴 只展示后端给的字段，不推断权限、不补默认值。
 * 🔴 不提供任何「执行工具」入口 —— 工具调用属于后端职责。
 */
import { ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import SchemaView from "@/components/SchemaView.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { formatBool, toolPermissionMeta } from "@/utils/extensions.js";

const props = defineProps({
  tool: { type: Object, required: true },
  showServer: { type: Boolean, default: true },
});

const open = ref(false);

function toggle() {
  open.value = !open.value;
}
</script>

<template>
  <div class="tool-item" :class="{ 'is-open': open }">
    <button
      type="button"
      class="tool-head"
      :aria-expanded="open"
      @click="toggle"
    >
      <span class="tool-caret">
        <AppIcon :name="open ? 'chevron-down' : 'chevron-right'" :size="14" />
      </span>
      <span class="tool-name"><code>{{ tool.name }}</code></span>
      <StatusBadge
        :tone="toolPermissionMeta(tool.permission).tone"
        :label="toolPermissionMeta(tool.permission).label"
      />
      <span class="tool-flag">
        需确认：{{ formatBool(tool.requiresConfirmation) }}
      </span>
      <span v-if="showServer && tool.serverName" class="tool-server">
        {{ tool.serverName }}
      </span>
    </button>

    <div v-if="open" class="tool-body">
      <p v-if="tool.description" class="tool-desc">{{ tool.description }}</p>
      <p v-else class="tool-desc faint">后端未提供工具说明。</p>

      <div class="section-label">输入参数</div>
      <SchemaView :schema="tool.inputSchema" />
    </div>
  </div>
</template>

<style scoped>
.tool-item { border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--surface); }
.tool-item + .tool-item { margin-top: var(--space-2); }
.tool-head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  padding: 10px var(--space-3);
  background: none;
  border: 0;
  cursor: pointer;
  font: inherit;
  text-align: left;
  border-radius: var(--radius-sm);
}
.tool-head:hover { background: var(--surface-2); }
.tool-caret { display: grid; place-items: center; color: var(--faint); }
.tool-name { font-weight: 600; font-size: var(--fs-13); min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.tool-name code { font-family: var(--mono); font-size: var(--fs-12); }
.tool-flag { font-size: var(--fs-11); color: var(--muted); }
.tool-server { margin-left: auto; font-size: var(--fs-11); color: var(--faint); }
.tool-body { padding: 0 var(--space-3) var(--space-3); }
.tool-desc { margin: 0 0 var(--space-3); font-size: var(--fs-12); color: var(--muted); line-height: var(--lh-base); }
</style>
