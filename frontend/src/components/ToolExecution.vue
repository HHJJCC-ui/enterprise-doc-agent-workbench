<script setup>
/**
 * Agent 执行过程（独立信息层级、可折叠）。
 *
 * 🔴 数据真实性约束：steps 只能由 AgentView 依据真实 SSE 事件构造：
 *    stage(name/label/calls) / tool(name/count/filenames) / done(elapsed_ms) / error(message)。
 *    组件自身不生成、不推测、不补全任何阶段，也不使用计时器伪造进度。
 * 🔴 完成后只在视觉上收敛（紧凑排版），步骤节点始终保留在 DOM 中，
 *    便于用户随时展开核对真实执行记录，也保证既有回归断言可读。
 */
import { computed, ref, watch } from "vue";

import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  steps: { type: Array, default: () => [] },
  running: { type: Boolean, default: false },
});

const open = ref(true);

watch(
  () => props.running,
  (v) => {
    if (v) open.value = true;
  },
);

const hasError = computed(() => props.steps.some((s) => s.tone === "error"));
const hasCancelled = computed(() => props.steps.some((s) => s.tone === "cancelled"));
const toolCount = computed(() => props.steps.filter((s) => s.tone === "tool").length);
const currentStep = computed(() => {
  if (!props.running) return null;
  const last = props.steps[props.steps.length - 1];
  return last && last.tone === "running" ? last.label : null;
});

const stateLabel = computed(() => {
  if (props.running) return "执行中";
  if (hasCancelled.value) return "已停止";
  if (hasError.value) return "执行失败";
  return "已完成";
});

const toneIcon = {
  running: "loader",
  done: "check-circle",
  tool: "database",
  error: "alert-circle",
  cancelled: "x",
};

/** 阶段语义：把真实 stage/tool/done 事件映射为简短的类别标签 */
function stageKind(step) {
  const icon = step.icon || "";
  if (step.tone === "tool") return "工具";
  if (step.tone === "error") return "异常";
  if (step.tone === "cancelled") return "中止";
  if (step.tone === "done") return "完成";
  if (icon === "database") return "检索";
  if (icon === "cpu") return "生成";
  if (icon === "sparkles" || icon === "loader") return "思考";
  return "阶段";
}
</script>

<template>
  <div v-if="steps.length" class="tool-exec" :class="{ 'is-open': open, 'is-running': running, 'is-error': hasError, 'is-cancelled': hasCancelled }">
    <button class="tool-exec-head" type="button" :aria-expanded="open" @click="open = !open">
      <span class="tool-exec-state">
        <span v-if="running" class="tool-exec-spinner" />
        <AppIcon v-else :name="hasError ? 'alert-circle' : hasCancelled ? 'x' : 'check-circle'" :size="14" />
      </span>
      <span class="tool-exec-heading">
        <strong class="tool-exec-title">执行过程</strong>
        <span class="tool-exec-summary">
          {{ steps.length }} 步<span v-if="toolCount"> · {{ toolCount }} 次工具调用</span>
          <span v-if="running && currentStep"> · {{ currentStep }}</span>
        </span>
      </span>
      <span class="tool-exec-status" :class="{ 'is-live': running }">{{ stateLabel }}</span>
      <AppIcon class="tool-exec-caret" name="chevron-down" :size="14" />
    </button>

    <div v-if="open" class="tool-exec-steps">
      <div
        v-for="(step, i) in steps"
        :key="step.id ?? i"
        class="tool-step"
        :class="[`tone-${step.tone}`, { 'is-current': running && i === steps.length - 1 }]"
      >
        <span class="tool-step-icon" :class="step.tone">
          <AppIcon
            :name="step.icon || toneIcon[step.tone] || 'info'"
            :size="14"
            :class="{ 'spin-icon': step.tone === 'running' }"
          />
        </span>
        <span class="tool-step-content">
          <span class="tool-step-line">
            <span class="tool-step-kind">{{ stageKind(step) }}</span>
            <span class="tool-step-text">{{ step.label }}</span>
          </span>
          <span v-if="step.detail" class="tool-step-detail">{{ step.detail }}</span>
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tool-step-icon.running .spin-icon { animation: spin 1.1s linear infinite; }
</style>
