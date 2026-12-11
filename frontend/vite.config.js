import { fileURLToPath, URL } from "node:url";

import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

// 后端实际地址（开发环境代理目标）
const BACKEND = "http://127.0.0.1:8000";

/**
 * 需要转发到后端的路径前缀。
 *
 * 注意：必须与后端真实路由一致，漏掉任何一条都会在开发环境返回 404
 * （因为前端改用相对路径后，未代理的请求会被 Vite 自己处理）。
 *
 *   /health        健康检查
 *   /api           /api/v1/* 业务接口
 *   /openapi.json  工作台「后端能力」表的数据源
 *   /docs          Swagger UI（其内部也会请求 /openapi.json）
 *   /redoc         ReDoc
 */
const PROXY_PATHS = ["/health", "/api", "/openapi.json", "/docs", "/redoc"];

const proxy = Object.fromEntries(
  PROXY_PATHS.map((p) => [p, { target: BACKEND, changeOrigin: true }])
);

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy,
  },
});
