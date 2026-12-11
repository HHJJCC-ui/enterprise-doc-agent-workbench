<script setup>
/**
 * 统一对话框：遮罩点击 / Esc 关闭，支持标题图标与底部操作插槽。
 * 视觉与焦点状态全局统一（与各页面对话框一致）。
 */
import { onBeforeUnmount, onMounted } from "vue";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  title: { type: String, required: true },
  size: { type: String, default: "md" }, // md | lg
  icon: { type: String, default: "" },
  iconTone: { type: String, default: "brand" }, // brand | danger
  hideFooter: { type: Boolean, default: false },
});

const emit = defineEmits(["close"]);

function onEsc(e) {
  if (e.key === "Escape") emit("close");
}
onMounted(() => document.addEventListener("keydown", onEsc));
onBeforeUnmount(() => document.removeEventListener("keydown", onEsc));
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal" :class="{ 'modal-lg': size === 'lg' }" role="dialog" aria-modal="true" :aria-label="title">
      <div class="modal-head">
        <h3>{{ title }}</h3>
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <AppIcon name="x" :size="16" />
        </button>
      </div>

      <div class="modal-body">
        <div v-if="icon" class="modal-icon" :class="iconTone">
          <AppIcon :name="icon" :size="18" />
        </div>
        <slot />
      </div>

      <div v-if="!hideFooter" class="modal-foot">
        <slot name="footer" />
      </div>
    </div>
  </div>
</template>
