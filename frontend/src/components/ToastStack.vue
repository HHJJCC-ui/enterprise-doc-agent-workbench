<script setup>
/**
 * Toast 渲染栈（由原 js/ui.js 的命令式 DOM 操作迁移为声明式）。
 */
import { toastState, dismissToast } from "@/composables/useToast";
</script>

<template>
  <div class="toast-stack">
    <TransitionGroup name="toast">
      <div v-for="t in toastState.items" :key="t.id" :class="['toast', t.type]" @click="dismissToast(t.id)">
        <div class="t-title">{{ t.title }}</div>
        <div v-if="t.desc" class="t-desc">{{ t.desc }}</div>
      </div>
    </TransitionGroup>
  </div>
</template>

<style scoped>
.toast {
  cursor: pointer;
}
</style>
