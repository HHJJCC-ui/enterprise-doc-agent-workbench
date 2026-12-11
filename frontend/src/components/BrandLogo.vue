<script setup>
/**
 * 知枢 ZHISHU 品牌标志（纯 SVG，零依赖，不使用通用图标库）。
 *
 * 图形语义：四枚知识节点（四角）沿中央十字通道向「枢纽」汇聚，
 * 中心菱形即「枢」—— 对应知识节点 / 信息连接 / 知识中枢 / 智能路由。
 * 刻意避开 AI 字母方块、星光、机器人头像、渐变圆球等通用 AI 视觉符号。
 *
 * 配色：主体用 currentColor（随容器文字色，可直接用于深色/浅色背景），
 *       中心枢纽用 --logo-core（青玉绿强调色）；monochrome 时整体单色。
 * 尺寸：viewBox 48，四角块与中心菱形均为实色粗几何，16px 下仍可辨识。
 */
defineProps({
  size: { type: [Number, String], default: 32 },
  monochrome: { type: Boolean, default: false },
  decorative: { type: Boolean, default: false },
});
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 48 48"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    :role="decorative ? undefined : 'img'"
    :aria-label="decorative ? undefined : '知枢 ZHISHU'"
    :aria-hidden="decorative ? 'true' : undefined"
    focusable="false"
  >
    <g fill="currentColor">
      <rect x="4" y="4" width="11" height="11" rx="2.6" />
      <rect x="33" y="4" width="11" height="11" rx="2.6" />
      <rect x="4" y="33" width="11" height="11" rx="2.6" />
      <rect x="33" y="33" width="11" height="11" rx="2.6" />
    </g>
    <path
      d="M24 16 32 24 24 32 16 24Z"
      :fill="monochrome ? 'currentColor' : 'var(--logo-core, #2FA98C)'"
    />
  </svg>
</template>
