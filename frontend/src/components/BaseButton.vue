<script setup>
/**
 * 统一按钮：视觉变体 + loading / disabled / icon，行为与普通 button 完全一致。
 * 不包裹任何业务逻辑，只负责样式与状态呈现。
 */
import { computed } from "vue";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  variant: { type: String, default: "default" }, // default | primary | danger | danger-solid | ghost | subtle
  size: { type: String, default: "md" }, // sm | md | lg
  type: { type: String, default: "button" },
  icon: { type: String, default: "" },
  trailingIcon: { type: String, default: "" },
  loading: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
  block: { type: Boolean, default: false },
  iconOnly: { type: Boolean, default: false },
  title: { type: String, default: "" },
});

const emit = defineEmits(["click"]);

const classes = computed(() => [
  "btn",
  props.variant !== "default" ? props.variant : "",
  props.size !== "md" ? props.size : "",
  props.iconOnly ? "icon" : "",
  props.block ? "block" : "",
  props.loading ? "is-loading" : "",
]);

function onClick(e) {
  if (props.disabled || props.loading) return;
  emit("click", e);
}
</script>

<template>
  <button
    :type="type"
    :class="classes"
    :disabled="disabled || loading"
    :title="title"
    :aria-busy="loading || undefined"
    @click="onClick"
  >
    <AppIcon v-if="icon" :name="icon" :size="size === 'sm' ? 14 : 16" />
    <slot v-if="!iconOnly" />
    <AppIcon v-if="trailingIcon && !iconOnly" :name="trailingIcon" :size="size === 'sm' ? 14 : 16" />
  </button>
</template>
