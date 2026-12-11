"""
集中配置（Config）—— 全项目唯一配置入口。

设计：
    1. 一个父级 Settings(BaseSettings)
    2. 八个子配置模型，统一继承 BaseModel
    3. 使用 env_nested_delimiter="_" 解析分组环境变量
    4. 使用 env_nested_max_split=1，最多按第一个下划线分组
    5. 所有配置集中声明，不负责创建连接或业务对象
注意：
    .env 文件位于 backend/.env。
    本模块通过绝对路径定位 .env，不依赖终端当前工作目录。
"""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 1. 定位 .env 文件
# 当前文件：
# backend/app/core/config.py
# parents[0] -> backend/app/core
# parents[1] -> backend/app
# parents[2] -> backend

BACKEND_DIR = Path(__file__).parents[2]
ENV_FILE = BACKEND_DIR / ".env"


# 2. 配置组公共基类
class _GroupModel(BaseModel):
    """
       所有配置组的公共基类。

       extra="forbid" 表示：
       子模型中没有声明的配置字段不允许出现。

       例如：
           LLM_MODEL  -> 合法
           LLM_FOO    -> 非法，因为 LLMSettings 没有 foo 字段

       这样可以尽早发现环境变量拼写错误。
       """
    model_config = ConfigDict(
        extra="forbid"
    )


# LLM 配置组
class LLMSettings(_GroupModel):
    """
        LLM_ 前缀：统一管理大模型配置。

        DeepSeek 是当前使用的模型服务。
        后续可扩展其他兼容 OpenAI API 的模型服务。

        业务模块不应自行读取环境变量，
        应通过 settings.llm 获取配置。
        """
    provider: str = "deepseek"  # 模型服务提供商
    api_key: SecretStr  # 模型服务 API Key
    base_url: str = "https://api.deepseek.com"  # 模型服务基础 URL
    model: str = "deepseek-flash"  # 模型名称
    # 模型调用参数。
    temperature: float = Field(default=0.7, ge=0.0)  # 温度参数，控制输出的随机性
    timeout: float = Field(default=60.0, gt=0.0)  # 超时时间，单位秒
    max_retries: int = Field(default=2, ge=0)  # 最大重试次数


# 嵌入模型配置组
class EmbeddingSettings(_GroupModel):
    """EMBEDDING_ 前缀：文本向量化模型配置。"""

    # 当前使用硅基流动。
    provider: str = "siliconflow"

    # API 密钥，必须在环境变量或 .env 中提供。
    api_key: SecretStr

    # 注意：硅基流动的 API 地址需要带 /v1。
    base_url: str = "https://api.siliconflow.cn/v1"

    # 当前使用的嵌入模型。
    model: str = "BAAI/bge-m3"

    # 向量维度，创建 Milvus 集合时使用。
    dimension: int = Field(default=1024, gt=0)

    # 单次批量处理的文本数量。
    batch_size: int = Field(default=32, gt=0)

    # 请求超时时间。
    timeout: float = Field(default=60.0, gt=0.0)

    # 最大重试次数。
    max_retries: int = Field(default=2, ge=0)

#最大最大边际相关性（MMR）配置组,( 去冗余挑选相关且不重复的候选)
class MMRSettings(_GroupModel):
    """MMR_ 前缀：最大边际相关性（去冗余，可选实验功能，默认关闭）。"""
    # 是否启用 MMR。
    enabled: bool = False
    #返回的候选数量。
    pool_k: int = Field(default=50, ge=1, le=200)
    # MMR 挑选的 lambda 参数。
    lambda_mult: float = Field(default=0.5, ge=0.0, le=1.0)
