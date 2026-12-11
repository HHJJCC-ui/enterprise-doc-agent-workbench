<script setup>
/**
 * 登录页 · 品牌区（纯展示）。
 *
 * 知识节点视觉母题来自 BrandLogo 的「四角节点 + 中央枢纽」：
 * 用低透明度 Logo 水印与克制的排版呼应品牌，不使用紫渐变、星光、
 * 机器人头像、霓虹光效或动态粒子等通用 AI 登录模板元素。
 *
 * 🔴 品牌信息只出现一次（顶部品牌行 + 署名），不重复堆叠；
 *    移动端收缩为顶部品牌横幅（标语保留），品牌信息不整体消失。
 */
import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";
</script>

<template>
  <aside class="lvb">
    <span class="lvb-watermark" aria-hidden="true"><BrandLogo :size="380" decorative /></span>

    <div class="lvb-brand">
      <span class="lvb-mark"><BrandLogo :size="36" decorative /></span>
      <span class="lvb-name">
        <strong>知枢 <em>ZHISHU</em></strong>
        <span>企业知识与智能体工作台</span>
      </span>
    </div>

    <div class="lvb-main">
      <h1 class="lvb-title">让知识可检索，<br />让智能体可执行。</h1>
      <p class="lvb-desc">
        上传文档、建立索引，用 Agent 对话的方式检索知识。
        每一次回答都可溯源到真实的文档片段。
      </p>
      <ul class="lvb-features">
        <li><span class="lvb-feature-icon"><AppIcon name="database" :size="14" /></span><span>文档解析、切块与向量索引，状态全程可见</span></li>
        <li><span class="lvb-feature-icon"><AppIcon name="sparkles" :size="14" /></span><span>Agent 自主检索与工具调用，过程实时呈现</span></li>
        <li><span class="lvb-feature-icon"><AppIcon name="book" :size="14" /></span><span>回答附带引用来源，便于核对与追溯</span></li>
      </ul>
    </div>

    <p class="lvb-foot">© 知枢 ZHISHU · 让知识可检索，让智能体可执行</p>
  </aside>
</template>

<style scoped>
.lvb {
  position: relative;
  overflow: hidden;
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: var(--space-8);
  padding: var(--space-9) var(--space-10);
  background: var(--brand-softer);
  border-right: 1px solid var(--border);
}
/* 品牌母题水印：静态、低透明度、不参与交互 */
.lvb-watermark {
  position: absolute;
  right: -80px;
  bottom: -100px;
  line-height: 0;
  color: var(--brand);
  opacity: 0.06;
  pointer-events: none;
}

.lvb-brand { display: flex; align-items: center; gap: var(--space-3); position: relative; z-index: 1; }
.lvb-mark {
  width: 44px; height: 44px; flex: 0 0 auto;
  display: grid; place-items: center;
  border-radius: 12px;
  background: var(--surface); border: 1px solid var(--brand-border); color: var(--brand);
}
.lvb-name { display: flex; flex-direction: column; gap: 3px; min-width: 0; line-height: 1.3; }
.lvb-name strong { font-size: var(--fs-15); font-weight: 650; color: var(--text-strong); white-space: nowrap; }
.lvb-name em { font-style: normal; font-size: var(--fs-11); font-weight: 600; letter-spacing: 0.14em; color: var(--accent-strong); }
.lvb-name span { font-size: var(--fs-12); color: var(--muted); white-space: nowrap; }

.lvb-main { position: relative; z-index: 1; max-width: 460px; }
.lvb-title {
  font-size: var(--fs-28);
  line-height: 1.3;
  letter-spacing: -0.025em;
  font-weight: 650;
  color: var(--text-strong);
}
.lvb-desc {
  margin-top: var(--space-4);
  font-size: var(--fs-13);
  line-height: var(--lh-relaxed);
  color: var(--muted);
  max-width: 420px;
}
.lvb-features { margin: var(--space-6) 0 0; padding: 0; list-style: none; display: grid; gap: var(--space-3); }
.lvb-features li {
  display: flex; align-items: flex-start; gap: var(--space-3);
  padding: var(--space-3);
  border: 1px solid var(--border); border-radius: var(--radius-sm);
  background: var(--surface);
  font-size: var(--fs-12); line-height: 1.55; color: var(--gray-700);
}
.lvb-feature-icon {
  flex: 0 0 auto; width: 26px; height: 26px;
  display: grid; place-items: center;
  border-radius: var(--radius-sm);
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand);
}
.lvb-foot { position: relative; z-index: 1; font-size: var(--fs-11); color: var(--faint); }

@media (max-width: 920px) {
  /* 品牌区收缩为顶部横幅：保留 Logo / 名称 / 标语，不整体消失 */
  .lvb {
    padding: var(--space-5);
    gap: var(--space-4);
    justify-content: flex-start;
    border-right: none;
    border-bottom: 1px solid var(--border);
  }
  .lvb-watermark, .lvb-desc, .lvb-features, .lvb-foot { display: none; }
  .lvb-main { max-width: none; }
  .lvb-title { font-size: var(--fs-18); }
  .lvb-title br { display: none; }
}
</style>
