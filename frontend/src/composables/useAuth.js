/**
 * 认证状态（模块级单例）。
 *
 * 为什么用模块级 ref 而不是 Pinia：
 *   本项目当前只有「当前用户」这一份全局状态，一个模块导出几个 ref 就够了。
 *   引入状态管理库是为了解决「跨模块共享 + 调试工具 + 模块化 store」的问题，
 *   在这个规模下是净负担。等状态真的变多再迁移。
 *
 * 职责边界（重要）：
 *   这里只负责「前端认为你是谁」—— 它决定界面显示什么、跳不跳登录页。
 *   🔴 它绝不是权限校验。真正的校验永远在后端（get_current_user + 查询带 user_id）。
 *      前端把 token 删掉只是「我不显示内容了」，任何人都可以手工伪造请求。
 *
 * 状态含义：
 *   currentUser  null  = 未登录
 *   authReady    是否已经尝试过用本地令牌恢复会话（守卫用它避免重复请求）
 */

import { computed, ref } from "vue";

import {
  api,
  ApiError,
  AUTH_EXPIRED_EVENT,
  clearToken,
  getToken,
  setToken,
  TOKEN_KEY,
} from "@/api/client";
import { AUTH_STORAGE_ACTION, decideAuthStorageAction } from "@/utils/authStorageSync";
import { toast } from "@/composables/useToast";

/** 当前登录用户（UserRead），null 表示未登录 */
export const currentUser = ref(null);

/** 是否已完成「用本地令牌恢复会话」的尝试 */
export const authReady = ref(false);

/** 登录 / 注册请求进行中 */
export const authBusy = ref(false);

export const isAuthenticated = computed(() => currentUser.value !== null);

function toApiError(err) {
  return err instanceof ApiError ? err : new ApiError(String((err && err.message) || err));
}

/**
 * 用本地令牌换取当前用户。
 *
 * 为什么每次刷新页面都要重新请求 /auth/me，而不是把用户信息也存 localStorage：
 *   令牌会过期，用户可能已被删除。存下来的用户信息是「签发那一刻」的快照，
 *   用它渲染界面就会出现「显示已登录，但所有请求都 401」的错位。
 *   一次 /auth/me 换来的是「现在」的事实。
 *
 * @returns {Promise<boolean>} 是否恢复成功
 */
export async function loadMe({ silent = true } = {}) {
  if (!getToken()) {
    currentUser.value = null;
    authReady.value = true;
    return false;
  }

  try {
    const res = await api.me();
    currentUser.value = res.data;
    authReady.value = true;
    return true;
  } catch (err) {
    currentUser.value = null;
    authReady.value = true;
    // 401 时 client.js 已经清掉令牌并广播了；
    // 网络错误时令牌还在，但同样无法确认身份 → 一律视为未登录。
    if (!silent) toast("bad", "无法恢复登录状态", toApiError(err).message);
    return false;
  }
}

/**
 * 登录：拿令牌 → 立即用它换一次当前用户。
 * 换用户这步不能省 —— 只有 /auth/me 成功，才证明这个令牌真的能用。
 */
export async function login(username, password) {
  authBusy.value = true;
  try {
    const res = await api.login({ username, password });
    setToken(res.data.access_token);
    await loadMe();
    return currentUser.value;
  } finally {
    authBusy.value = false;
  }
}

/** 注册。后端返回 201 + UserRead（不含令牌），所以注册后需要再登录一次。 */
export async function register(username, password) {
  authBusy.value = true;
  try {
    const res = await api.register({ username, password });
    return res.data;
  } finally {
    authBusy.value = false;
  }
}

/** 主动登出：只清前端状态。后端是无状态 JWT，没有「注销」接口。 */
export function logout() {
  clearToken();
  currentUser.value = null;
  authReady.value = true;
}

/**
 * 令牌在请求过程中失效（过期 / 被吊销 / 用户已删除）→ 清理认证状态。
 *
 * 🔴 F-04-A 职责划分（用回调注入，避免 useAuth 反向 import router 形成循环依赖）：
 *   client.js  检测 401 / 清 token / 广播事件（同一失效令牌只广播一次）
 *   useAuth    清 currentUser + authReady、给一次提示
 *   router     通过 onExpired 负责「主动跳转登录页 + 保留 redirect」
 *
 * 为什么不能只靠路由守卫：401 发生时通常没有任何导航动作，beforeEach 不会执行，
 * 用户会停留在需要认证的页面，并继续发出无 token 的请求。守卫只负责「导航时」的体验。
 *
 * 403 不会走到这里（client.js 严格按状态码判断）；用户主动取消也不会
 * （fetch 的 AbortError 走 catch，不进入 !res.ok 分支）。
 *
 * @param {() => void} [onExpired] 由 router 注入的登录跳转回调
 */
export function installAuthExpiryListener(onExpired) {
  window.addEventListener(AUTH_EXPIRED_EVENT, () => {
    const wasLoggedIn = currentUser.value !== null;
    currentUser.value = null;
    authReady.value = true;
    if (wasLoggedIn) toast("warn", "登录状态已失效", "请重新登录");
    if (typeof onExpired === "function") onExpired();
  });
}

/**
 * FE-04：跨标签页认证同步。
 *
 * 浏览器只在**其他标签页**修改 localStorage 时派发 storage 事件，
 * 因此这里天然区分「本页操作」与「其他页广播」：
 *   · 其他页登出（令牌被删除 / clear()）→ 本页立即丢弃旧用户数据并跳登录；
 *   · 其他页登录 / 换账号 / 刷新令牌 → 本页重新 /auth/me，以服务器为准。
 *
 * 🔴 只根据「令牌现在是否存在」判断，绝不读取或转发 event.newValue 里的令牌。
 * 🔴 本函数不写 localStorage，不会造成跨标签页事件循环。
 *
 * @param {() => void} [onExpired] 与 installAuthExpiryListener 相同的登录跳转回调
 * @returns {() => void} 取消监听（测试 / HMR 用）
 */
export function installCrossTabAuthSync(onExpired) {
  if (typeof window === "undefined") return () => {};
  const handler = (event) => {
    const action = decideAuthStorageAction({
      key: event.key,
      tokenKey: TOKEN_KEY,
      currentToken: getToken(),
      hadUser: currentUser.value !== null,
      storageArea: event.storageArea,
      localStorage: window.localStorage,
    });
    if (action === AUTH_STORAGE_ACTION.IGNORE) return;
    if (action === AUTH_STORAGE_ACTION.LOGOUT) {
      const wasLoggedIn = currentUser.value !== null;
      currentUser.value = null;
      authReady.value = true;
      if (wasLoggedIn) toast("warn", "已退出登录", "该账号已在其他标签页退出");
      if (typeof onExpired === "function") onExpired();
      return;
    }
    // 其他标签页完成登录 / 换了账号 / 刷新了令牌：向服务端重新确认身份。
    // 各视图通过 watch(userIdentity(currentUser)) 丢弃上一个用户的数据并重载。
    loadMe({ silent: true });
  };
  window.addEventListener("storage", handler);
  return () => window.removeEventListener("storage", handler);
}

export function useAuth() {
  return {
    currentUser,
    authReady,
    authBusy,
    isAuthenticated,
    loadMe,
    login,
    register,
    logout,
  };
}
