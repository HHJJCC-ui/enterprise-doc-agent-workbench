<script setup>
/**
 * 文档管理 · 单条文档行（纯展示 + 事件转发，只消费后端真实字段）。
 *
 * 🔴 DocumentRead 只有 id / title / content / created_at / status / status_detail：
 *    · 没有 file_type / size / filename —— 类型标签只能由 title 扩展名「前端推断」，
 *      并在 title 中明确标注；不展示任何文件大小或占用统计。
 *    · created_at 是真实时间字段，直接格式化，不用当前时间冒充。
 * 🔴 状态为 pending / ready / failed / deleting（RAG-01 新增）；
 *    未知状态中性降级并回显原始值，绝不默认成功。
 *    「正在建立索引」是前端请求操作态，不是后端文档状态，单独标注。
 * 🔴 deleting 是**后端持久化状态**：不可检索、不可编辑、不可重新索引，
 *    只能继续删除（重试走同一个 DELETE 接口，后端幂等）。
 */
import { computed } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { EXT_LABEL, statusMetaOf } from "@/utils/documentMeta";
import { canEdit, canReindex, isDeletingDoc } from "@/utils/documentDeletion";
import { formatDateTime } from "@/utils/format";

const props = defineProps({
  doc: { type: Object, required: true },
  selected: { type: Boolean, default: false },
  reindexing: { type: Boolean, default: false }, // 全局是否有索引任务
  isReindexing: { type: Boolean, default: false }, // 本条正在索引
  deleting: { type: Boolean, default: false },
});

const emit = defineEmits(["select", "reindex", "edit", "delete"]);

/* EXT_LABEL 与后端 loaders.SUPPORTED_EXTENSIONS 保持一致（单一真源：utils/documentMeta.js） */
const rawExt = computed(() => {
  const name = String(props.doc.title || "");
  const dot = name.lastIndexOf(".");
  if (dot < 0 || dot === name.length - 1) return "";
  return name.slice(dot + 1).toLowerCase();
});
const typeKnown = computed(() => Boolean(EXT_LABEL[rawExt.value]));
const typeLabel = computed(() => {
  const ext = rawExt.value;
  if (!ext) return "";
  return EXT_LABEL[ext] || ext.toUpperCase();
});
const extTitle = computed(() => typeKnown.value
  ? `按文件名扩展名推断（前端）：.${rawExt.value}`
  : `按文件名扩展名推断（前端）：.${rawExt.value}；该类型不在上传白名单内`);
const iconName = computed(() => {
  if (!typeKnown.value) return "file";
  if (rawExt.value === "pdf") return "book";
  if (["md", "markdown", "txt", "html", "htm"].includes(rawExt.value)) return "file-text";
  return "file";
});

const statusMeta = computed(() => statusMetaOf(props.doc.status));
/** 后端持久化的删除中状态（刷新页面后依然成立）。 */
const serverDeleting = computed(() => isDeletingDoc(props.doc));
const reindexAllowed = computed(() => canReindex(props.doc));
const editAllowed = computed(() => canEdit(props.doc));
</script>

<template>
  <article
    class="di"
    :class="{ 'is-selected': selected, 'is-busy': isReindexing || deleting }"
    @click="emit('select', doc.id)"
  >
    <span class="di-icon"><AppIcon :name="iconName" :size="17" /></span>

    <div class="di-main">
      <div class="di-name-row">
        <strong class="di-name" :title="doc.title">{{ doc.title || "—" }}</strong>
        <span
          v-if="typeLabel"
          class="di-ext mono"
          :class="{ 'is-unknown': !typeKnown }"
          :title="extTitle"
        >{{ typeLabel }}</span>
      </div>
      <div class="di-sub">
        <span class="mono">#{{ doc.id }}</span>
        <i class="di-sep" aria-hidden="true" />
        <span>{{ formatDateTime(doc.created_at) }}</span>
        <template v-if="(doc.status === 'failed' || serverDeleting) && doc.status_detail">
          <i class="di-sep" aria-hidden="true" />
          <span class="di-fail" :title="doc.status_detail">{{ doc.status_detail }}</span>
        </template>
      </div>
    </div>

    <div class="di-side" @click.stop>
      <div class="di-badges">
        <StatusBadge
          :tone="statusMeta.tone"
          :label="statusMeta.text"
          dot
          :title="`后端状态值：${doc.status}`"
        />
        <span v-if="isReindexing" class="di-op"><i class="di-spin" />正在建立索引</span>
        <span v-else-if="deleting" class="di-op"><i class="di-spin" />正在删除</span>
        <span v-else-if="serverDeleting" class="di-op">删除中 · 可重试</span>
      </div>

      <div class="di-actions">
        <button
          class="di-act"
          type="button"
          :disabled="reindexing || deleting || !reindexAllowed"
          :title="reindexAllowed ? `重新索引 #${doc.id}` : `文档 #${doc.id} 正在删除中，不能重新索引`"
          @click="emit('reindex', doc)"
        >
          <AppIcon name="refresh" :size="14" />
          <span class="di-act-label">重新索引</span>
        </button>
        <button
          class="di-act is-icon"
          type="button"
          :disabled="deleting || !editAllowed"
          :title="editAllowed ? `编辑 #${doc.id}` : `文档 #${doc.id} 正在删除中，不能编辑`"
          aria-label="编辑文档"
          @click="emit('edit', doc)"
        >
          <AppIcon name="pencil" :size="14" />
        </button>
        <button
          class="di-act is-icon is-danger"
          type="button"
          :disabled="deleting"
          :title="serverDeleting ? `重试删除 #${doc.id}` : `删除 #${doc.id}`"
          :aria-label="serverDeleting ? '重试删除文档' : '删除文档'"
          @click="emit('delete', doc)"
        >
          <AppIcon name="trash" :size="14" />
        </button>
      </div>
    </div>
  </article>
