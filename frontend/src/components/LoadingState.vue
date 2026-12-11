<script setup>
/** 统一加载态：文字 + spinner；skeleton 模式用于表格/列表占位。 */
defineProps({
  title: { type: String, default: "加载中…" },
  skeleton: { type: Boolean, default: false },
  rows: { type: Number, default: 4 },
});
</script>

<template>
  <div v-if="skeleton" class="sk-wrap">
    <div v-for="i in rows" :key="i" class="sk-row">
      <div class="skeleton sk-line" :style="{ width: `${[92, 74, 84, 62][(i - 1) % 4]}%` }" />
    </div>
  </div>
  <div v-else class="loading-state">{{ title }}</div>
</template>

<style scoped>
.sk-wrap { padding: var(--space-5); display: grid; gap: var(--space-3); }
.sk-row { display: flex; }
.sk-line { height: 12px; }
</style>
