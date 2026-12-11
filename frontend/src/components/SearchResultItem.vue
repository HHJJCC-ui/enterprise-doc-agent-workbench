<script setup>
/**
 * 知识检索 · 单条命中来源（纯展示，只消费后端真实字段）。
 *
 * 🔴 SourceItem 没有任何正文 / 摘要 / preview 字段（见 backend/app/schemas/rag.py），
 *    因此这里只展示真实元数据与分数，绝不生成看似真实的摘要。
 * 🔴 score / bm25_score / rerank_score / page / h1~h3 都可能为 null 或空串：
 *    先判空再转数值，空值统一显示「—」，不显示 0.0000 / NaN / Infinity。
 * 🔴 三类分量纲不同，分开列出、不同名展示，不做混算、不做阈值推断、不重排。
 */
import { computed } from "vue";

import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  source: { type: Object, required: true },
  index: { type: Number, required: true },
});

const s = computed(() => props.source || {});

function finite(v) {
  if (v === null || v === undefined || v === "" || typeof v === "boolean") return false;
  return Number.isFinite(Number(v));
}
function fmt(v) {
  return finite(v) ? Number(v).toFixed(4) : "—";
}

const fileName = computed(() => {
  const v = s.value.filename;
  return typeof v === "string" && v.trim() ? v : "";
});
const filePath = computed(() => {
  const v = s.value.source;
  return typeof v === "string" && v.trim() ? v : "";
});
const fileType = computed(() => {
  const v = s.value.file_type;
  return typeof v === "string" && v.trim() ? v : "";
});
const fileIcon = computed(() => {
  const t = fileType.value.toLowerCase();
  if (t === "pdf") return "book";
  if (t === "markdown" || t === "text") return "file-text";
  return "file";
});
const pageLabel = computed(() => {
  const p = s.value.page;
  return Number.isInteger(p) && p >= 0 ? `第 ${p + 1} 页` : "";
});
/** 缺失的层级直接跳过，不显示空标签；顺序保持后端给的 h1 → h2 → h3。 */
const chapterParts = computed(() =>
  ["h1", "h2", "h3"]
    .map((k) => (typeof s.value[k] === "string" ? s.value[k].trim() : ""))
    .filter(Boolean)
);

/** 主指标只取一种，且与后端排序依据一致：有重排分用重排分，否则用召回分。 */
const primary = computed(() => {
  if (finite(s.value.rerank_score)) {
    return { label: "重排相关度", value: s.value.rerank_score, kind: "rerank" };
  }
  if (finite(s.value.score)) {
    return { label: "召回相似度", value: s.value.score, kind: "vector" };
  }
  return { label: "无相关度分数", value: null, kind: "none" };
});
const barWidth = computed(() => {
  if (primary.value.kind === "none") return "0%";
  return `${Math.max(0, Math.min(1, Number(primary.value.value))) * 100}%`;
});
</script>

<template>
  <article class="zs-item">
    <div class="zs-item-rail">
      <span class="zs-rank mono">{{ String(index + 1).padStart(2, "0") }}</span>
    </div>

    <div class="zs-item-body">
      <!-- 第一层：文档名称与真实文件类型 / 页码 -->
      <div class="zs-item-head">
        <span class="zs-file-icon"><AppIcon :name="fileIcon" :size="15" /></span>
        <h3 class="zs-file-name" :title="fileName">{{ fileName || "—" }}</h3>
        <span v-if="fileType" class="zs-tag mono">{{ fileType }}</span>
        <span v-if="pageLabel" class="zs-tag">{{ pageLabel }}</span>
      </div>

      <!-- 第二层：标题层级（后端真实 h1/h2/h3，缺失跳过） -->
      <div v-if="chapterParts.length" class="zs-chapter">
        <span class="zs-meta-label">章节</span>
        <span v-for="(part, i) in chapterParts" :key="i" class="zs-chapter-seg">
          <AppIcon v-if="i" name="chevron-right" :size="11" />
          {{ part }}
        </span>
      </div>

      <!-- 第三层：来源定位（完整值可展开查看，不做无法工作的跳转） -->
      <details class="zs-loc">
        <summary>
          <span class="zs-meta-label">来源</span>
          <span class="zs-loc-path mono" :title="filePath">{{ filePath || "—" }}</span>
          <AppIcon class="zs-loc-caret" name="chevron-down" :size="12" />
        </summary>
        <div class="zs-loc-detail">
          <div class="zs-loc-row"><span>文件名</span><span class="mono">{{ fileName || "—" }}</span></div>
          <div class="zs-loc-row"><span>完整路径</span><span class="mono">{{ filePath || "—" }}</span></div>
          <div v-if="pageLabel" class="zs-loc-row">
            <span>页码</span><span class="mono">{{ pageLabel }} · 后端 0-based 值 {{ s.page }}</span>
          </div>
        </div>
      </details>
    </div>

    <!-- 第四层：相关度（主指标 + 技术详情折叠） -->
    <div class="zs-item-score">
      <div class="zs-score-label">{{ primary.label }}</div>
      <div class="zs-score-value mono" :class="{ 'is-missing': primary.kind === 'none' }">
        {{ fmt(primary.value) }}
      </div>
      <div v-if="primary.kind !== 'none'" class="zs-score-track" aria-hidden="true">
        <i :style="{ width: barWidth }" />
      </div>

      <details class="zs-score-more">
        <summary>相关度详情</summary>
        <div class="zs-score-grid">
          <div class="zs-score-row"><span>向量召回相似度</span><b class="mono">{{ fmt(s.score) }}</b></div>
          <div class="zs-score-row"><span>重排序相关性</span><b class="mono">{{ fmt(s.rerank_score) }}</b></div>
          <div class="zs-score-row"><span>BM25 关键词分</span><b class="mono">{{ fmt(s.bm25_score) }}</b></div>
        </div>
        <p>三类分量纲不同，不可互相比较；「—」表示该路未命中或未启用，不是 0 分。</p>
      </details>
    </div>
  </article>