</template>

<style scoped>
.di {
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr) auto;
  gap: var(--space-3);
  align-items: center;
  padding: var(--space-3) var(--space-5);
  border-bottom: 1px solid var(--border-subtle);
  background: var(--surface);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease);
}
.di:hover { background: var(--surface-2); }
.di.is-selected { background: var(--brand-softer); box-shadow: inset 3px 0 0 var(--accent); }
.di.is-busy { background: var(--brand-softer); }

.di-icon { display: grid; place-items: center; width: 30px; height: 30px; border-radius: var(--radius-sm); background: var(--surface-3); color: var(--brand); }
.di.is-selected .di-icon { background: var(--brand-soft); border: 1px solid var(--brand-border); }

.di-main { min-width: 0; }
.di-name-row { display: flex; align-items: center; gap: var(--space-2); min-width: 0; }
.di-name { min-width: 0; flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.di-ext { flex: 0 0 auto; padding: 2px 7px; border: 1px solid var(--border); border-radius: var(--radius-full); background: var(--surface-2); color: var(--muted); font-size: 10px; font-weight: 600; }
.di-ext.is-unknown { border-style: dashed; color: var(--faint); }
.di-sub { display: flex; align-items: center; gap: 7px; min-width: 0; margin-top: 4px; font-size: var(--fs-11); color: var(--faint); }
.di-sep { width: 3px; height: 3px; flex: 0 0 auto; border-radius: 50%; background: var(--gray-400); }
.di-fail { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--bad); }

.di-side { display: flex; align-items: center; gap: var(--space-3); justify-content: flex-end; min-width: 0; }
.di-badges { display: flex; align-items: center; gap: var(--space-2); flex: 0 0 auto; }
.di-op { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-11); color: var(--brand-ink); white-space: nowrap; }
.di-spin { width: 11px; height: 11px; border: 2px solid var(--brand-border); border-top-color: var(--brand); border-radius: 50%; animation: di-rotate 0.7s linear infinite; }
@keyframes di-rotate { to { transform: rotate(360deg); } }

.di-actions { display: flex; align-items: center; gap: 5px; flex: 0 0 auto; }
.di-act {
  display: inline-flex; align-items: center; justify-content: center; gap: 5px;
  min-height: 30px; padding: 0 9px;
  border: 1px solid var(--border); border-radius: var(--radius-xs);
  background: var(--surface); color: var(--muted);
  font: inherit; font-size: var(--fs-11); font-weight: 550; white-space: nowrap;
  cursor: pointer; transition: border-color var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease);
}
.di-act:hover:not(:disabled) { border-color: var(--brand-border); background: var(--brand-softer); color: var(--brand-ink); }
.di-act.is-icon { width: 30px; padding: 0; }
.di-act.is-danger:hover:not(:disabled) { border-color: var(--bad-border); background: var(--bad-soft); color: var(--bad); }
.di-act:disabled { opacity: 0.45; cursor: not-allowed; }
.di-act:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }

@media (max-width: 900px) {
  .di { grid-template-columns: 30px minmax(0, 1fr); gap: var(--space-2) var(--space-3); }
  .di-side { grid-column: 2 / -1; justify-content: space-between; flex-wrap: wrap; padding-top: var(--space-1); }
}
@media (max-width: 700px) {
  .di { padding: var(--space-3) var(--space-4); }
  .di-name { font-size: var(--fs-12); }
  .di-act { min-height: 40px; padding: 0 11px; }
  .di-act.is-icon { width: 40px; }
}
</style>
