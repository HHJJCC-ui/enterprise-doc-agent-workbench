<script setup>
/**
 * 聊天输入区的 Skill 选择器。
 *
 * 🔴 默认状态是「默认 Agent」——**不自动选中任何 Skill**。
 * 🔴 只把 Skill 名称传给父组件，全文永远不进聊天请求。
 * 🔴 只展示「可用」的 Skill；不可用的不出现（详情页会说明原因）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import { SKILL_AVAILABILITY } from "@/utils/extensions.js";

const props = defineProps({
  modelValue: { type: String, default: "" },
  skills: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  error: { type: String, default: "" },
  disabled: { type: Boolean, default: false },
  // Mock 预览模式下显示「演示数据」标记，避免把示例 Skill 当成真实能力
  demo: { type: Boolean, default: false },
});

const emit = defineEmits(["update:modelValue", "reload"]);

const open = ref(false);
const root = ref(null);

const available = computed(() =>
  props.skills.filter((s) => s.availability === SKILL_AVAILABILITY.AVAILABLE)
);
const hasSelection = computed(() => Boolean(props.modelValue));

function toggle() {
  if (props.disabled) return;
  open.value = !open.value;
}

function choose(name) {
  emit("update:modelValue", name || "");
  open.value = false;
}

function clear() {
  emit("update:modelValue", "");
  open.value = false;
}

function onDocClick(e) {
  if (!open.value) return;
  if (root.value && !root.value.contains(e.target)) open.value = false;
}
function onEsc(e) {
  if (e.key === "Escape") open.value = false;
}

onMounted(() => {
  document.addEventListener("click", onDocClick, true);
  document.addEventListener("keydown", onEsc);
});
onBeforeUnmount(() => {
  document.removeEventListener("click", onDocClick, true);
  document.removeEventListener("keydown", onEsc);
});
</script>

<template>
  <div ref="root" class="skill-picker">
    <button
      type="button"
      class="skill-picker-trigger"
      :class="{ 'is-active': hasSelection }"
      :disabled="disabled"
      :aria-expanded="open"
      :title="hasSelection ? `当前使用 Skill：${modelValue}` : '当前使用默认 Agent'"
      @click="toggle"
    >
      <AppIcon name="sparkles" :size="13" />
      <span class="skill-picker-label">
        {{ hasSelection ? modelValue : "默认 Agent" }}
      </span>
      <span v-if="hasSelection" class="skill-picker-tag">SKILL</span>
      <AppIcon :name="open ? 'chevron-up' : 'chevron-down'" :size="13" />
    </button>

    <button
      v-if="hasSelection"
      type="button"
      class="skill-picker-clear"
      title="清除 Skill 选择"
      aria-label="清除 Skill 选择"
      @click="clear"
    >
      <AppIcon name="x" :size="12" />
    </button>

    <div v-if="open" class="skill-picker-pop" role="listbox">
      <div class="skill-picker-pop-head">
        <span>
          选择本轮使用的 Skill
          <em v-if="demo" class="skill-picker-demo">演示数据</em>
        </span>
        <button type="button" class="icon-btn" title="刷新列表" :disabled="loading" @click="emit('reload')">
          <AppIcon name="refresh" :size="13" />
        </button>
      </div>

      <div v-if="loading" class="skill-picker-hint">正在加载 Skill 列表…</div>
      <div v-else-if="error" class="skill-picker-error">
        <AppIcon name="alert-circle" :size="13" />
        <span>{{ error }}</span>
        <button type="button" class="btn-link" @click="emit('reload')">重试</button>
      </div>
      <div v-else class="skill-picker-list">
        <button
          type="button"
          class="skill-option"
          :class="{ 'is-selected': !hasSelection }"
          role="option"
          :aria-selected="!hasSelection"
          @click="choose('')"
        >
          <span class="skill-option-name">默认 Agent</span>
          <span class="skill-option-desc">不附加任何 Skill，使用内置的通用问答行为。</span>
          <AppIcon v-if="!hasSelection" class="skill-option-check" name="check" :size="14" />
        </button>

        <button
          v-for="s in available"
          :key="s.name"
          type="button"
          class="skill-option"
          :class="{ 'is-selected': s.name === modelValue }"
          role="option"
          :aria-selected="s.name === modelValue"
          @click="choose(s.name)"
        >
          <span class="skill-option-name">{{ s.name }}</span>
          <span class="skill-option-desc">{{ s.description || "后端未提供描述" }}</span>
          <AppIcon v-if="s.name === modelValue" class="skill-option-check" name="check" :size="14" />
        </button>

        <p v-if="!available.length" class="skill-picker-hint">
          后端暂未提供可用的 Skill。
        </p>
      </div>

      <div class="skill-picker-pop-foot">
        <AppIcon name="info" :size="12" />
        仅把 Skill 名称随请求发送，不发送 Skill 全文。
      </div>
    </div>
  </div>
</template>

<style scoped>
.skill-picker { position: relative; display: inline-flex; align-items: center; gap: 4px; }
.skill-picker-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 260px;
  padding: 4px 9px;
  font: inherit;
  font-size: var(--fs-11);
  font-weight: 600;
  color: var(--muted);
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-full);
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease);
}
.skill-picker-trigger:hover:not(:disabled) { border-color: var(--brand-border); color: var(--brand-ink); }
.skill-picker-trigger.is-active {
  color: var(--brand-ink);
  background: var(--brand-soft);
  border-color: var(--brand-border);
}
.skill-picker-trigger:disabled { opacity: 0.6; cursor: not-allowed; }
.skill-picker-label { max-width: 170px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.skill-picker-tag {
  font-size: 9px; letter-spacing: 0.06em; padding: 0 4px;
  border-radius: 3px; background: var(--brand); color: #fff;
}
.skill-picker-clear {
  display: grid; place-items: center;
  width: 18px; height: 18px;
  border: 1px solid var(--border);
  border-radius: 50%;
  background: var(--surface);
  color: var(--faint);
  cursor: pointer;
}
.skill-picker-clear:hover { color: var(--bad); border-color: var(--bad-border); background: var(--bad-soft); }

.skill-picker-pop {
  position: absolute;
  bottom: calc(100% + 8px);
  left: 0;
  z-index: 40;
  width: min(420px, 86vw);
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  box-shadow: var(--shadow-md);
  overflow: hidden;
}
.skill-picker-pop-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 8px 12px; font-size: var(--fs-11); font-weight: 650; color: var(--gray-700);
  background: var(--surface-2); border-bottom: 1px solid var(--border);
}
.skill-picker-demo {
  font-style: normal;
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.04em;
  margin-left: 6px;
  padding: 1px 5px;
  border-radius: 3px;
  color: var(--warn);
  background: var(--warn-soft);
  border: 1px solid var(--warn-border);
}
.skill-picker-list { max-height: 300px; overflow-y: auto; padding: 4px; }
.skill-option {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 8px;
  width: 100%;
  padding: 8px 10px;
  text-align: left;
  font: inherit;
  background: none;
  border: 0;
  border-radius: var(--radius-sm);
  cursor: pointer;
}
.skill-option:hover { background: var(--surface-2); }
.skill-option.is-selected { background: var(--brand-softer); }
.skill-option-name { font-size: var(--fs-13); font-weight: 600; color: var(--text); }
.skill-option-desc { grid-column: 1 / 2; font-size: var(--fs-11); color: var(--muted); line-height: 1.5; }
.skill-option-check { grid-row: 1 / 3; align-self: center; color: var(--brand); }
.skill-picker-hint { margin: 0; padding: 10px 12px; font-size: var(--fs-11); color: var(--faint); }
.skill-picker-error {
  display: flex; align-items: center; gap: 6px;
  padding: 10px 12px; font-size: var(--fs-11); color: var(--bad);
}
.skill-picker-pop-foot {
  display: flex; align-items: center; gap: 5px;
  padding: 6px 12px; font-size: var(--fs-11); color: var(--faint);
  background: var(--surface-2); border-top: 1px solid var(--border);
}
</style>
