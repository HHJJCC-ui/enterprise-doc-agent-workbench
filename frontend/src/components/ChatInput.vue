<script setup>
/**
 * 聊天输入组件：固定于对话区底部、自动增高、Enter 发送 / Shift+Enter 换行、
 * 生成中切换为「停止生成」。所有状态由父组件真实驱动。
 *
 * 🔴 不改变发送逻辑、快捷键、输入法处理与 emit 契约。
 */
import { nextTick, ref, watch } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";

const props = defineProps({
  modelValue: { type: String, default: "" },
  running: { type: Boolean, default: false },
  ready: { type: Boolean, default: true },
  maxLength: { type: Number, default: 500 },
  placeholder: { type: String, default: "向知识库提问…" },
  hint: { type: String, default: "" },
});

const emit = defineEmits(["update:modelValue", "send", "stop"]);
const textarea = ref(null);
const composed = ref(false);
const focused = ref(false);

function adjust() {
  const el = textarea.value;
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
}

watch(() => props.modelValue, () => nextTick(adjust));

function onInput(e) {
  emit("update:modelValue", e.target.value);
  adjust();
}
function onKeydown(e) {
  if (e.key !== "Enter" || e.shiftKey || e.isComposing || composed.value) return;
  e.preventDefault();
  trySend();
}
function trySend() {
  if (!props.modelValue.trim() || props.running || !props.ready) return;
  emit("send");
}
function setText(v) {
  emit("update:modelValue", v);
}
defineExpose({ setText, focus: () => textarea.value?.focus() });
</script>

<template>
  <div class="chat-composer-wrap">
    <div class="chat-composer">
      <!-- 可选工具条（如 Skill 选择器）：与输入框同宽同左边界，位于输入框正上方 -->
      <div v-if="$slots.toolbar" class="chat-composer-toolbar"><slot name="toolbar" /></div>
      <div class="chat-composer-box" :class="{ 'is-focused': focused, 'is-running': running }">
        <!-- 顶部状态条：真实输入提示 / 执行中提示 -->
        <div class="chat-composer-status">
          <span class="chat-composer-status-dot" />
          <span>{{ hint }}</span>
        </div>
        <textarea
          ref="textarea"
          :value="modelValue"
          :maxlength="maxLength"
          :placeholder="placeholder"
          :disabled="!ready"
          rows="1"
          @input="onInput"
          @keydown="onKeydown"
          @focus="focused = true"
          @blur="focused = false"
          @compositionstart="composed = true"
          @compositionend="composed = false"
        />
        <div class="chat-composer-bar">
          <span class="chat-composer-keys"><kbd>Enter</kbd> 发送 · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行</span>
          <div class="chat-composer-actions">
            <span class="chat-composer-count" :class="{ 'is-near-limit': modelValue.length > maxLength * 0.9 }">
              {{ modelValue.length }} / {{ maxLength }}
            </span>
            <BaseButton v-if="running" variant="danger" size="sm" icon="square" @click="emit('stop')">
              停止生成
            </BaseButton>
            <BaseButton
              v-else
              variant="primary"
              size="sm"
              trailing-icon="arrow-right"
              :disabled="!modelValue.trim() || !ready"
              @click="trySend"
            >
              发送
            </BaseButton>
          </div>
        </div>
      </div>
      <p class="chat-composer-note">回答由 AI 生成，请对照引用来源核对</p>
    </div>
  </div>
</template>

<style scoped>
/* 工具条不参与输入框的边框与焦点态，只负责占位 */
.chat-composer-toolbar {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  padding: 0 0 var(--space-2);
  min-width: 0;
}
</style>
