<script setup>
/**
 * 演示数据提示条。
 *
 * 🔴 只在 `VITE_AGENT_EXTENSIONS_MOCK=true` 时由页面渲染。
 *    它的存在是为了让任何人一眼看出「这些不是真实 MCP 连接 / 真实 Skill」。
 */
defineProps({
  scope: { type: String, default: "MCP 与 Skill" },
});
</script>

<template>
  <div class="demo-notice" role="status">
    <span class="demo-notice-tag">演示数据</span>
    <span class="demo-notice-text">
      当前为 Mock 预览模式（<code>VITE_AGENT_EXTENSIONS_MOCK=true</code>），
      页面展示的{{ scope }}均为本地示例，<strong>不代表真实连接或真实执行结果</strong>。
    </span>
  </div>
</template>
