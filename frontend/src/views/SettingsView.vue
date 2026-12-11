<script setup>
/**
 * 设置 —— ZHISHU Enterprise Workspace Settings
 *
 * 真实能力（契约完全不变）：
 *   GET /api/v1/auth/me   → UserRead{id, username, created_at}（只读）
 *   GET /health           → {"status":"ok"}（真实服务检测）
 *   useApiBase            → 浏览器 localStorage 里的「后端地址」（唯一可编辑设置）
 *
 * 🔴 后端没有资料编辑 / 改密 / 系统配置 / 版本接口，账户区一律只读；
 *    不展示邮箱、手机、头像、公司、授权、官网、版本号、运行时间等虚构字段。
 * 🔴 服务状态复用全局 useBackendStatus，不重复实现 Dashboard 的检测逻辑。
 * 🔴 静态品牌信息与动态系统信息分开呈现；不把只读信息伪装成可编辑表单。
 */
import { ref } from "vue";
import { useRouter } from "vue-router";

import AccountPanel from "@/components/AccountPanel.vue";
import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import ConnectionPanel from "@/components/ConnectionPanel.vue";
import PageHeader from "@/components/PageHeader.vue";
import SettingsSection from "@/components/SettingsSection.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { currentUser, loadMe, logout } from "@/composables/useAuth";
import { dismissToast, toast } from "@/composables/useToast";

const router = useRouter();
const refreshing = ref(false);

// 连续操作只保留本页最新一条提示（仅按 id 移除本页自己创建的消息）
let lastToastId = null;
function notify(type, title, desc = "") {
  if (lastToastId !== null) dismissToast(lastToastId);
  lastToastId = toast(type, title, desc);
}

async function onRefreshMe() {
  if (refreshing.value) return;
  refreshing.value = true;
  try {
    const ok = await loadMe({ silent: false });
    if (ok) notify("ok", "已刷新账户信息", `GET /api/v1/auth/me → ${currentUser.value.username}`);
  } finally {
    refreshing.value = false;
  }
}
function onLogout() {
  logout();
  notify("ok", "已退出登录", "本地令牌已清除");
  router.replace({ name: "login" });
}
</script>

<template>
  <div class="st-page">
    <PageHeader
      eyebrow="系统"
      title="设置"
      subtitle="管理账户信息，查看工作空间及当前系统状态。"
    />

    <div class="st-workspace">
      <!-- ==================== 主区 ==================== -->
      <main class="st-main">
        <SettingsSection
          title="账户"
          desc="身份由 GET /api/v1/auth/me 在每次页面刷新时重新确认。"
          icon="user"
        >
          <template #aside><StatusBadge label="只读资料" dot /></template>
          <AccountPanel
            :user="currentUser"
            :refreshing="refreshing"
            @refresh="onRefreshMe"
            @logout="onLogout"
          />
        </SettingsSection>

        <SettingsSection
          title="后端连接"
          desc="当前系统唯一可编辑的设置：前端请求目标地址与服务连接状态。"
          icon="link"
        >
          <template #aside><StatusBadge tone="primary" label="可编辑" /></template>
          <ConnectionPanel />
        </SettingsSection>
      </main>

      <!-- ==================== 侧栏 ==================== -->
      <aside class="st-aside">
        <SettingsSection title="关于知枢" compact>
          <div class="st-brand">
            <span class="st-brand-mark"><BrandLogo :size="34" decorative /></span>
            <div class="st-brand-name">
              <strong>知枢 <em>ZHISHU</em></strong>
              <span>企业知识与智能体工作台</span>
            </div>
            <p class="st-brand-slogan">让知识可检索，让智能体可执行。</p>
            <p class="st-brand-note">以上为静态品牌信息，非系统运行数据。</p>
          </div>
        </SettingsSection>

        <SettingsSection title="当前能力边界" desc="以下说明均以现有接口为准。" icon="info" compact>
          <ul class="st-cap-list">
            <li>
              <AppIcon name="user" :size="14" />
              <span><b>账户资料只读</b>：接口只返回 id / username / created_at，没有资料编辑或密码修改功能。</span>
            </li>
            <li>
              <AppIcon name="database" :size="14" />
              <span><b>设置为浏览器本地配置</b>：后端地址存于 localStorage，不写入服务端，也不改变接口契约。</span>
            </li>
            <li>
              <AppIcon name="refresh" :size="14" />
              <span><b>服务状态来自真实检测</b>：手动「重新检查」调用现有 GET /health，未检测时不显示为在线。</span>
            </li>
            <li>
              <AppIcon name="shield" :size="14" />
              <span><b>无产品版本接口</b>：系统不展示版本号、运行时间或授权信息，避免虚构。</span>
            </li>
          </ul>
        </SettingsSection>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.st-page { width: 100%; max-width: 1180px; margin: 0 auto; }
.st-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  gap: var(--space-5);
  align-items: start;
  margin-top: var(--space-5);
}
.st-main, .st-aside { min-width: 0; display: grid; gap: var(--space-4); align-content: start; }

/* ---------------- 关于产品（静态品牌信息） ---------------- */
.st-brand { display: flex; flex-direction: column; align-items: flex-start; gap: var(--space-3); min-width: 0; }
.st-brand-mark {
  width: 48px; height: 48px;
  display: grid; place-items: center;
  border-radius: 14px;
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand);
}
.st-brand-name { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.st-brand-name strong { font-size: var(--fs-15); font-weight: 650; color: var(--text-strong); }
.st-brand-name em { font-style: normal; font-size: var(--fs-11); font-weight: 600; letter-spacing: 0.14em; color: var(--accent-strong); }
.st-brand-name span { font-size: var(--fs-12); color: var(--muted); }
.st-brand-slogan {
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--brand-border); border-radius: var(--radius-sm);
  background: var(--brand-softer); color: var(--brand-ink);
  font-size: var(--fs-12); line-height: 1.6;
}
.st-brand-note { font-size: var(--fs-11); line-height: 1.6; color: var(--faint); }

/* ---------------- 能力边界 ---------------- */
.st-cap-list { margin: 0; padding: 0; list-style: none; display: grid; gap: var(--space-3); min-width: 0; }
.st-cap-list li { display: grid; grid-template-columns: 16px minmax(0, 1fr); gap: var(--space-2); align-items: start; }
.st-cap-list svg { color: var(--brand); margin-top: 2px; }
.st-cap-list span { font-size: var(--fs-12); line-height: 1.65; color: var(--muted); word-break: break-word; }
.st-cap-list b { font-weight: 650; color: var(--text); }

/* ---------------- 响应式 ---------------- */
@media (max-width: 1100px) {
  .st-workspace { grid-template-columns: minmax(0, 1fr); }
  .st-aside { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .st-page { max-width: 100%; }
  .st-workspace { gap: var(--space-4); margin-top: var(--space-4); }
  .st-aside { grid-template-columns: minmax(0, 1fr); gap: var(--space-3); }
}
</style>
