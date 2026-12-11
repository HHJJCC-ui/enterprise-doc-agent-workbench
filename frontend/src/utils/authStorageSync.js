/**
 * 跨标签页认证状态同步（FE-04）。
 *
 * 浏览器只为**其他标签页**的 localStorage 变更派发 `storage` 事件
 * （同标签页自己的写入不会触发），因此这里天然区分了「本页操作」与
 * 「其他页广播」：
 *   · 本页 login / logout 已经在内存里同步更新，无需监听自己；
 *   · 其他页登出（令牌被删除 / clear()）→ 本页必须立刻丢弃旧用户数据；
 *   · 其他页登录或换账号（令牌新增 / 替换）→ 本页重新向服务端确认身份。
 *
 * 🔴 安全：storage 事件里虽然带着 newValue，但这里**完全不读取/不转发令牌值**，
 *    只根据「令牌现在是否存在」决定动作；身份一律以服务器 /auth/me 为准。
 * 🔴 防循环：本模块只做判定，不写 localStorage；不会造成事件来回广播。
 * 🔴 只处理 localStorage：sessionStorage 的变更同样会触发 storage 事件，
 *    但那是另一个存储区，与本项目的登录态无关。
 */

export const AUTH_STORAGE_ACTION = Object.freeze({
  IGNORE: "ignore",
  LOGOUT: "logout",
  REVALIDATE: "revalidate",
});

/**
 * 判定一次 `storage` 事件应如何处理。
 *
 * @param {{
 *   key: string|null,            // event.key；null = 其他标签页调用了 localStorage.clear()
 *   tokenKey: string,            // 令牌键名（aiProject.token）
 *   currentToken: string,        // 事件到达后，本标签页实际读到的令牌（空串表示没有）
 *   hadUser: boolean,            // 本标签页此前是否正在展示某个用户
 *   storageArea?: Storage|null,  // event.storageArea，用于排除 sessionStorage
 *   localStorage?: Storage|null, // 用于与 storageArea 比较；省略时不做存储区过滤
 * }} input
 * @returns {"ignore"|"logout"|"revalidate"}
 */
export function decideAuthStorageAction({
  key,
  tokenKey,
  currentToken,
  hadUser,
  storageArea,
  localStorage: localStore,
}) {
  // 其他存储区（sessionStorage 等）与登录态无关。
  if (storageArea !== undefined && localStore && storageArea !== localStore) {
    return AUTH_STORAGE_ACTION.IGNORE;
  }
  // 无关的 localStorage 键：不得重置业务状态（例如其他 tab 改了界面偏好）。
  if (key !== null && key !== tokenKey) {
    return AUTH_STORAGE_ACTION.IGNORE;
  }
  if (!currentToken) {
    // 令牌没了：只有本页原本有登录态时才需要清理 + 跳登录。
    return hadUser ? AUTH_STORAGE_ACTION.LOGOUT : AUTH_STORAGE_ACTION.IGNORE;
  }
  // 令牌新增 / 替换 / 刷新：重新问一次服务器「现在是谁」。
  return AUTH_STORAGE_ACTION.REVALIDATE;
}
