<script setup>
/**
 * 文档管理 · 上传工作区（纯 UI + 事件转发，不含任何 API 调用）。
 *
 * 🔴 请求仍由 DocumentsView 调用 api.uploadDocument / api.reindexDocument 发起，
 *    FormData 字段名 file、认证方式与接口地址完全不变。
 * 🔴 当前客户端用 fetch + FormData，没有真实字节级进度事件：
 *    这里只展示「上传 → 建立索引」两个真实阶段 + 不确定指示器，
 *    绝不生成 50% / 80% / 100% 之类的伪造数值。
 * 🔴 失败时保留文件信息与真实错误，提供重试；不把失败文件显示成已入库。
 */
import { ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";

const props = defineProps({
  busy: { type: Boolean, default: false },
  stage: { type: Number, default: 0 }, // 0 空闲 / 1 上传中 / 2 建立索引中
  fileName: { type: String, default: "" },
  error: { type: String, default: "" },
  lastResult: { type: Object, default: null }, // 真实 DocumentRead 摘要
  accept: { type: String, required: true },
  maxMiB: { type: Number, default: 20 },
  supportedText: { type: String, default: "" },
});

const emit = defineEmits(["file", "reject", "dismiss-error", "dismiss-result"]);

const fileInput = ref(null);
const dragOver = ref(false);
const lastFile = ref(null);
let dragDepth = 0;

function pickFile() {
  if (props.busy || props.error) return; // 失败态先由用户选择「重试 / 清除」，不误弹文件框
  fileInput.value?.click();
}
defineExpose({ pickFile });

function validate(file) {
  const ext = `.${(file.name.split(".").pop() || "").toLowerCase()}`;
  const list = props.accept.split(",");
  if (!list.includes(ext)) {
    lastFile.value = null; // 被拒绝的文件不能作为「重试」目标
    emit("reject", `不支持的文件类型 ${ext}；仅支持 ${props.supportedText || list.join(" / ")}`);
    return;
  }
  if (file.size > props.maxMiB * 1024 * 1024) {
    lastFile.value = null;
    emit("reject", `文件 ${(file.size / 1024 / 1024).toFixed(1)} MiB 超过 ${props.maxMiB} MiB 上限`);
    return;
  }
  lastFile.value = file;
  emit("file", file);
}
function onFileChange(e) {
  const file = e.target.files?.[0];
  e.target.value = "";
  if (file && !props.busy) validate(file);
}
function onDragEnter(e) {
  e.preventDefault();
  if (props.busy) return;
  dragDepth += 1;
  dragOver.value = true;
}
function onDragLeave(e) {
  e.preventDefault();
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) dragOver.value = false;
}
function onDrop(e) {
  e.preventDefault();
  dragDepth = 0;
  dragOver.value = false;
  if (props.busy) return;
  const file = e.dataTransfer?.files?.[0];
  if (file) validate(file);
}
function retry() {
  if (lastFile.value && !props.busy) emit("file", lastFile.value);
}
</script>

<template>
  <section
    class="du"
    :class="{ 'is-dragging': dragOver, 'is-busy': busy, 'has-error': !!error && !busy }"
    aria-label="文档上传"
    @click="pickFile"
    @dragenter="onDragEnter"
    @dragover.prevent
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <input ref="fileInput" type="file" :accept="accept" class="hidden" aria-label="选择文件" @change="onFileChange" />

    <div class="du-icon"><AppIcon :name="busy ? 'loader' : error ? 'alert-circle' : 'upload'" :size="19" /></div>

    <div class="du-main">
      <template v-if="busy">
        <strong>{{ stage === 1 ? "正在上传文件…" : "文件已入库，正在建立索引…" }}</strong>
        <span class="du-file mono" :title="fileName">{{ fileName || "—" }}</span>
        <span class="du-note">
          {{ stage === 1 ? "正在解析并写入文档记录，此阶段没有真实字节进度" : "会真实调用 embedding 并写入向量库，可能需要数秒" }}
        </span>
      </template>

      <template v-else-if="error">
        <strong class="du-err-title">上传失败</strong>
        <span class="du-err" :title="error">{{ error }}</span>
        <span v-if="fileName" class="du-file mono" :title="fileName">文件：{{ fileName }}</span>
      </template>

      <template v-else>
        <strong>{{ dragOver ? "松开即可上传" : "拖放文件到这里，或点击选择" }}</strong>
        <span class="du-note">支持 {{ supportedText }} · 单文件 ≤ {{ maxMiB }} MiB · 上传后自动建立索引</span>
      </template>
    </div>

    <!-- 真实两阶段：只有阶段，没有百分比 -->
    <div v-if="busy" class="du-steps" aria-live="polite">
      <span class="du-step" :class="{ 'is-done': stage > 1, 'is-active': stage === 1 }">
        <AppIcon :name="stage > 1 ? 'check' : 'loader'" :size="12" /> 上传
      </span>
      <span class="du-line" :class="{ 'is-done': stage > 1 }" />
      <span class="du-step" :class="{ 'is-active': stage === 2 }">
        <AppIcon name="database" :size="12" /> 建立索引
      </span>
      <span class="du-indeterminate" aria-hidden="true"><i /></span>
    </div>

    <!-- 最近一次真实上传结果 -->
    <div v-else-if="lastResult && !error" class="du-result" @click.stop>
      <AppIcon name="check-circle" :size="14" />
      <!-- 只展示上传瞬间的真实事实（已入库 + id）；索引结果由下方真实 IngestResult 反馈条展示，
           避免把上传时的 pending 状态留成过时文案 -->
      <span class="du-result-text">
        <strong :title="lastResult.title">{{ lastResult.title }}</strong> 已入库 · #{{ lastResult.id }}
      </span>
      <button class="du-x" type="button" aria-label="关闭上传结果" @click="emit('dismiss-result')">
        <AppIcon name="x" :size="12" />
      </button>
    </div>

    <div class="du-actions" @click.stop>
      <template v-if="error && !busy">
        <BaseButton size="sm" variant="primary" icon="refresh" :disabled="!lastFile" @click="retry">重试</BaseButton>
        <BaseButton size="sm" icon="x" @click="emit('dismiss-error')">清除</BaseButton>
      </template>
      <BaseButton v-else-if="!busy" size="sm" icon="plus" @click="pickFile">选择文件</BaseButton>
    </div>
  </section>
