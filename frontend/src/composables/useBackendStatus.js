/**
 * 全局后端连接状态（侧边栏状态点）。
 * 由原 js/main.js 的 ctx.setBackendStatus 迁移为响应式实现。
 */

import { reactive } from "vue";

export const backendStatus = reactive({
  /** @type {"unknown"|"busy"|"ok"|"bad"} */
  state: "unknown",
  text: "未检查",
});

/**
 * @param {"unknown"|"busy"|"ok"|"bad"} state
 * @param {string} text
 */
export function setBackendStatus(state, text) {
  backendStatus.state = state;
  backendStatus.text = text || "未检查";
}
