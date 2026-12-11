<script setup>
/**
 * 应用侧边栏：导航分组、选中态、折叠、用户信息、后端状态。
 * 🔴 导航项只使用 router 中真实存在的路由名，不新增入口。
 */
import { computed } from "vue";
import { useRoute } from "vue-router";

import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import { isAdminUser } from "@/utils/admin.js";

const props = defineProps({
  collapsed: { type: Boolean, default: false },
  mobileOpen: { type: Boolean, default: false },
  currentUser: { type: Object, default: null },
  backendStatus: { type: Object, required: true },
});

const emit = defineEmits(["toggle", "close-mobile", "go-settings"]);
const route = useRoute();

const BASE_GROUPS = [
  {
    label: "工作区",
    items: [
      { name: "dashboard", label: "工作台", icon: "dashboard" },
      { name: "agent", label: "Agent 问答", icon: "sparkles", hint: "AI" },
      { name: "mcp", label: "MCP 管理", icon: "cpu" },
      { name: "skills", label: "Skill 管理", icon: "book" },
    ],
  },
  {
    label: "知识资产",
    items: [
      { name: "rag", label: "知识检索", icon: "search" },
      { name: "documents", label: "文档库", icon: "file-text" },
    ],
  },
  {
    label: "系统",
    items: [{ name: "settings", label: "设置", icon: "settings" }],
  },
];

const groups = computed(() => {
  const groups = BASE_GROUPS.map((group) => ({ ...group, items: [...group.items] }));
  if (isAdminUser(props.currentUser)) {
    groups.push({
      label: "管理",
      items: [{ name: "admin", label: "管理中心", icon: "shield" }],
    });
  }
  return groups;
});
const userName = computed(() => (props.currentUser ? props.currentUser.username : "未登录"));
const userInitial = computed(() => userName.value.slice(0, 1).toUpperCase());
const dotClass = computed(() => {
  const s = props.backendStatus.state;
  return ["ok", "bad", "busy"].includes(s) ? `dot ${s}` : "dot";
});
const isActive = (name) => route.name === name;
</script>

<template>
  <aside class="sidebar" :aria-label="collapsed ? '主导航（已折叠）' : '主导航'">
    <div class="sidebar-top">
      <RouterLink class="brand" :to="{ name: 'dashboard' }" @click="emit('close-mobile')" :title="collapsed ? '知枢 ZHISHU' : undefined">
        <span class="brand-mark"><BrandLogo :size="collapsed ? 26 : 30" decorative /></span>
        <span class="brand-text">
          <strong>知枢 <em>ZHISHU</em></strong>
          <span>企业知识与智能体工作台</span>
        </span>
      </RouterLink>
    </div>

    <div class="sidebar-scroll">
      <div v-for="group in groups" :key="group.label" class="nav-group">
        <div class="nav-group-label">{{ group.label }}</div>
        <nav class="nav">
          <RouterLink
            v-for="item in group.items"
            :key="item.name"
            class="nav-item"
            :class="{ 'is-active': isActive(item.name) }"
            :to="{ name: item.name }"
            :title="collapsed ? item.label : undefined"
            :aria-current="isActive(item.name) ? 'page' : undefined"
            @click="emit('close-mobile')"
          >
            <span class="nav-icon"><AppIcon :name="item.icon" :size="17" /></span>
            <span class="nav-label">{{ item.label }}</span>
            <span v-if="item.hint" class="nav-hint">{{ item.hint }}</span>
          </RouterLink>
        </nav>
      </div>
    </div>

    <div class="sidebar-foot">
      <div class="sidebar-status" :title="backendStatus.text">
        <span :class="dotClass" />
        <span>{{ backendStatus.text }}</span>
      </div>

      <div
        class="sidebar-user"
        role="button"
        tabindex="0"
        :title="`${userName} · 打开设置`"
        @click="emit('go-settings')"
        @keydown.enter="emit('go-settings')"
      >
        <div class="sidebar-user-avatar">{{ userInitial }}</div>
        <div class="sidebar-user-text">
          <strong>{{ userName }}</strong>
          <span v-if="currentUser">用户 ID {{ currentUser.id }}</span>
          <span v-else>请先登录</span>
        </div>
        <AppIcon class="sidebar-user-caret" name="chevron-right" :size="14" />
      </div>

      <button
        class="btn ghost sm sidebar-toggle"
        type="button"
        :title="collapsed ? '展开侧边栏' : '收起侧边栏'"
        @click="emit('toggle')"
      >
        <AppIcon :name="collapsed ? 'chevron-right' : 'chevron-left'" :size="15" />
        <span class="sidebar-toggle-label">{{ collapsed ? "" : "收起侧边栏" }}</span>
      </button>
    </div>
  </aside>
</template>

<style scoped>
.sidebar-toggle { width: 100%; margin-top: var(--space-2); justify-content: flex-start; }
.is-collapsed .sidebar-toggle { justify-content: center; }
.is-collapsed .sidebar-toggle-label { display: none; }
</style>
