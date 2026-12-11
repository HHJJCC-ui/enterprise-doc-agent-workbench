<script setup>
/**
 * Dashboard 核心功能入口（纯展示 + emit）。
 * 🔴 三个入口只对应 router 中真实存在的 name，由父组件执行 router.push。
 * 🔴 不展示任何统计数字；图标与能力语义对应，不使用通用 AI 星光。
 */
import AppIcon from "@/components/AppIcon.vue";

defineProps({
  disabled: { type: Boolean, default: false },
});

const emit = defineEmits(["go"]);

/** 主入口：Agent；次入口：知识检索 / 文档管理。name 必须与 router 一致。 */
const PRIMARY = {
  name: "agent",
  icon: "message",
  kicker: "核心工作区",
  title: "Agent 智能体",
  desc: "通过 Agent 与企业知识库交互，完成智能问答、工具调用与可溯源回答。",
  action: "进入 Agent 工作台",
};
const SECONDARY = [
  {
    name: "rag",
    icon: "search",
    title: "知识检索",
    desc: "检索企业文档内容，查看匹配结果与来源信息。",
    action: "开始检索",
  },
  {
    name: "documents",
    icon: "file-text",
    title: "文档管理",
    desc: "管理已接入的企业文档，查看处理状态与索引情况。",
    action: "管理文档",
  },
];
</script>

<template>
  <section class="db-actions" aria-label="核心功能入口">
    <div class="db-section-label">
      <h2>开始工作</h2>
      <span>选择一项能力进入对应工作区</span>
    </div>

    <div class="db-actions-grid">
      <button class="db-entry db-entry-primary" type="button" :disabled="disabled" @click="emit('go', PRIMARY.name)">
        <span class="db-entry-top">
          <span class="db-entry-icon"><AppIcon :name="PRIMARY.icon" :size="22" /></span>
          <span class="db-entry-kicker">{{ PRIMARY.kicker }}</span>
        </span>
        <span class="db-entry-title">{{ PRIMARY.title }}</span>
        <span class="db-entry-desc">{{ PRIMARY.desc }}</span>
        <span class="db-entry-action">
          <span>{{ PRIMARY.action }}</span>
          <AppIcon name="arrow-right" :size="16" />
        </span>
      </button>

      <div class="db-entry-stack">
        <button
          v-for="item in SECONDARY"
          :key="item.name"
          class="db-entry db-entry-secondary"
          type="button"
          :disabled="disabled"
          @click="emit('go', item.name)"
        >
          <span class="db-entry-icon"><AppIcon :name="item.icon" :size="18" /></span>
          <span class="db-entry-content">
            <strong class="db-entry-title">{{ item.title }}</strong>
            <span class="db-entry-desc">{{ item.desc }}</span>
            <span class="db-entry-action">
              <span>{{ item.action }}</span>
              <AppIcon name="arrow-right" :size="14" />
            </span>
          </span>
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.db-actions { margin-bottom: var(--space-8); }
.db-section-label { display: flex; align-items: baseline; gap: var(--space-3); margin-bottom: var(--space-4); }
.db-section-label h2 { margin: 0; font-size: var(--fs-15); font-weight: 650; color: var(--text-strong); }
.db-section-label span { font-size: var(--fs-11); color: var(--faint); }

.db-actions-grid { display: grid; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); gap: var(--space-4); }
.db-entry {
  display: flex;
  text-align: left;
  font: inherit;
  cursor: pointer;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  color: var(--text);
  transition: border-color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease), transform var(--dur-fast) var(--ease);
}
.db-entry:hover:not(:disabled) { border-color: var(--brand-border); background: var(--brand-softer); transform: translateY(-1px); }
.db-entry:active:not(:disabled) { transform: none; }
.db-entry:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.db-entry:disabled { opacity: 0.5; cursor: not-allowed; }

/* 主入口：更高视觉权重，深色品牌底 */
.db-entry-primary {
  flex-direction: column;
  gap: var(--space-3);
  min-height: 208px;
  padding: var(--space-5);
  border-color: var(--brand);
  background: var(--brand);
  color: #fff;
  box-shadow: var(--brand-shadow-sm);
}
.db-entry-primary:hover:not(:disabled) { background: var(--brand-hover); border-color: var(--brand-hover); }
.db-entry-top { display: flex; align-items: center; justify-content: space-between; }
.db-entry-icon {
  display: grid;
  place-items: center;
  flex: 0 0 auto;
  width: 40px;
  height: 40px;
  border-radius: var(--radius-sm);
  background: var(--brand-soft);
  color: var(--brand);
}
.db-entry-primary .db-entry-icon { width: 44px; height: 44px; background: rgba(255, 255, 255, 0.14); color: #fff; }
.db-entry-kicker {
  font-size: var(--fs-11);
  font-weight: 600;
  letter-spacing: 0.08em;
  opacity: 0.8;
}
.db-entry-title { display: block; font-size: var(--fs-16); font-weight: 650; color: var(--text-strong); }
.db-entry-primary .db-entry-title { font-size: var(--fs-18); color: #fff; }
.db-entry-desc { display: block; font-size: var(--fs-12); line-height: var(--lh-relaxed); color: var(--muted); }
.db-entry-primary .db-entry-desc { max-width: 420px; color: rgba(255, 255, 255, 0.82); }
.db-entry-action {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: auto;
  font-size: var(--fs-12);
  font-weight: 600;
  color: var(--brand-ink);
}
.db-entry-primary .db-entry-action { color: #fff; }
.db-entry:hover:not(:disabled) .db-entry-action { gap: 10px; }

.db-entry-stack { display: grid; grid-template-rows: 1fr 1fr; gap: var(--space-4); }
.db-entry-secondary { align-items: flex-start; gap: var(--space-3); padding: var(--space-4); }
.db-entry-secondary .db-entry-icon { width: 36px; height: 36px; }
.db-entry-content { display: flex; flex-direction: column; gap: 4px; min-width: 0; flex: 1 1 auto; }
.db-entry-secondary .db-entry-title { font-size: var(--fs-14); }
.db-entry-secondary .db-entry-desc { font-size: var(--fs-12); }
.db-entry-secondary .db-entry-action { margin-top: var(--space-2); font-size: var(--fs-11); }

@media (max-width: 1000px) {
  .db-actions-grid { grid-template-columns: 1fr; }
  .db-entry-primary { min-height: 0; }
  .db-entry-stack { grid-template-columns: 1fr 1fr; grid-template-rows: auto; }
  .db-entry-secondary { flex-direction: column; }
}
@media (max-width: 760px) {
  .db-actions { margin-bottom: var(--space-6); }
  .db-actions-grid { gap: var(--space-3); }
  .db-entry-primary { padding: var(--space-4); }
  .db-entry-stack { grid-template-columns: 1fr; gap: var(--space-3); }
  .db-entry-secondary { flex-direction: row; padding: var(--space-3); }
  .db-entry-secondary .db-entry-action { margin-top: var(--space-1); }
}
</style>
