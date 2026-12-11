<script setup>
/**
 * 统一输入：label / hint / error / disabled 四态齐全。
 * 支持 v-model、textarea、回车事件；不改写输入值语义（number 由调用方处理）。
 */
import { computed } from "vue";
import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  modelValue: { type: [String, Number], default: "" },
  label: { type: String, default: "" },
  type: { type: String, default: "text" },
  placeholder: { type: String, default: "" },
  hint: { type: String, default: "" },
  error: { type: String, default: "" },
  disabled: { type: Boolean, default: false },
  maxlength: { type: [Number, String], default: undefined },
  autocomplete: { type: String, default: undefined },
  id: { type: String, default: undefined },
  rows: { type: Number, default: 0 }, // >0 时渲染 textarea
  icon: { type: String, default: "" },
});

const emit = defineEmits(["update:modelValue", "enter", "blur"]);
const isTextarea = computed(() => props.rows > 0);
const fieldId = computed(() => props.id || undefined);

function onInput(e) {
  emit("update:modelValue", e.target.value);
}
</script>

<template>
  <div class="field" :class="{ 'has-error': !!error }">
    <label v-if="label" :for="fieldId">{{ label }}</label>
    <div v-if="icon" class="search-field">
      <span class="search-icon"><AppIcon :name="icon" :size="15" /></span>
      <input
        :id="fieldId"
        :type="type"
        :value="modelValue"
        :placeholder="placeholder"
        :disabled="disabled"
        :maxlength="maxlength"
        :autocomplete="autocomplete"
        @input="onInput"
        @keydown.enter="emit('enter', $event)"
        @blur="emit('blur', $event)"
      />
    </div>
    <textarea
      v-else-if="isTextarea"
      :id="fieldId"
      :rows="rows"
      :value="modelValue"
      :placeholder="placeholder"
      :disabled="disabled"
      :maxlength="maxlength"
      :autocomplete="autocomplete"
      @input="onInput"
      @blur="emit('blur', $event)"
    />
    <input
      v-else
      :id="fieldId"
      :type="type"
      :value="modelValue"
      :placeholder="placeholder"
      :disabled="disabled"
      :maxlength="maxlength"
      :autocomplete="autocomplete"
      @input="onInput"
      @keydown.enter="emit('enter', $event)"
      @blur="emit('blur', $event)"
    />
    <div v-if="error" class="err">{{ error }}</div>
    <div v-else-if="hint" class="hint-text">{{ hint }}</div>
  </div>
</template>
