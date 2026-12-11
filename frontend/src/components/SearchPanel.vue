<script setup>
/**
 * 知识检索 · 检索台（纯展示 + 事件转发，不含任何请求逻辑）。
 *
 * 🔴 请求仍由 RagView 调用 api.search / api.ragChat 发起，请求体 {question, k} 不变。
 * 🔴 原页面 textarea 的 Enter = 换行；这里只新增 Ctrl/⌘ + Enter 触发「只检索」，
 *    不改变任何原有键盘行为，也不新增后端不支持的参数（只有 k）。
 * 🔴 statusText / statusTone 由父组件依据真实请求状态计算，本组件不推断结果。
 */
import { computed, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";

const props = defineProps({
  question: { type: String, default: "" },
  k: { type: [Number, String], default: 5 },
  running: { type: Boolean, default: false },
  mode: { type: String, default: "" },
  maxQ: { type: Number, default: 500 },
  statusText: { type: String, default: "" },
  statusTone: { type: String, default: "" }, // '' | busy | ok | warn | bad
});

const emit = defineEmits(["update:question", "update:k", "search", "cancel"]);

const focused = ref(false);
const qProxy = computed({ get: () => props.question, set: (v) => emit("update:question", v) });
const kProxy = computed({ get: () => props.k, set: (v) => emit("update:k", v) });
const count = computed(() => String(props.question || "").trim().length);

function onKeydown(e) {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    if (!props.running) emit("search", "search");
  }
}
function fire(mode) {
  if (!props.running) emit("search", mode);
}
</script>

<template>
  <section class="zs-panel" :class="{ 'is-focused': focused, 'is-busy': running }" aria-label="知识检索检索台">
    <div class="zs-panel-top">
      <span class="zs-panel-title"><AppIcon name="search" :size="15" /> 检索问题</span>
      <span class="zs-panel-kbd"><kbd>Ctrl</kbd> + <kbd>Enter</kbd> 快速检索</span>
    </div>

    <div class="zs-panel-box">
      <textarea
        id="rag-q"
        v-model="qProxy"
        :maxlength="maxQ"
        :disabled="running"
        rows="3"
        placeholder="例如：Milvus 的距离度量应该选哪个？"
        aria-label="检索问题"
        @focus="focused = true"
        @blur="focused = false"
        @keydown="onKeydown"
      />
    </div>

    <div class="zs-panel-bar">
      <div class="zs-panel-count" :class="{ 'is-near': count > maxQ * 0.9 }">
        <span class="mono">{{ count }}</span> / {{ maxQ }}
      </div>

      <div class="zs-param">
        <label for="rag-k">返回条数 <span class="mono">k</span></label>
        <input
          id="rag-k"
          v-model.number="kProxy"
          type="number"
          min="1"
          max="10"
          :disabled="running"
          aria-describedby="zs-k-note"
        />
        <span id="zs-k-note" class="zs-param-note">1–10 条 · 默认 5</span>
      </div>

      <div class="zs-panel-actions">
        <BaseButton variant="primary" icon="search" :disabled="running" @click="fire('search')">
          {{ running && mode === "search" ? "检索中…" : "只检索" }}
        </BaseButton>
        <BaseButton icon="sparkles" :disabled="running" @click="fire('rag')">
          {{ running && mode === "rag" ? "生成中…" : "检索 + 生成回答" }}
        </BaseButton>
        <BaseButton v-if="running" variant="danger" icon="square" @click="emit('cancel')">取消</BaseButton>
      </div>
    </div>

    <div class="zs-panel-foot">
      <div class="zs-status" :class="statusTone ? `is-${statusTone}` : ''" role="status">
        <span class="zs-status-dot" />
        <span>{{ statusText }}</span>
      </div>
      <p class="zs-panel-note">
        「只检索」只做 embedding 与重排序、不调用大模型；「检索 + 生成」会真实调用 LLM 并附来源。
      </p>
    </div>
  </section>
</template>

<style scoped>
.zs-panel {
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-sm);
  transition: border-color var(--dur-fast) var(--ease), box-shadow var(--dur-fast) var(--ease);
}
.zs-panel.is-focused { border-color: var(--brand); box-shadow: var(--shadow-focus); }
.zs-panel.is-busy { border-color: var(--brand-border); }

