/**
 * Toast —— 全局消息提示（由原 js/ui.js 的 toast() 迁移为响应式实现）。
 *
 * 用法（任意组件内）：
 *   import { toast } from "@/composables/useToast";
 *   toast("ok", "保存成功", "GET /health → 200");
 *
 * 渲染由 <ToastStack /> 负责，挂在 App.vue 中。
 */

import { reactive } from "vue";

let seq = 0;

export const toastState = reactive({
  items: [],
});

/**
 * @param {"ok"|"bad"|"warn"|"info"} type
 * @param {string} title
 * @param {string} [desc]
 * @param {number} [timeout]
 */
export function toast(type, title, desc = "", timeout = 3600) {
  const id = ++seq;
  toastState.items.push({ id, type, title, desc });
  setTimeout(() => dismissToast(id), timeout);
  return id;
}

export function dismissToast(id) {
  const idx = toastState.items.findIndex((t) => t.id === id);
  if (idx >= 0) toastState.items.splice(idx, 1);
}
