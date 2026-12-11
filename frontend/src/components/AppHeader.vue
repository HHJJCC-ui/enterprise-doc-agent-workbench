<script setup>
/**
 * 应用顶栏：折叠控制、页面标题、连接状态、用户菜单（设置 / 退出）。
 * 所有按钮都有真实动作，无装饰性控件。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import AppIcon from "@/components/AppIcon.vue";

const props = defineProps({
  title: { type: String, default: "工作台" },
  crumb: { type: String, default: "工作区" },
  collapsed: { type: Boolean, default: false },
  currentUser: { type: Object, default: null },
  apiBaseDisplay: { type: String, default: "" },
  backendStatus: { type: Object, required: true },
});

const emit = defineEmits(["toggle-sidebar", "logout"]);
const router = useRouter();
const menuOpen = ref(false);
const menuRef = ref(null);

/** 顶栏只显示简短连接标签，完整地址保留在 title 中，避免技术细节挤占视觉重心。 */
const shortBase = computed(() => {
  const v = props.apiBaseDisplay || "";
  if (v.startsWith("（Vite 代理")) return "Vite 代理";
  return v.length > 34 ? `${v.slice(0, 34)}…` : v;
});

function onDocClick(e) {
  if (menuRef.value && !menuRef.value.contains(e.target)) menuOpen.value = false;
}
onMounted(() => document.addEventListener("click", onDocClick));
onBeforeUnmount(() => document.removeEventListener("click", onDocClick));

function goSettings() {
  menuOpen.value = false;
  router.push({ name: "settings" });
}
function onLogout() {
  menuOpen.value = false;
  emit("logout");
}
</script>

<template>
  <header class="topbar">
    <div class="topbar-left">
      <button
        class="btn ghost icon sm"
        type="button"
        :title="collapsed ? '展开侧边栏' : '收起侧边栏'"
        :aria-label="collapsed ? '展开侧边栏' : '收起侧边栏'"
        @click="emit('toggle-sidebar')"
      >
        <AppIcon name="menu" :size="17" />
      </button>
      <span class="topbar-crumb">{{ crumb }} /</span>
      <h1>{{ title }}</h1>
    </div>

    <div class="topbar-right">
      <code :title="apiBaseDisplay">{{ shortBase }}</code>
      <span class="header-status" :title="backendStatus.text">
        <span :class="['dot', ['ok', 'bad', 'busy'].includes(backendStatus.state) ? backendStatus.state : '']" />
        <span class="header-status-text">{{ backendStatus.state === 'ok' ? '服务正常' : backendStatus.state === 'bad' ? '连接异常' : '状态未知' }}</span>
      </span>

      <div v-if="currentUser" ref="menuRef" class="user-menu">
        <button class="user-chip user-menu-trigger" type="button" :aria-expanded="menuOpen" @click="menuOpen = !menuOpen">
          <AppIcon name="user" :size="14" />
          <span>{{ currentUser.username }}</span>
          <AppIcon name="chevron-down" :size="13" />
        </button>
        <div v-if="menuOpen" class="user-dropdown">
          <div class="user-dropdown-head">
            <strong>{{ currentUser.username }}</strong>
            <span>用户 ID {{ currentUser.id }}</span>
          </div>
          <button type="button" class="user-dropdown-item" @click="goSettings">
            <AppIcon name="settings" :size="15" /> <span>账户与设置</span>
          </button>
          <button type="button" class="user-dropdown-item danger" @click="onLogout">
            <AppIcon name="log-out" :size="15" /> <span>退出登录</span>
          </button>
        </div>
      </div>
      <RouterLink v-else class="btn primary sm" :to="{ name: 'login' }">去登录</RouterLink>
    </div>
  </header>
</template>

<style scoped>
.header-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-12);
  color: var(--muted);
  padding: 0 var(--space-2);
  white-space: nowrap;
}
.user-menu { position: relative; }
.user-menu-trigger {
  border: 1px solid var(--border);
  background: var(--surface-2);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: inherit;
  transition: border-color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease);
}
.user-menu-trigger:hover { border-color: var(--gray-400); background: var(--surface); }
.user-dropdown {
  position: absolute;
  right: 0;
  top: calc(100% + 8px);
  width: 200px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-md);
  padding: var(--space-1);
  z-index: 30;
  animation: rise-in var(--dur-fast) var(--ease);
}
.user-dropdown-head {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2) var(--space-3) var(--space-3);
  border-bottom: 1px solid var(--border);
  margin-bottom: var(--space-1);
}
.user-dropdown-head strong { font-size: var(--fs-13); color: var(--text-strong); }
.user-dropdown-head span { font-size: var(--fs-11); color: var(--faint); }
.user-dropdown-item {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  padding: 8px var(--space-3);
  border: none;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: var(--fs-13);
  text-align: left;
  cursor: pointer;
}
.user-dropdown-item:hover { background: var(--surface-3); }
.user-dropdown-item.danger { color: var(--bad); }
.user-dropdown-item.danger:hover { background: var(--bad-soft); }

@media (max-width: 860px) {
  .header-status { display: none; }
}
@media (max-width: 520px) {
  .user-menu-trigger span { display: none; }
}
</style>