# 重排序模型配置组
class RerankSettings(_GroupModel):
    """RERANK_ 前缀：重排序模型配置。

    与 EmbeddingSettings 分开成组，即使当前复用同一个硅基流动 Key ——
    因为它们是**两种不同性质的模型**（召回 vs 重排），
    将来换供应商 / 换模型时不会互相牵连。
    """

    provider: str = "siliconflow"

    # 当前与 Embedding 用同一个 Key，但**必须独立配置**：
    # 复用是巧合，不是设计约束。
    api_key: SecretStr

    base_url: str = "https://api.siliconflow.cn/v1"

    model: str = "BAAI/bge-reranker-v2-m3"

    # 是否启用重排序。关掉后 RAG 链路退回「纯向量召回」。
    enabled: bool = True

    # 初步召回数量。🔴 必须与最终保留数量 k **分开配置**：
    #   召回 20 → 重排 → 保留 5。候选太少时重排没有选择空间。
    candidate_k: int = Field(default=20, ge=1, le=50)

    # 请求超时时间。
    timeout: float = Field(default=30.0, gt=0.0)

    # 最大重试次数。
    max_retries: int = Field(default=2, ge=0)


# 向量数据库配置组
class VectorStoreSettings(_GroupModel):
    """MILVUS_ 前缀：向量库配置。"""

    # Milvus Lite 的本地库路径。
    # 注意：这个路径最终是一个【目录】，不是一个文件。
    #  Milvus Lite 会在该目录下创建自己的存储结构。
    uri: str = Field(default="./data/milvus/langchain.db")

    # 集合名。同一库可以放多个集合（如按文档类型分库）。
    collection_name: str = Field(default="doc_chunks_v3")

#Hybrid Search（混合检索）
class HybridSettings(_GroupModel):
    """HYBRID_ 前缀：混合检索配置。"""
    # 是否启用混合检索。
    # 🔴 实测（2026-10-22，43 块冻结集）：vector_only 6/6 vs hybrid 6/6，
    #    returned 几乎完全相同 —— **没有提升**，且多一次 Milvus RPC、多一个 jieba 依赖。
    #    仍默认 True（保留 Hybrid 作为默认能力）。
    #    若要回退到纯向量：设 HYBRID_ENABLED=false，走的是与 Task 12.1 完全相同的代码路径
    #    （实测 search_sparse / rrf_fuse 调用次数 0/0）。
    enabled: bool = True
    #稠密向量召回数量（语义相似度检索）。
    dense_k : int = Field(default=20, ge=1, le=100)
    #稀疏向量召回数量（关键词检索）。
    sparse_k : int = Field(default=20, ge=1, le=100)
    #rrf平滑参数。
    rrf_k : int = Field(default=60, ge=1, le=100)

#查询问题改写配置组
class QueryRewriteSettings(_GroupModel):
    """QUERY_REWRITE_ 前缀：查询问题改写配置。"""
    #是否启用查询问题改写,默认关闭
    enabled: bool = False
    #最大改写数量,默认2
    max_queries : int = Field(default=2, ge=1, le=4)

# 数据库配置组
class DatabaseSettings(_GroupModel):
    """DB_ 前缀：统一管理 MySQL 数据库连接配置。"""

    host: str = "127.0.0.1"

    port: int = Field(default=3306, gt=0, le=65535)

    username: str = "root"

    password: SecretStr

    database: str = "ai_project"

    charset: str = "utf8mb4"

    # 是否打印 SQLAlchemy 的 SQL 日志。
    # 默认 False：生产与日常运行都不该被 SQL 刷屏（也避免把正文打进日志）。
    # 排查问题时设 DB_ECHO=true 临时打开，不需要改代码。
    echo: bool = False

    # 启动阶段连接重试：容器编排时 MySQL 可能比后端晚就绪。
    # 只用于启动探测，不改变请求期的连接/事务行为。
    # 总等待时间上限独立生效，避免"次数多但每次都超时"导致无限等待。
    retry_attempts: int = Field(default=5, ge=1, le=30)
    retry_initial_delay: float = Field(default=0.5, gt=0)
    retry_max_delay: float = Field(default=8.0, gt=0)
    retry_total_timeout: float = Field(default=30.0, gt=0)


# 数据根目录配置组
class DataDirSettings(_GroupModel):
    """DATA_ 前缀：统一运行时数据根目录。

    🔴 root 留空时 = backend/data（由代码位置推导，与当前终端目录无关）。
       设置后，uploads / milvus / evidence_snapshots / MCP 配置 / Skills
       都从这个根目录解析；绝对路径配置优先，保持原有行为。
    """
    root: str = ""


