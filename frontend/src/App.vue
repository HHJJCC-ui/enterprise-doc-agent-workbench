<script setup>
/**
 * 应用外壳：可折叠侧边栏 + 顶栏 + 统一内容宽度。
 * 登录页（meta.layout === "blank"）是独立版面，不渲染外壳。
 *
 * 🔴 认证 / 路由 / API 逻辑全部沿用原有 composables，未做任何契约改动。
 */
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import AppHeader from "@/components/AppHeader.vue";
import AppSidebar from "@/components/AppSidebar.vue";
import ToastStack from "@/components/ToastStack.vue";
import { backendStatus } from "@/composables/useBackendStatus";
import { apiBaseDisplay, refreshApiBaseDisplay } from "@/composables/useApiBase";
import { currentUser, logout } from "@/composables/useAuth";

const COLLAPSE_KEY = "aiProject.sidebar.collapsed";
const route = useRoute();
const router = useRouter();

const collapsed = ref(localStorage.getItem(COLLAPSE_KEY) === "1");
const mobileOpen = ref(false);

const isBlank = computed(() => route.meta && route.meta.layout === "blank");
const isChat = computed(() => route.name === "agent");
const pageTitle = computed(() => (route.meta && route.meta.title) || "工作台");
const crumb = computed(() => {
  if (["dashboard", "agent", "mcp", "skills"].includes(route.name)) return "工作区";
  if (["rag", "documents"].includes(route.name)) return "知识资产";
  return "系统";
});

function onToggleSidebar() {
  if (window.innerWidth <= 860) {
    mobileOpen.value = !mobileOpen.value;
    return;
  }
  collapsed.value = !collapsed.value;
  localStorage.setItem(COLLAPSE_KEY, collapsed.value ? "1" : "0");
}

function closeMobile() {
  mobileOpen.value = false;
}

function goSettings() {
  closeMobile();
  router.push({ name: "settings" });
}

function onLogout() {
  logout();
  router.replace({ name: "login" });
}

// 路由变化后关闭移动端抽屉
watch(() => route.fullPath, closeMobile);

onMounted(() => {
  refreshApiBaseDisplay();
});
</script>

<template>
  <div
    class="app"
    :class="{ 'app-blank': isBlank, 'is-chat': isChat, 'is-collapsed': collapsed && !isBlank, 'is-mobile-open': mobileOpen && !isBlank }"
  >
    <AppSidebar
      v-if="!isBlank"
      :collapsed="collapsed"
      :mobile-open="mobileOpen"
      :current-user="currentUser"
      :backend-status="backendStatus"
      @toggle="onToggleSidebar"
      @close-mobile="closeMobile"
      @go-settings="goSettings"
    />

    <div v-if="!isBlank" class="sidebar-backdrop" @click="closeMobile" />

    <main class="main">
      <AppHeader
        v-if="!isBlank"
        :title="pageTitle"
        :crumb="crumb"
        :collapsed="collapsed"
        :current-user="currentUser"
        :api-base-display="apiBaseDisplay"
        :backend-status="backendStatus"
        @toggle-sidebar="onToggleSidebar"
        @logout="onLogout"
      />

      <div class="content" :class="{ 'content--flush': isChat }">
        <div :class="isChat ? 'content-full' : 'content-inner'">
          <RouterView />
        </div>
      </div>
    </main>
  </div>

  <ToastStack />
</template>