</template>

<style scoped>
.zs-item {
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr) 160px;
  gap: var(--space-4);
  padding: var(--space-4) var(--space-5);
  border-bottom: 1px solid var(--border-subtle);
  transition: background var(--dur-fast) var(--ease);
}
.zs-item:hover { background: var(--brand-softer); }
.zs-item-rail { padding-top: 2px; }
.zs-rank {
  display: inline-grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: var(--radius-xs);
  background: var(--surface-3);
  color: var(--muted);
  font-size: var(--fs-11);
  font-weight: 650;
}
.zs-item-body { min-width: 0; }

.zs-item-head { display: flex; align-items: center; gap: var(--space-2); flex-wrap: wrap; min-width: 0; }
.zs-file-icon { display: grid; place-items: center; flex: 0 0 auto; color: var(--brand); }
.zs-file-name {
  min-width: 0;
  flex: 0 1 auto;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-14);
  font-weight: 650;
  color: var(--text-strong);
}
.zs-tag {
  flex: 0 0 auto;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius-full);
  background: var(--surface-2);
  color: var(--muted);
  font-size: var(--fs-11);
  font-weight: 550;
  white-space: nowrap;
}
.zs-tag.mono { font-weight: 500; }

.zs-meta-label { flex: 0 0 auto; font-size: var(--fs-11); color: var(--faint); }
.zs-chapter { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; margin-top: var(--space-2); min-width: 0; }
.zs-chapter-seg { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-12); color: var(--muted); }
.zs-chapter-seg svg { color: var(--gray-400); }

.zs-loc { margin-top: var(--space-2); min-width: 0; }
.zs-loc summary {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  cursor: pointer;
  list-style: none;
  font-size: var(--fs-11);
  color: var(--muted);
}
.zs-loc summary::-webkit-details-marker { display: none; }
.zs-loc-path {
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--faint);
}
.zs-loc-caret { flex: 0 0 auto; color: var(--faint); transition: transform var(--dur-base) var(--ease); }
.zs-loc[open] .zs-loc-caret { transform: rotate(180deg); }
.zs-loc summary:hover .zs-loc-path, .zs-loc summary:hover .zs-loc-caret { color: var(--brand); }
.zs-loc-detail {
  display: grid;
  gap: 6px;
  margin-top: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
}
.zs-loc-row { display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: var(--space-2); font-size: var(--fs-11); }
.zs-loc-row > span:first-child { color: var(--faint); }
.zs-loc-row > span:last-child { color: var(--muted); word-break: break-all; }

.zs-item-score { min-width: 0; align-self: start; }
.zs-score-label { font-size: var(--fs-11); color: var(--faint); }
.zs-score-value { margin-top: 2px; font-size: var(--fs-15); font-weight: 650; color: var(--brand-ink); }
.zs-score-value.is-missing { color: var(--faint); font-weight: 500; }
.zs-score-track {
  height: 4px;
  margin-top: var(--space-2);
  border-radius: var(--radius-full);
  background: var(--surface-3);
  overflow: hidden;
}
.zs-score-track i { display: block; height: 100%; border-radius: inherit; background: var(--accent); }
.zs-score-more { margin-top: var(--space-2); }
.zs-score-more summary { cursor: pointer; list-style: none; font-size: var(--fs-11); color: var(--muted); }
.zs-score-more summary::-webkit-details-marker { display: none; }
.zs-score-more summary:hover { color: var(--brand); }
.zs-score-grid { display: grid; gap: 6px; margin-top: var(--space-2); }
.zs-score-row { display: flex; align-items: baseline; justify-content: space-between; gap: var(--space-2); font-size: var(--fs-11); }
.zs-score-row > span { color: var(--faint); min-width: 0; }
.zs-score-row > b { color: var(--text); font-weight: 600; flex: 0 0 auto; }
.zs-score-more p { margin-top: var(--space-2); font-size: var(--fs-11); line-height: 1.6; color: var(--faint); }

@media (max-width: 900px) {
  .zs-item { grid-template-columns: 26px minmax(0, 1fr); gap: var(--space-3); }
  .zs-item-score {
    grid-column: 2 / -1;
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: var(--space-2) var(--space-3);
    padding-top: var(--space-2);
    border-top: 1px dashed var(--border-subtle);
  }
  .zs-score-value { margin-top: 0; }
  .zs-score-track { grid-column: 1 / -1; margin-top: 0; max-width: 220px; }
  .zs-score-more { grid-column: 1 / -1; margin-top: 0; }
}
@media (max-width: 700px) {
  .zs-item { padding: var(--space-3) var(--space-4); }
  .zs-file-name { font-size: var(--fs-13); }
  .zs-loc-row { grid-template-columns: 60px minmax(0, 1fr); }
}
</style>