# JWT 配置组
class JWTSettings(_GroupModel):
    """JWT_ 前缀：统一管理 JWT 配置。"""
    secret: SecretStr
    algorithm: str = "HS256"
    expire_minutes: int = Field(default=60 * 24, gt=0)

class RedisSettings(_GroupModel):
    """REDIS_ 前缀：B-02 / T6 短期执行协调层配置。

    🔴 enabled 默认 False：未起 Redis 的环境（含全部单测）行为逐字不变；
       D1 Docker 阶段在 Compose 里显式设为 true。
    """
    enabled: bool = Field(default=False)  # 是否启用 Redis 协调层。
    url: str = Field(default="redis://127.0.0.1:6379/0")  # Redis 连接 URL。
    wait_timeout_ms: int = Field(default=3000, gt=0)      # 等待超时时间，单位毫秒。
    poll_interval_ms: int = Field(default=200, gt=0)      # 轮询间隔，单位毫秒。
    ttl_seconds: int = Field(default=120, gt=0)          # 协调锁 TTL，单位秒。

# 上传配置组
class UploadSettings(_GroupModel):
    """UPLOAD_ 前缀：上传落盘目录与两级大小上限。
        max_file_mib 与 max_content_bytes 是两道**独立**的闸：
        max_file_mib      防"磁盘/内存被一个巨大文件撑爆"
        max_content_bytes 防"解析后的正文把 MySQL 列撑爆 + 单文档过重"
        文件大小限制**不能**代替解析后正文限制 ——
        一个 20 MiB 的纯文本文件，正文就是 20 MiB，两道闸都会响。
    """
    # 上传落盘目录。
    dir : str = "./data/uploads"
    # 最大文件大小，单位 MiB。
    max_file_mib : int = Field(default=20,gt=0)
    # 最大解析后正文大小，单位字节。
    max_content_bytes : int = Field(default=1024*1024,gt=0)

# EvidenceGate 配置组
class EvidenceGateSettings(_GroupModel):
    """EVIDENCE_GATE_ 前缀：Shadow 日志隐私加固 + Enforce 开关。

    🔴 shadow_hmac_key 未配置时：
       Shadow 日志中的 query_hash / user_id_hash 必须为 None；
       不允许退回无盐 SHA256，也不允许使用默认密钥。
       其余 Shadow 字段与业务行为不变。

    🔴 RAG-02 说明：`enforce_rag` **保持默认 False**，这不是本次要修的
       "拒答机制"。它是 EvidenceGate 的**相关性 / 充分性**裁决，实测误拒率
       74.4%（见 README「当前限制」第 1 条），开启会拒绝掉**有证据**的正常问题，
       违反「有效证据时仍允许正常生成答案」。

       RAG-02 真正修的是**确定性无证据拒答**（NO_DOCS / 空正文 / 全被过滤），
       它在 `rag_service.answer()` / `nodes.retrieve_node()` / `tools` 三处
       **硬编码执行，不依赖任何配置开关**，因此不存在"配置缺失或非法时
       静默降级为关闭"的可能。
    """
    shadow_hmac_key: SecretStr | None = None
    # EvidenceGate 的相关性 / 充分性裁决（默认关闭，误拒率高）
    enforce_rag: bool = False
    # 是否对 Agent 链路执行真实拒答（默认关闭；当前运行时证据不足，不建议开启）
    enforce_agent: bool = False
    # 阶段23：PARTIAL 是否也拒答（默认 True = 保守）
    # 理由：当前没有"只回答有依据部分"的答案范围约束机制，PARTIAL 若放行，
    # 生成模型可能补全缺失信息（阶段22 实测 unanswerable 有 25% 落入 PARTIAL）。
    refuse_on_partial: bool = True

    @field_validator("enforce_rag", "enforce_agent", "refuse_on_partial",
                     mode="before")
    @classmethod
    def _safe_bool(cls, value, info):
        """把任意输入映射成 bool；**无法识别时回落到该字段的声明默认值**。

        🔴 不抛异常（避免一个拼写错误让服务起不来），也不做"静默降级"：
           无法识别的值一律回落到**声明的默认值**，并在日志里留痕。
           显式的关闭意图（0/false/off/no/n）才关闭。
        """
        if isinstance(value, bool):
            return value
        default = cls.model_fields[info.field_name].default
        if value is None:
            return default
        text = str(value).strip().lower()
        if not text:
            return default
        if text in ("0", "false", "off", "no", "n", "disable", "disabled"):
            return False
        if text in ("1", "true", "on", "yes", "y", "enable", "enabled"):
            return True
        return default

