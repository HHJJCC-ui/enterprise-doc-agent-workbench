/**
 * 后端地址的响应式包装。
 * 底层仍使用 api/client.js 的 getApiBase / setApiBase / resetApiBase，
 * 这里只负责让界面能自动刷新显示。
 */

import { ref } from "vue";
import {
  getApiBase,
  setApiBase,
  resetApiBase,
  describeApiBase,
} from "@/api/client";

/** 顶栏展示用的文本（空值会被解释成「Vite 代理」） */
export const apiBaseDisplay = ref(describeApiBase());

export function refreshApiBaseDisplay() {
  apiBaseDisplay.value = describeApiBase();
  return getApiBase();
}

export function useApiBase() {
  return {
    display: apiBaseDisplay,
    refresh: refreshApiBaseDisplay,
    save(value) {
      const v = setApiBase(value);
      refreshApiBaseDisplay();
      return v;
    },
    reset() {
      const v = resetApiBase();
      refreshApiBaseDisplay();
      return v;
    },
  };
}
