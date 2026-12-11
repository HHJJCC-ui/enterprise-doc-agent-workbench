# ============================================================
# 后端镜像（Build Context = 项目根目录）
# 构建：docker build -f backend/Dockerfile -t ai-project-backend .
#
# 关键约束（来自审计与前置修复）：
#   - Milvus Lite 为嵌入式库（本地目录锁），后端必须单进程单副本；
#   - 启动命令监听 0.0.0.0，供 Nginx 容器通过服务名访问；
#   - jieba==0.42.1 只有 sdist，pip 需联网构建（纯 Python，无需 gcc）；
#   - 不复制 backend/.env：密钥一律通过容器环境变量注入。
# ============================================================
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app/backend

# 1) 先装依赖（利用层缓存；requirements.txt 变更才会重装）
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# 2) 复制运行所需源码与迁移（.env / tests / eval / uploads / milvus
#    已被根目录 .dockerignore 排除，不会进入镜像）
COPY backend/app ./app
COPY backend/alembic ./alembic
COPY backend/alembic.ini ./alembic.ini
COPY backend/scripts ./scripts
# Skills 是运行必需资源（Agent Skill 注入 + 管理接口读取），
# 不在 .dockerignore 排除范围内，随镜像分发的内置技能随包携带。
COPY backend/data/skills ./data/skills

# 3) 非 root 运行；预创建数据目录并授权（命名 Volume 首次挂载时
#    会把目录属主带入 Volume，保证读写权限）
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p data/milvus data/uploads data/evidence_snapshots data/mcp data/skills \
    && chown -R appuser:appuser /app/backend
USER appuser

EXPOSE 8000

# 单 worker、无 --reload：嵌入式 Milvus Lite 与 LangGraph 状态都要求单进程
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
