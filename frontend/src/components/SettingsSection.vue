<script setup>
/**
 * 设置页 · 统一分组容器（纯布局，无任何业务逻辑）。
 * 复用知枢 tokens，主区与侧栏共用同一视觉语言；compact 用于侧栏的轻量区块。
 */
import AppIcon from "@/components/AppIcon.vue";

defineProps({
  title: { type: String, required: true },
  desc: { type: String, default: "" },
  icon: { type: String, default: "" },
  compact: { type: Boolean, default: false },
});
</script>

<template>
  <section class="ss" :class="{ 'is-compact': compact }">
    <div class="ss-head">
      <span v-if="icon" class="ss-icon"><AppIcon :name="icon" :size="16" /></span>
      <div class="ss-titles">
        <h2>{{ title }}</h2>
        <p v-if="desc">{{ desc }}</p>
      </div>
      <div v-if="$slots.aside" class="ss-aside"><slot name="aside" /></div>
    </div>
    <div class="ss-body"><slot /></div>
  </section>
</template>

<style scoped>
.ss {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  overflow: hidden;
  min-width: 0;
}
.ss-head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
}
.ss-icon {
  width: 30px; height: 30px; flex: 0 0 auto;
  display: grid; place-items: center;
  border-radius: var(--radius-sm);
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand);
}
.ss-titles { flex: 1 1 auto; min-width: 0; }
.ss-titles h2 { font-size: var(--fs-14); font-weight: 650; }
.ss-titles p { margin-top: 2px; font-size: var(--fs-12); line-height: 1.55; color: var(--faint); }
.ss-aside { flex: 0 0 auto; }
.ss-body { padding: var(--space-5); }
.ss.is-compact .ss-head { padding: var(--space-3) var(--space-4); }
.ss.is-compact .ss-body { padding: var(--space-4); }
.ss.is-compact .ss-titles h2 { font-size: var(--fs-13); }

@media (max-width: 700px) {
  .ss-head { padding: var(--space-3) var(--space-4); flex-wrap: wrap; }
  .ss-body { padding: var(--space-4); }
  .ss-aside { width: 100%; }
}
</style>
