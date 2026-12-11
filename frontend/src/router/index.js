/**
 * 路由表 + 认证守卫。
 *
 * 使用 hash 模式：沿用原有 #/dashboard 形式的地址，
 * 且部署到任意静态服务器都不需要额外的 rewrite 配置。
 *
 * 🔴 守卫的职责是「体验」不是「安全」：
 *    它避免未登录用户看到空白/报错的界面。
 *    真正的权限校验永远在后端 —— 把 localStorage 里的 token 删掉只是
 *    让界面不显示内容，手工构造请求照样能打到后端，由后端拒绝。
 */
import { createRouter, createWebHashHistory } from "vue-router";

import { getToken } from "@/api/client";
import { currentUser, installAuthExpiryListener, installCrossTabAuthSync, isAuthenticated, loadMe } from "@/composables/useAuth";
import AdminView from "@/views/AdminView.vue";
import { isAdminUser } from "@/utils/admin.js";
import AgentView from "@/views/AgentView.vue";
import DashboardView from "@/views/DashboardView.vue";
import DocumentsView from "@/views/DocumentsView.vue";
import LoginView from "@/views/LoginView.vue";
import McpView from "@/views/McpView.vue";
import RagView from "@/views/RagView.vue";
import SkillsView from "@/views/SkillsView.vue";
import SettingsView from "@/views/SettingsView.vue";

const routes = [
  { path: "/", redirect: "/dashboard" },
  {
    path: "/login",
    name: "login",
    component: LoginView,
    // public  —— 不需要登录即可访问
    // layout  —— App.vue 据此隐藏侧边栏/顶栏（登录页是独立版面）
    meta: { title: "登录", public: true, layout: "blank" },
  },
  { path: "/dashboard", name: "dashboard", component: DashboardView, meta: { title: "工作台" } },
  { path: "/documents", name: "documents", component: DocumentsView, meta: { title: "文档库" } },
  { path: "/rag", name: "rag", component: RagView, meta: { title: "知识检索" } },
  {
    path: "/agent",
    name: "agent",
    component: AgentView,
    meta: { title: "Agent 问答" },
  },
  // MCP / Skill 是「Agent 能力扩展」的两个入口，放在工作区之下
  { path: "/mcp", name: "mcp", component: McpView, meta: { title: "MCP 管理" } },
  { path: "/skills", name: "skills", component: SkillsView, meta: { title: "Skill 管理" } },
  {
    path: "/admin",
    name: "admin",
    component: AdminView,
    meta: { title: "管理中心", requiresAdmin: true },
  },
  { path: "/settings", name: "settings", component: SettingsView, meta: { title: "设置" } },
  // 未匹配的路径回落到工作台
  { path: "/:pathMatch(.*)*", redirect: "/dashboard" },
];

export const router = createRouter({
  history: createWebHashHistory(),
  routes,
});

/**
 * F-04-A：令牌在任意请求中失效 → 清状态（useAuth）+ 主动跳回登录页（router）。
 *
 * 用回调注入而不是在 useAuth 里 import router，避免循环依赖；也避免在
 * 每个 API 的 catch 里各写一次 router.push。
 *
 * - 登录页自身是 public，已经在登录页就不再跳转 → 不会无限跳转；
 * - 并发 401 由 client.js 的「按请求令牌比较」收敛为一次广播，这里至多跳一次；
 * - 保留当前 fullPath 作为 redirect，LoginView 登录成功后会跳回原页面；
 * - 403 / 用户取消不会触发本事件（见 client.js 与 useAuth 的说明）。
 */
function redirectToLoginAfterAuthLoss() {
  const current = router.currentRoute.value;
  if (current.name === "login" || (current.meta && current.meta.public)) return;
  const redirect = current.fullPath && current.fullPath !== "/dashboard" ? current.fullPath : "";
  router
    .replace({ name: "login", query: redirect ? { redirect } : {} })
    .catch(() => {
      // 导航被后续操作取代（例如用户已手动跳转）时忽略，不留未处理的 rejection。
    });
}

installAuthExpiryListener(redirectToLoginAfterAuthLoss);

// FE-04：其他标签页登出 / 换账号时，本标签页也要立刻退出或重新确认身份。
installCrossTabAuthSync(redirectToLoginAfterAuthLoss);

router.beforeEach(async (to) => {
  if (to.meta && to.meta.public) return true;
  if (isAuthenticated.value) {
    if (to.meta.requiresAdmin && !isAdminUser(currentUser.value)) {
      return { name: "dashboard" };
    }
    return true;
  }

  // 页面刷新后内存里的用户丢了，但 localStorage 里可能还有令牌
  // → 用它换一次 /auth/me，成功就恢复会话，避免把用户踢回登录页。
  if (getToken()) {
    const ok = await loadMe();
    if (ok) {
      // 前端守卫只做体验：普通用户不进入管理页；真正的 403 仍由后端返回
      if (to.meta.requiresAdmin && !isAdminUser(currentUser.value)) {
        return { name: "dashboard" };
      }
      return true;
    }
  }

  // 记住来路，登录后跳回去（默认工作台就不用写进 URL 了）
  const query = to.fullPath && to.fullPath !== "/dashboard" ? { redirect: to.fullPath } : {};
  return { name: "login", query };
});

// 同步页面标题
router.afterEach((to) => {
  const t = to.meta && to.meta.title ? to.meta.title : "工作台";
  document.title = `${t} · 知枢 ZHISHU`;
});