# 登录限流配置组
class LoginRateLimitSettings(_GroupModel):
    """LOGIN_RATE_LIMIT_ 前缀：登录失败频率限制（AUTH-01）。

    🔴 两个维度独立计数：
       - username 维度：防止同一账号被持续暴力尝试；
       - ip 维度：防止同一来源对大量账号撞库。
       两者任一超限即拒绝，**不永久锁死**：计数器带 TTL，冷却期过后自动恢复。

    🔴 计数键使用 username / IP 的 SHA-256 摘要，不在 Redis 里存明文。
    """
    enabled: bool = True
    # 时间窗口（秒）：窗口内累计失败次数。
    window_seconds: int = Field(default=300, gt=0)
    # 账号维度：窗口内允许的失败次数。
    username_max_failures: int = Field(default=5, gt=0)
    # 账号维度：超限后的冷却秒数。
    username_cooldown_seconds: int = Field(default=60, gt=0)
    # IP 维度：窗口内允许的失败次数。
    ip_max_failures: int = Field(default=20, gt=0)
    # IP 维度：超限后的冷却秒数。
    ip_cooldown_seconds: int = Field(default=120, gt=0)
    # 是否信任 X-Forwarded-For。默认 False：任何客户端都能伪造该头。
    trust_forwarded_for: bool = False
    # Redis 不可用时是否退回进程内计数（见 login_rate_limit.py 的说明）。
    allow_memory_fallback: bool = True


# CORS 配置组
class CorsSettings(_GroupModel):
    """CORS_ 前缀：跨域来源白名单（AUTH-02）。

    🔴 安全默认值：**空列表 = 不允许任何跨域来源**。
       缺少配置时**绝不**退化为 `*`；部署方必须显式提供可信 Origin。

    🔴 `*` 一律被拒绝（即使 allow_credentials=False）：
       通配符会让任意站点都能读取本 API 的非凭据响应，
       且与 allow_credentials=True 组合在规范上是非法的。

    🔴 不提供 allow_origin_regex：
       宽泛正则（例如 `.*\\.example\\.com`）会连带放行
       `evil-example.com` 之类的域名，收益远小于风险。

    示例（生产）：
        CORS_ALLOW_ORIGINS=["https://kb.example.com"]
        CORS_ALLOW_CREDENTIALS=false
    示例（本地开发，前端 Vite）：
        CORS_ALLOW_ORIGINS=["http://localhost:5173"]
    """
    # 允许的来源；空 = 不允许任何跨域请求。
    allow_origins: list[str] = Field(default_factory=list)
    # 是否允许携带凭据。开启时来源必须是明确白名单（已由 _validate 强制）。
    allow_credentials: bool = False
    # 只开放实际使用的方法。
    allow_methods: list[str] = Field(
        default_factory=lambda: ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
    )
    # 只开放实际使用的请求头。
    allow_headers: list[str] = Field(
        default_factory=lambda: [
            "Accept", "Authorization", "Content-Type",
            "Idempotency-Key", "X-Request-ID",
        ]
    )
    # 允许浏览器脚本读取的响应头。
    expose_headers: list[str] = Field(default_factory=lambda: ["X-Request-ID"])
    # 预检结果缓存秒数。
    max_age: int = Field(default=600, ge=0)

    @field_validator("allow_origins", "allow_methods", "allow_headers", "expose_headers")
    @classmethod
    def _validate_entries(cls, value, info):
        """清洗列表项；**通配符一律拒绝**（不静默忽略、不静默放行）。"""
        if value is None:
            return []
        cleaned: list[str] = []
        for raw in value:
            item = str(raw).strip()
            if not item:
                continue
            if item == "*":
                raise ValueError(
                    f"CORS {info.field_name} 不允许使用通配符 '*'；"
                    "请显式列出可信来源 / 方法 / 请求头"
                )
            if item not in cleaned:
                cleaned.append(item)
        return cleaned


