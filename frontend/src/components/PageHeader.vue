<script setup>
/** 页面标题 + 说明 + 右侧操作区（所有业务页统一使用）。 */
defineProps({
  title: { type: String, required: true },
  subtitle: { type: String, default: "" },
  eyebrow: { type: String, default: "" },
});
</script>

<template>
  <div class="page-head">
    <div class="page-head-main">
      <div v-if="eyebrow" class="page-eyebrow">{{ eyebrow }}</div>
      <h1>{{ title }}</h1>
      <p v-if="subtitle" class="page-head-sub">{{ subtitle }}</p>
    </div>
    <div v-if="$slots.actions" class="page-head-actions"><slot name="actions" /></div>
  </div>
</template>

<style scoped>
.page-eyebrow {
  font-size: var(--fs-11);
  font-weight: 650;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--brand-ink);
  margin-bottom: 6px;
}
</style>