</template>

<style scoped>
.du {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  flex-wrap: wrap;
  padding: var(--space-4) var(--space-5);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease), box-shadow var(--dur-fast) var(--ease);
}
.du:hover { border-color: var(--brand-border); }
.du.is-dragging { border-color: var(--brand); background: var(--brand-softer); box-shadow: var(--shadow-focus); }
.du.is-busy { border-color: var(--brand-border); background: var(--brand-softer); cursor: progress; }
.du.has-error { border-color: var(--bad-border); background: var(--bad-soft); }

.du-icon {
  width: 40px; height: 40px; flex: 0 0 auto;
  display: grid; place-items: center;
  border-radius: var(--radius-md);
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand);
}
.du.has-error .du-icon { background: var(--surface); border-color: var(--bad-border); color: var(--bad); }

.du-main { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1 1 260px; }
.du-main strong { font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.du-main .du-err-title { color: var(--bad); }
.du-note { font-size: var(--fs-12); line-height: 1.55; color: var(--faint); }
.du-file { font-size: var(--fs-11); color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.du-err { font-size: var(--fs-12); line-height: 1.55; color: var(--bad); word-break: break-word; }

.du-steps { display: flex; align-items: center; gap: var(--space-2); flex: 0 0 auto; position: relative; }
.du-step { display: inline-flex; align-items: center; gap: 4px; font-size: var(--fs-12); color: var(--faint); white-space: nowrap; }
.du-step.is-active { color: var(--brand-ink); font-weight: 600; }
.du-step.is-done { color: var(--ok); }
.du-line { width: 26px; height: 1px; background: var(--border-strong); flex: 0 0 auto; }
.du-line.is-done { background: var(--ok); }
/* 不确定指示器：只表示「正在进行」，不代表任何百分比 */
.du-indeterminate { position: absolute; left: 0; right: 0; bottom: -9px; height: 2px; border-radius: var(--radius-full); background: var(--brand-soft); overflow: hidden; }
.du-indeterminate i { display: block; width: 36%; height: 100%; border-radius: inherit; background: var(--accent); animation: du-slide 1.25s var(--ease) infinite; }
@keyframes du-slide { 0% { transform: translateX(-110%); } 100% { transform: translateX(290%); } }

.du-result {
  display: flex; align-items: center; gap: var(--space-2);
  min-width: 0; flex: 1 1 300px;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--ok-border); border-radius: var(--radius-sm);
  background: var(--ok-soft); color: var(--ok); font-size: var(--fs-12);
}
.du-result-text { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.du-result-text strong { font-weight: 650; }
.du-x { flex: 0 0 auto; display: grid; place-items: center; width: 20px; height: 20px; border: none; border-radius: var(--radius-xs); background: transparent; color: var(--ok); cursor: pointer; }
.du-x:hover { background: var(--surface); }

.du-actions { display: flex; align-items: center; gap: var(--space-2); flex: 0 0 auto; }

@media (max-width: 760px) {
  .du { padding: var(--space-4); gap: var(--space-3); }
  .du-main { flex-basis: 100%; }
  .du-steps { flex-basis: 100%; margin-bottom: var(--space-2); }
  .du-result { flex-basis: 100%; }
  .du-actions { width: 100%; }
  .du-actions :deep(.btn) { flex: 1 1 auto; min-height: 40px; }
}
</style>