.zs-panel-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-5) 0;
}
.zs-panel-title {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: var(--fs-12);
  font-weight: 650;
  color: var(--brand-ink);
}
.zs-panel-kbd { font-size: var(--fs-11); color: var(--faint); white-space: nowrap; }
.zs-panel-kbd kbd {
  font-family: var(--font-sans);
  font-size: 10px;
  padding: 1px 5px;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--surface-2);
  color: var(--muted);
}

.zs-panel-box { padding: var(--space-2) var(--space-5) 0; }
.zs-panel-box textarea {
  display: block;
  width: 100%;
  min-height: 92px;
  max-height: 240px;
  resize: vertical;
  border: none;
  outline: none;
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: var(--fs-15);
  line-height: var(--lh-relaxed);
  padding: var(--space-2) 0;
}
.zs-panel-box textarea::placeholder { color: var(--faint); }
.zs-panel-box textarea:disabled { color: var(--faint); cursor: not-allowed; }

.zs-panel-bar {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  flex-wrap: wrap;
  padding: var(--space-2) var(--space-5) var(--space-4);
}
.zs-panel-count { font-size: var(--fs-11); color: var(--faint); flex: 0 0 auto; }
.zs-panel-count.is-near { color: var(--warn); }

.zs-param { display: flex; align-items: center; gap: var(--space-2); flex: 0 0 auto; }
.zs-param label { font-size: var(--fs-12); font-weight: 600; color: var(--gray-700); white-space: nowrap; }
.zs-param label .mono { font-weight: 500; color: var(--faint); }
.zs-param input {
  width: 62px;
  padding: 5px 8px;
  font: inherit;
  font-size: var(--fs-13);
  color: var(--text);
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-xs);
  outline: none;
  box-shadow: var(--shadow-xs);
}
.zs-param input:focus { border-color: var(--brand); box-shadow: var(--shadow-focus); }
.zs-param input:disabled { background: var(--surface-3); color: var(--faint); cursor: not-allowed; }
.zs-param-note { font-size: var(--fs-11); color: var(--faint); white-space: nowrap; }

.zs-panel-actions { display: flex; align-items: center; gap: var(--space-2); flex-wrap: wrap; margin-left: auto; }

.zs-panel-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
  flex-wrap: wrap;
  padding: var(--space-3) var(--space-5);
  border-top: 1px solid var(--border-subtle);
  background: var(--surface-2);
  border-radius: 0 0 var(--radius-lg) var(--radius-lg);
}
.zs-status { display: inline-flex; align-items: center; gap: 7px; font-size: var(--fs-12); font-weight: 550; color: var(--muted); }
.zs-status-dot { width: 7px; height: 7px; flex: 0 0 auto; border-radius: 50%; background: var(--gray-400); }
.zs-status.is-busy { color: var(--brand-ink); }
.zs-status.is-busy .zs-status-dot { background: var(--accent); animation: pulse-soft 1.2s var(--ease) infinite; }
.zs-status.is-ok { color: var(--ok); }
.zs-status.is-ok .zs-status-dot { background: var(--ok); }
.zs-status.is-warn { color: var(--warn); }
.zs-status.is-warn .zs-status-dot { background: var(--warn); }
.zs-status.is-bad { color: var(--bad); }
.zs-status.is-bad .zs-status-dot { background: var(--bad); }
.zs-panel-note { font-size: var(--fs-11); line-height: var(--lh-base); color: var(--faint); }

@media (max-width: 760px) {
  .zs-panel-top { padding: var(--space-3) var(--space-4) 0; }
  .zs-panel-kbd { display: none; }
  .zs-panel-box { padding: var(--space-2) var(--space-4) 0; }
  .zs-panel-box textarea { font-size: 16px; min-height: 84px; }
  .zs-panel-bar { padding: var(--space-2) var(--space-4) var(--space-3); gap: var(--space-3); }
  .zs-panel-actions { margin-left: 0; width: 100%; }
  .zs-panel-actions > :deep(.btn) { flex: 1 1 140px; min-height: 40px; }
  .zs-panel-foot { padding: var(--space-3) var(--space-4); }
  .zs-panel-note { width: 100%; }
}
@media (max-width: 420px) {
  .zs-param-note { display: none; }
}
</style>
