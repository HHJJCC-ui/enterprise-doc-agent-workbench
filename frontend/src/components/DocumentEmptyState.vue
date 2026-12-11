<script setup>
/**
 * 文档管理 · 初始空状态（纯展示）。
 * 🔴 不展示任何虚构文件示例、统计数字或知识库数量。
 * 🔴 支持类型来自后端 loaders.SUPPORTED_EXTENSIONS 的真实白名单，由父组件传入。
 */
import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";

defineProps({
  supportedText: { type: String, default: "" },
  maxMiB: { type: Number, default: 20 },
});

defineEmits(["upload"]);
</script>

<template>
  <section class="de" aria-labelledby="de-title">
    <div class="de-mark"><BrandLogo :size="34" decorative /></div>
    <div class="de-brand">知枢 <em>ZHISHU</em> · 企业文档工作区</div>
    <h2 id="de-title">还没有文档</h2>
    <p class="de-desc">上传第一份企业文档，完成解析与索引后，即可在知识检索中被找到。</p>

    <button class="de-cta" type="button" @click="$emit('upload')">
      <span class="de-cta-icon"><AppIcon name="upload" :size="17" /></span>
      <span class="de-cta-text"><strong>上传第一份文件</strong><span>支持拖放，或直接选择文件</span></span>
      <AppIcon name="arrow-right" :size="16" />
    </button>

    <p class="de-note">支持 {{ supportedText }} · 单文件 ≤ {{ maxMiB }} MiB。</p>
  </section>
</template>

<style scoped>
.de {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  padding: var(--space-9) var(--space-6) var(--space-8);
}
.de-mark {
  width: 56px; height: 56px;
  display: grid; place-items: center;
  margin-bottom: var(--space-4);
  border-radius: 16px;
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand);
}
.de-brand { font-size: var(--fs-12); font-weight: 650; color: var(--brand-ink); margin-bottom: var(--space-3); }
.de-brand em { font-style: normal; font-size: var(--fs-11); font-weight: 600; letter-spacing: 0.14em; color: var(--accent-strong); }
.de h2 { font-size: var(--fs-18); font-weight: 650; letter-spacing: -0.02em; }
.de-desc { max-width: 460px; margin-top: var(--space-2); font-size: var(--fs-13); line-height: var(--lh-relaxed); color: var(--muted); }

.de-cta {
  display: flex; align-items: center; gap: var(--space-3);
  width: min(320px, 100%);
  margin-top: var(--space-6);
  padding: var(--space-3);
  border: 1px solid var(--brand); border-radius: var(--radius-md);
  background: var(--brand); color: #fff;
  font: inherit; text-align: left; cursor: pointer;
  box-shadow: var(--brand-shadow-sm);
  transition: background var(--dur-fast) var(--ease), transform var(--dur-fast) var(--ease);
}
.de-cta:hover { background: var(--brand-hover); }
.de-cta:active { transform: translateY(1px); }
.de-cta:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.de-cta-icon { width: 34px; height: 34px; flex: 0 0 auto; display: grid; place-items: center; border-radius: var(--radius-sm); background: rgba(255,255,255,0.14); }
.de-cta-text { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.de-cta-text strong { font-size: var(--fs-14); font-weight: 650; }
.de-cta-text span { font-size: var(--fs-11); opacity: 0.82; }
.de-cta > svg { flex: 0 0 auto; opacity: 0.75; }
.de-note { margin-top: var(--space-3); font-size: var(--fs-11); line-height: 1.6; color: var(--faint); }

@media (max-width: 700px) {
  .de { padding: var(--space-7) var(--space-4) var(--space-6); }
  .de-mark { width: 48px; height: 48px; border-radius: 14px; }
  .de h2 { font-size: var(--fs-16); }
  .de-cta { margin-top: var(--space-5); }
}
</style>
