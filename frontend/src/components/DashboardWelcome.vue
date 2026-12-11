<script setup>
/**
 * Dashboard 品牌欢迎区（纯展示）。
 * 🔴 用户昵称来自真实认证态 currentUser；不展示任何统计数字或虚构数据。
 * 🔴 主 CTA 通过 emit 交给 DashboardView 走真实 router.push，组件内不自行导航。
 */
import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";

defineProps({
  username: { type: String, default: "" },
});

defineEmits(["start"]);
</script>

<template>
  <section class="db-welcome" aria-labelledby="db-welcome-title">
    <div class="db-welcome-main">
      <div class="db-welcome-brand">
        <span class="db-welcome-mark"><BrandLogo :size="30" decorative /></span>
        <span class="db-welcome-brand-text">
          <strong>知枢 <em>ZHISHU</em></strong>
          <span>企业知识与智能体工作台</span>
        </span>
      </div>

      <h1 id="db-welcome-title" class="db-welcome-title">让知识沉淀，让智能触手可及。</h1>
      <p class="db-welcome-desc">
        从企业知识检索到智能体任务执行，在一个工作空间内完成日常 AI 工作。
      </p>

      <div class="db-welcome-meta">
        <span class="db-welcome-user">
          <AppIcon name="user" :size="13" />
          {{ username ? `当前登录 · ${username}` : "未登录" }}
        </span>
        <span class="db-welcome-divider" aria-hidden="true" />
        <span class="db-welcome-slogan">让知识可检索，让智能体可执行。</span>
      </div>
    </div>

    <div class="db-welcome-cta">
      <button class="db-primary-action" type="button" @click="$emit('start')">
        <span class="db-primary-action-icon"><AppIcon name="arrow-right" :size="17" /></span>
        <span class="db-primary-action-text">
          <strong>开始提问</strong>
          <span>进入 Agent 智能工作台</span>
        </span>
        <AppIcon class="db-primary-action-arrow" name="chevron-right" :size="16" />
      </button>
      <p class="db-welcome-hint">基于真实知识库检索，回答附带可核对的引用来源。</p>
    </div>
  </section>
</template>

<style scoped>
.db-welcome {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-8);
  padding: var(--space-6) 0 var(--space-7);
  border-bottom: 1px solid var(--border);
  margin-bottom: var(--space-7);
}
.db-welcome-main { min-width: 0; }
.db-welcome-brand { display: flex; align-items: center; gap: var(--space-3); margin-bottom: var(--space-5); }
.db-welcome-mark {
  width: 38px;
  height: 38px;
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--brand-soft);
  border: 1px solid var(--brand-border);
  color: var(--brand);
}
.db-welcome-brand-text { display: flex; flex-direction: column; line-height: 1.35; }
.db-welcome-brand-text strong { font-size: var(--fs-14); font-weight: 650; color: var(--text-strong); }
.db-welcome-brand-text strong em {
  font-style: normal;
  font-size: var(--fs-11);
  letter-spacing: 0.14em;
  font-weight: 600;
  color: var(--accent-strong);
}
.db-welcome-brand-text > span { font-size: var(--fs-11); color: var(--faint); }
.db-welcome-title {
  margin: 0;
  font-size: var(--fs-28);
  font-weight: 650;
  letter-spacing: -0.025em;
  line-height: 1.3;
  color: var(--text-strong);
}
.db-welcome-desc {
  margin: var(--space-2) 0 0;
  max-width: 560px;
  font-size: var(--fs-13);
  line-height: var(--lh-relaxed);
  color: var(--muted);
}
.db-welcome-meta { display: flex; align-items: center; gap: var(--space-3); flex-wrap: wrap; margin-top: var(--space-4); }
.db-welcome-user {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-full);
  background: var(--surface);
  font-size: var(--fs-11);
  color: var(--muted);
}
.db-welcome-divider { width: 1px; height: 14px; background: var(--border); }
.db-welcome-slogan { font-size: var(--fs-11); color: var(--faint); }

.db-welcome-cta { flex: 0 0 260px; }
.db-primary-action {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  padding: var(--space-3);
  border: 1px solid var(--brand);
  border-radius: var(--radius-md);
  background: var(--brand);
  color: #fff;
  cursor: pointer;
  text-align: left;
  font: inherit;
  box-shadow: var(--brand-shadow-sm);
  transition: background var(--dur-fast) var(--ease), transform var(--dur-fast) var(--ease);
}
.db-primary-action:hover { background: var(--brand-hover); border-color: var(--brand-hover); }
.db-primary-action:active { transform: translateY(1px); }
.db-primary-action:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.db-primary-action-icon {
  width: 34px;
  height: 34px;
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.14);
}
.db-primary-action-text { display: flex; flex-direction: column; gap: 2px; flex: 1 1 auto; min-width: 0; }
.db-primary-action-text strong { font-size: var(--fs-14); font-weight: 650; }
.db-primary-action-text span { font-size: var(--fs-11); opacity: 0.82; }
.db-primary-action-arrow { flex: 0 0 auto; opacity: 0.7; }
.db-welcome-hint { margin: var(--space-2) 0 0; font-size: var(--fs-11); line-height: 1.5; color: var(--faint); }

@media (max-width: 1000px) {
  .db-welcome { gap: var(--space-5); }
  .db-welcome-cta { flex-basis: 218px; }
  .db-welcome-title { font-size: var(--fs-22); }
}
@media (max-width: 760px) {
  .db-welcome { flex-direction: column; align-items: flex-start; gap: var(--space-5); padding: var(--space-4) 0 var(--space-5); margin-bottom: var(--space-5); }
  .db-welcome-cta { flex: 1 1 auto; width: 100%; }
  .db-welcome-title { font-size: var(--fs-18); }
  .db-welcome-desc { font-size: var(--fs-12); }
  .db-welcome-divider { display: none; }
}
</style>
