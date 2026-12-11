<script setup>
/**
 * 统一状态标签。tone 只影响视觉，文案由调用方传入真实后端状态值映射结果。
 * 🔴 不做任何状态推断或伪造，调用方必须传入真实数据。
 */
import { computed } from "vue";

const props = defineProps({
  tone: { type: String, default: "" }, // '' | ok | warn | bad | info | primary
  label: { type: String, required: true },
  dot: { type: Boolean, default: false },
  mono: { type: Boolean, default: false },
  title: { type: String, default: "" },
});

const classes = computed(() => ["badge", props.tone, props.mono ? "mono" : ""]);
</script>

<template>
  <span :class="classes" :title="title || undefined">
    <span v-if="dot" class="badge-dot" />
    {{ label }}
  </span>
</template>
