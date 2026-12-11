<script setup>
/**
 * 知识检索 · 初始空状态（纯展示）。
 * 🔴 示例问题取自项目真实样本文档的主题（data/sample 下的 rag.md /
 *    vector-db-notes.txt / fastapi.md），只是「提问参考」，不承诺命中，
 *    也不伪造任何检索结果或统计数字。
 */
import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";

defineEmits(["pick"]);

const EXAMPLES = [
  "Milvus 的距离度量应该选哪个？",
  "RAG 的检索增强流程包含哪些步骤？",
  "FastAPI 的依赖注入是怎么工作的？",
];
</script>

<template>
  <section class="zs-empty" aria-labelledby="zs-empty-title">
    <div class="zs-empty-mark"><BrandLogo :size="34" decorative /></div>
    <div class="zs-empty-brand">知枢 <em>ZHISHU</em> · 企业知识检索</div>
    <h2 id="zs-empty-title">从一个问题开始</h2>
    <p class="zs-empty-desc">
      系统会在已建立索引的企业文档中做语义检索，返回命中的来源与相关度；
      也可以让模型基于这些来源生成带引用的回答。
    </p>

    <div class="zs-empty-label">试试这些提问</div>
    <div class="zs-empty-examples">
      <button
        v-for="(q, i) in EXAMPLES"
        :key="i"
        type="button"
        class="zs-example"
        @click="$emit('pick', q)"
      >
        <span class="zs-example-idx mono">{{ String(i + 1).padStart(2, "0") }}</span>
        <span class="zs-example-text">{{ q }}</span>
        <AppIcon name="arrow-right" :size="14" />
      </button>
    </div>

    <p class="zs-empty-note">示例仅作提问参考；能否命中取决于当前知识库中已建立索引的文档。</p>
  </section>
</template>

<style scoped>
.zs-empty {
  padding: var(--space-9) var(--space-6) var(--space-8);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  text-align: center;
}
.zs-empty-mark {
  width: 56px;
  height: 56px;
  display: grid;
  place-items: center;
  margin: 0 auto var(--space-4);
  border-radius: 16px;
  background: var(--brand-soft);
  border: 1px solid var(--brand-border);
  color: var(--brand);
}
.zs-empty-brand { font-size: var(--fs-12); font-weight: 650; color: var(--brand-ink); margin-bottom: var(--space-3); }
.zs-empty-brand em { font-style: normal; letter-spacing: 0.14em; font-size: var(--fs-11); color: var(--accent-strong); }
.zs-empty h2 { font-size: var(--fs-18); font-weight: 650; letter-spacing: -0.02em; }
.zs-empty-desc {
  max-width: 520px;
  margin: var(--space-2) auto 0;
  font-size: var(--fs-13);
  line-height: var(--lh-relaxed);
  color: var(--muted);
}
.zs-empty-label {
  margin: var(--space-7) 0 var(--space-3);
  font-size: var(--fs-11);
  font-weight: 650;
  letter-spacing: 0.08em;
  color: var(--faint);
  text-align: left;
}
.zs-empty-examples { display: grid; gap: var(--space-2); max-width: 560px; margin: 0 auto; text-align: left; }
.zs-example {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--text);
  font: inherit;
  font-size: var(--fs-13);
  cursor: pointer;
  text-align: left;
  transition: border-color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease);
}
.zs-example:hover { border-color: var(--brand-border); background: var(--brand-softer); }
.zs-example:hover > svg { color: var(--brand); }
.zs-example-idx { flex: 0 0 auto; font-size: var(--fs-11); color: var(--faint); }
.zs-example-text { flex: 1 1 auto; min-width: 0; }
.zs-example > svg { flex: 0 0 auto; color: var(--faint); }
.zs-example:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.zs-empty-note { margin-top: var(--space-4); font-size: var(--fs-11); line-height: var(--lh-base); color: var(--faint); }

@media (max-width: 700px) {
  .zs-empty { padding: var(--space-7) var(--space-4) var(--space-6); }
  .zs-empty-mark { width: 48px; height: 48px; border-radius: 14px; }
  .zs-empty h2 { font-size: var(--fs-16); }
  .zs-empty-label { margin-top: var(--space-6); }
}
</style>