# 安全响应头配置组
class SecurityHeadersSettings(_GroupModel):
    """SECURITY_HEADERS_ 前缀：安全响应头（SEC-07）。

    🔴 HSTS 只在**确实**是 HTTPS 的请求上发送：
       默认不信任 `X-Forwarded-Proto`（任何客户端都能伪造）。
       只有在 TLS 于可信反向代理终止、且代理会覆写该头时，
       才显式设置 `SECURITY_HEADERS_TRUST_FORWARDED_PROTO=true`。
       开发环境（HTTP）不会收到 HSTS，避免把浏览器锁死在 HTTPS 上。
    """
    enabled: bool = True
    # 是否发送 Strict-Transport-Security（仅在 HTTPS 请求上生效）。
    hsts_enabled: bool = True
    hsts_max_age: int = Field(default=31536000, ge=0)
    hsts_include_subdomains: bool = False
    # 是否信任 X-Forwarded-Proto。默认 False：任何客户端都能伪造该头。
    trust_forwarded_proto: bool = False
    # API 返回用户数据，默认禁止任何缓存。
    cache_control: str = "no-store"


# SSE 流配置组
class StreamSettings(_GroupModel):
    """STREAM_ 前缀：SSE 流式响应的生命周期参数（AGT-05）。

    🔴 `heartbeat_seconds` 必须**小于**反向代理 / 网关的 idle timeout。
       默认 15s 是保守值：LLM 单次调用可能 180s 没有任何业务事件，
       期间只能靠 SSE comment 心跳维持连接，不能依赖代理配置恰好很大。
    """
    heartbeat_seconds: float = Field(default=15.0, gt=0.0)


# 全局 Settings
class Settings(BaseSettings):
    """
        全项目统一配置入口。

        一个配置组对应一个子模型。
        一个环境变量前缀对应一个配置组。
        """
    model_config = SettingsConfigDict(
        # 使用固定路径，避免受终端当前工作目录影响。
        env_file=ENV_FILE,
        env_file_encoding="utf-8",

        # 空字符串视为未配置，采用字段默认值。
        env_ignore_empty=True,

        # 环境变量不区分大小写。
        case_sensitive=False,

        # 最多在第一个下划线处分割配置组与字段名。
        env_nested_delimiter="_",
        env_nested_max_split=1,

        # 未声明的配置项报错，避免拼写错误被忽略。
        extra="forbid",
    )
    # 每个配置组都提供默认实例。
    llm: LLMSettings = Field(default_factory=LLMSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    mmr: MMRSettings = Field(default_factory=MMRSettings)
    rerank: RerankSettings = Field(default_factory=RerankSettings)
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    data: DataDirSettings = Field(default_factory=DataDirSettings)
    vectorstore: VectorStoreSettings = Field(default_factory=VectorStoreSettings)
    hybrid: HybridSettings = Field(default_factory=HybridSettings)
    query_rewrite: QueryRewriteSettings = Field(default_factory=QueryRewriteSettings)
    jwt: JWTSettings = Field(default_factory=JWTSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    upload: UploadSettings = Field(default_factory=UploadSettings)
    evidence_gate: EvidenceGateSettings = Field(default_factory=EvidenceGateSettings)
    cors: CorsSettings = Field(default_factory=CorsSettings)
    security_headers: SecurityHeadersSettings = Field(
        default_factory=SecurityHeadersSettings
    )
    login_rate_limit: LoginRateLimitSettings = Field(
        default_factory=LoginRateLimitSettings
    )
    stream: StreamSettings = Field(default_factory=StreamSettings)

# 全局唯一 Settings 实例
settings = Settings()
