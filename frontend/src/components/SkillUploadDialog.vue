<script setup>
/**
 * 上传 SKILL.md 对话框。
 *
 * 🔴 前端只做"选文件 + 基础限制"，解析与校验全部在后端：
 *    上传成功 ≠ Skill 可用，后端回读通过才会出现在列表里。
 * 🔴 不允许在这里编辑 Markdown 内容，也不执行任何内容。
 */
import { computed, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";

const props = defineProps({
  submitting: { type: Boolean, default: false },
  error: { type: String, default: "" },
});

const emit = defineEmits(["close", "submit"]);

const MAX_BYTES = 256 * 1024;
const file = ref(null);
const localError = ref("");
const dragging = ref(false);

const fileInfo = computed(() => {
  if (!file.value) return "";
  return `${file.value.name} · ${formatSize(file.value.size)}`;
});

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function pick(next) {
  localError.value = "";
  if (!next) return;
  if (next.name.toLowerCase() !== "skill.md") {
    localError.value = `文件名必须是 SKILL.md（当前：${next.name}）`;
    return;
  }
  if (next.size === 0) {
    localError.value = "文件是空的";
    return;
  }
  if (next.size > MAX_BYTES) {
    localError.value = `文件超过 ${formatSize(MAX_BYTES)} 上限`;
    return;
  }
  file.value = next;
}

function onFileChange(event) {
  pick(event.target.files && event.target.files[0]);
  event.target.value = "";
}

function onDrop(event) {
  dragging.value = false;
  pick(event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0]);
}

function submit() {
  if (!file.value) {
    localError.value = "请选择 SKILL.md 文件";
    return;
  }
  if (props.submitting) return;
  emit("submit", file.value);
}
</script>

<template>
  <BaseDialog title="添加 Skill" icon="upload" @close="emit('close')">
    <div class="upload">
      <div
        class="dropzone"
        :class="{ 'is-dragging': dragging }"
        @dragover.prevent="dragging = true"
        @dragleave.prevent="dragging = false"
        @drop.prevent="onDrop"
      >
        <AppIcon name="upload" :size="22" />
        <strong>选择或拖入 SKILL.md</strong>
        <span class="faint">仅支持单个 SKILL.md，最大 256 KB</span>
        <label class="pick">
          <input type="file" accept=".md,text/markdown" @change="onFileChange" />
          <span>浏览文件</span>
        </label>
      </div>

      <div v-if="file" class="picked">
        <AppIcon name="file-text" :size="14" />
        <span class="mono">{{ fileInfo }}</span>
        <button type="button" class="clear" aria-label="移除文件" @click="file = null">
          <AppIcon name="x" :size="14" />
        </button>
      </div>

      <div class="sample">
        <div class="section-label">必需的 frontmatter</div>
        <pre class="code">---
name: my-skill          # 必须与目录名一致，小写字母/数字/-/_
description: 一句话说明
scenarios:
  - 适用场景一
---

正文写工作步骤与约束。</pre>
        <p class="hint">
          name 只能小写字母、数字、下划线和连字符；重名不会覆盖已有 Skill。
        </p>
      </div>

      <p v-if="localError || error" class="form-error">{{ localError || error }}</p>
    </div>

    <template #footer>
      <span class="grow" />
      <BaseButton :disabled="submitting" @click="emit('close')">取消</BaseButton>
      <BaseButton variant="primary" icon="upload" :loading="submitting" @click="submit">
        上传并校验
      </BaseButton>
    </template>
  </BaseDialog>
</template>

<style scoped>
.upload { display: grid; gap: var(--space-4); }
.dropzone {
  display: grid; place-items: center; gap: 6px;
  padding: var(--space-5);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--surface-2);
  color: var(--muted);
  text-align: center;
}
.dropzone.is-dragging { border-color: var(--brand); background: var(--brand-softer); }
.dropzone strong { font-size: var(--fs-13); color: var(--text-strong); }
.dropzone .faint { font-size: var(--fs-11); }
.pick { position: relative; margin-top: 6px; }
.pick input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.pick span {
  display: inline-block;
  padding: 5px 14px;
  font-size: var(--fs-12);
  border: 1px solid var(--border);
  background: var(--surface);
  border-radius: var(--radius-full);
  color: var(--text);
}
.picked {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 10px;
  font-size: var(--fs-12);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
}
.picked .mono { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.clear { border: 0; background: transparent; color: var(--faint); cursor: pointer; padding: 2px; }
.sample { display: grid; gap: 6px; }
.sample pre { margin: 0; font-size: var(--fs-11); line-height: 1.55; white-space: pre-wrap; }
.hint { margin: 0; font-size: var(--fs-11); color: var(--faint); }
.form-error {
  margin: 0; padding: 8px 10px;
  font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.grow { flex: 1; }
</style>
