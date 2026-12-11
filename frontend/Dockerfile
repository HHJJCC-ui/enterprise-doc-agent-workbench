# ============================================================
# 前端镜像（多阶段；Build Context = 项目根目录）
# 构建：docker build -f frontend/Dockerfile -t ai-project-frontend .
# ============================================================

# ---------- 第一阶段：Node 22 生产构建 ----------
FROM node:22-alpine AS build

WORKDIR /app

# 前端构建期环境变量（编译进 JS，运行时不可改）：
#   VITE_API_BASE 留空 = 使用相对路径，由同源 Nginx 反向代理到后端；
#   VITE_API_TRUSTED_ORIGINS 留空 = 只有页面自身 origin 可信（推荐）；
#   VITE_AGENT_EXTENSIONS_MOCK 必须 false（生产禁止 Mock 演示数据）。
# 🔴 FE-01：可信 origin 白名单只能来自构建期配置，运行时无法通过
#    URL query / 用户输入 / localStorage 增删；?api= 已彻底移除。
# 后端密钥永远不会进入前端构建，这里也没有任何 build args。
ENV VITE_API_BASE="" \
    VITE_API_TRUSTED_ORIGINS="" \
    VITE_AGENT_EXTENSIONS_MOCK=false

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# ---------- 第二阶段：Nginx 静态服务 + API 反向代理 ----------
FROM nginx:1.27-alpine

COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
