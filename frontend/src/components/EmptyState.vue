<script setup>
/** 品牌化空状态：图标 + 标题 + 说明 + 可选操作按钮。 */
import AppIcon from "@/components/AppIcon.vue";

defineProps({
  icon: { type: String, default: "inbox" },
  title: { type: String, default: "暂无数据" },
  desc: { type: String, default: "" },
  tone: { type: String, default: "" }, // '' | brand | bad
  compact: { type: Boolean, default: false },
});
</script>

<template>
  <div class="empty-state" :class="{ 'is-compact': compact }">
    <div class="state-icon" :class="tone"><AppIcon :name="icon" :size="20" /></div>
    <strong>{{ title }}</strong>
    <span v-if="desc">{{ desc }}</span>
    <div v-if="$slots.actions" class="state-actions"><slot name="actions" /></div>
  </div>
</template>

<style scoped>
.empty-state.is-compact { padding: var(--space-6) var(--space-4); }
</style>
