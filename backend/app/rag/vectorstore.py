"""向量库 —— 写入与检索（v2：带身份字段）。

职责边界：
    本模块只负责：
        ① 建集合与校验（显式 schema，不依赖首条文档推断）
        ② 把 chunks 变成向量写进 Milvus（写入时注入 document_id / user_id）
        ③ 按用户过滤后取回 Top-K
        ④ 按 document_id 删除向量
    不清洗（normalizers）、不切块（splitters）、不加载（loaders）、
    不生成回答（LLM）、不解析 JWT（api/dependencies.py）、不删 MySQL 记录。
"""
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from langchain_core.documents import Document
from langchain_milvus import Milvus
from pymilvus import DataType, Function, FunctionType, MilvusClient
from pymilvus.exceptions import MilvusException

from app.core.config import settings
from app.core.embeddings import get_embedding
from app.core.storage import resolve_milvus_uri
from app.rag import deletion_visibility

# 索引参数。
# metric_type 不在 Milvus.__init__ 的签名里，必须通过 index_params 传。
# 为什么显式 COSINE（即使 bge-m3 归一化后 L2 与 COSINE 排序等价）：
# ① 分数方向统一为「越大越相似」，可直接做阈值；
# ② 换不归一化的模型时行为不变；
# ③ Milvus 默认是 L2，不指定就按 L2 走。
INDEX_PARAMS = {
    "metric_type": "COSINE",
    "index_type": "FLAT",
    "params": {},
}

# 稀疏倒序索引参数。
SPARSE_INDEX_PARAMS= {
    "index_type": "SPARSE_INVERTED_INDEX",
    "metric_type": "BM25",
}

# BM25 分词器。只能用 jieba：
# standard 对中文实测「向量数据库」→ 0 命中（CJK 不切词）；
# chinese 不是合法值（报 unknown tokenizer type）。
ANALYZER_PARAMS = {"type": "jieba"}

# 进入向量库的 metadata 只允许这些键（其余是各 Loader 的私有字段，一律丢弃）。
# document_id / user_id 必须在这里，否则会被 _uniform_metadata 过滤掉。
_KEEP_KEYS = (
    "source", "filename", "file_type", "page", "document_id",
    "user_id", "start_index", "chunk_index", "h1", "h2", "h3",
)

# 允许缺失、缺失时补默认值的键。
# 类型必须与真实值一致（Milvus 是强类型，补 None 会报 Unrecognized datatype）。
# document_id / user_id 刻意不在这里：它们必须由调用方显式提供，
# 给默认值 0 会把「漏传」变成一条静默的错误数据。
METADATA_DEFAULTS = {"h1": "", "h2": "", "h3": "", "page": -1}

# 必须由「加载 + 切块」流水线产出的键。缺任何一个都说明调用方绕过了流水线。
_REQUIRED_FROM_PIPELINE = (
    "source", "filename", "file_type", "start_index", "chunk_index",
)

# 必须由写入业务注入的身份键。
_REQUIRED_IDENTITY = ("document_id", "user_id")

# 显式 schema 的字段清单（与 _KEEP_KEYS 对应，另加 text / pk / vector）。
_VARCHAR_FIELDS = ("text", "source", "filename", "file_type", "h1", "h2", "h3")
_INT64_FIELDS = ("start_index", "chunk_index", "page", "document_id", "user_id")
_MAX_LENGTH = 65535


class VectorStoreNotReady(RuntimeError):
    """向量库不可用：集合不存在，或已存在但字段 / 索引与预期不一致。

    单独定义异常类型，是为了让上层能精确捕获（Router 映射成 503），
    而不是把所有 RuntimeError 都当成同一回事。
    """


class MissingMetadataError(ValueError):
    """写入前校验失败：必填 metadata 缺失，或值的类型不对。

    继承 ValueError 而不是 RuntimeError：
    这是「调用方给的数据不对」，不是「环境坏了」。
    """


# 定义一个辅助函数用于校验某个参数是正整数
def _require_positive_int(name: str, value) -> None:
    """校验参数是否是正整数。
       必须显式排除 bool：Python 里 isinstance(True, int) 是 True，
       不排除的话 document_id=True 会被当成 1 混过去。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必须是正整数，收到 {value!r}")


# 创建向量库客户端，缓存起来
@lru_cache(maxsize=1)
def get_milvus_client() -> MilvusClient:
    """管理用 Milvus 客户端（全进程单例）。
      为什么必须缓存：每次 MilvusClient(uri) 都会新建一条 gRPC 通道，
      通道累积后服务端会回 GOAWAY(ENHANCE_YOUR_CALM, "too_many_pings")，
      约 2 分钟后所有请求 500（Task 12 已两次复现）。
      为什么不用完就 close：这是常驻单例，close 之后缓存里就是死连接。
    """
    config = settings.vectorstore
    # 路径由统一配置解析（绝对路径优先，相对路径基于 DATA_ROOT），不依赖 CWD。
    uri = resolve_milvus_uri()
    uri.parent.mkdir(parents=True, exist_ok=True)
    return MilvusClient(uri=str(uri))


# 定义一个辅助函数来在 Python 中建立一份“Milvus 集合字段类型标准清单”，供后续代码检查实际集合的字段是否符合预期。

def _expected_types() -> dict[str, DataType]:
    """集合应有的字段 -> 类型映射（共 14 项）。"""
    types: dict[str, DataType] = {
        "pk": DataType.INT64,
        "vector": DataType.FLOAT_VECTOR,
        "sparse": DataType.SPARSE_FLOAT_VECTOR,
    }
    # 把 VARCHAR_FIELDS 字段类型添加到 types 中
    for name in _VARCHAR_FIELDS:
        types[name] = DataType.VARCHAR
    for name in _INT64_FIELDS:
        types[name] = DataType.INT64
    return types


# 定义一个辅助函数把清单变成真实的集合结构
def _build_schema():
    """构造显式 CollectionSchema。
       为什么显式声明而不是让 langchain 按首条文档推断：
       推断出来的字段集合取决于「谁排第一」，Task 11/12 因此踩过两次
       （title 让其余 42 块写入失败；page 被静默丢弃）。
    """
    # 创建一个集合结构
    schema = MilvusClient.create_schema(
        auto_id=True,
        enable_dynamic_field=False,
        enable_analyzer=True,
    )
    # 添加字段
    schema.add_field("pk", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=settings.embedding.dimension)
    # 添加稀疏向量字段
    schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
    # 添加 VARCHAR_FIELDS 字段
    for name in _VARCHAR_FIELDS:
        if name == "text":
            # text 必须开 analyzer：BM25 Function 靠它对正文分词、建倒排。
            schema.add_field(
                name, DataType.VARCHAR, max_length=_MAX_LENGTH,
                enable_analyzer=True, analyzer_params=ANALYZER_PARAMS,
            )
        else:
            schema.add_field(name, DataType.VARCHAR, max_length=_MAX_LENGTH)

    # 添加 INT64_FIELDS 字段
    for name in _INT64_FIELDS:
        schema.add_field(name, DataType.INT64)

    # 添加 BM25 分词器
    schema.add_function(Function(
        name="bm25_fn",
        function_type=FunctionType.BM25,
        input_field_names=["text"],
        output_field_names=["sparse"],
    ))
    return schema


# 定义一个辅助函数对已经存在的集合进行校验
def _validate_schema(client: MilvusClient, name: str) -> None:
    """校验已存在集合的字段集合 / 类型 / 向量维度。
       不一致就抛错，不自动修：Milvus Lite 不支持原地加字段（UNIMPLEMENTED），
        自动重建会毁掉数据。
    """
    # 获取集合的详细结构信息
    desc = client.describe_collection(name)

    # 获取这个集合的结构信息
    actual = {
        filter["name"]: filter
        for filter in desc["fields"]
    }

    # 调用 _expected_types 函数获取预期的字段类型
    expected = _expected_types()

    # 校验实际集合的字段类型是否符合预期
    # 检查缺失的字段
    missing = sorted(set(expected) - set(actual))
    # 检查额外的字段
    extra = sorted(set(actual) - set(expected))

    if missing or extra:
        raise VectorStoreNotReady(
            f"集合 {name!r} 的字段与预期不一致：缺少 {missing}，多出 {extra}。"
            "Milvus Lite 不支持原地加字段，请改用新的集合名（不要删除旧集合）。"
        )

    for field_name, want in expected.items():
        # 获取实际集合的字段类型
        got = int(actual[field_name]["type"])
        # 校验实际集合的字段类型是否符合预期
        if got != int(want):
            raise VectorStoreNotReady(
                f"集合 {name!r} 的字段 {field_name!r} 类型是 {got}，"
                f"预期 {int(want)}（{want.name}）。"
            )
    # 校验实际集合中的维度是否符合配置预期
    dim = actual["vector"].get("params", {}).get("dim")
    if dim != settings.embedding.dimension:
        raise VectorStoreNotReady(
            f"集合 {name!r} 的向量维度是 {dim}，"
            f"配置 settings.embedding.dimension 是 {settings.embedding.dimension}。"
        )
    # 校验实际集合中的主键是否自增
    if not desc.get("auto_id", False):
        raise VectorStoreNotReady(f"集合 {name!r} 的 auto_id 不是 True。")
    # 校验实际集合是否开启了动态字段
    if desc.get("enable_dynamic_field", False):
        raise VectorStoreNotReady(
            f"集合 {name!r} 开启了 enable_dynamic_field，与预期不一致。"
        )


# 定义一个辅助函数来校验向量是否创建索引，如果没有创建索引，就创建一个
def _ensure_index(client: MilvusClient, name: str) -> None:
    """
    两个索引都要有：vector（COSINE/FLAT）与 sparse（BM25）。
    为什么不能"有一个就返回"：v3 是新集合，如果只建了 vector 索引，
    BM25 检索会报「索引不存在」，而且错误信息不会指向这里。
    """
    # 创建一个集合用来存储已经存在的索引类型
    existing: set[str] = set()

    # 遍历集合的所有索引,获取已经存在的索引名
    for index_name in client.list_indexes(name):
        # 获取索引详细信息
        info = client.describe_index(name, index_name)
        # 获取索引对应的字段名
        field_name = info.get("field_name")
        # 如果索引字段名存在，则添加进集合
        if field_name:
            existing.add(field_name)

    # 创建一个目标清单，包含 vector 字段与 sparse 字段
    wanted = (("vector", INDEX_PARAMS), ("sparse", SPARSE_INDEX_PARAMS))

    # 判断目标清单是否与已经存在的索引名集合一致，如果没有就添加进missing
    missing = [
        (f, cfg) for f, cfg in wanted if f not in existing
    ]
    # 如果missing集合为空，说明已经存在所有索引，直接返回
    if not missing:
        return

    # 创建缺失索引
    # 准备索引参数
    params = client.prepare_index_params()

    # 添加索引参数
    for field_name, cfg in missing:
        params.add_index(
            field_name=field_name,
            index_type=cfg["index_type"],
            metric_type=cfg["metric_type"],
        )

    return client.create_index(collection_name=name, index_params=params)


# 创建一个辅助函数校验 vector 与 sparse 字段上的索引类型与度量方式
def _validate_index(client: MilvusClient, name: str) -> None:
    """校验 vector 与 sparse 两条索引的类型与度量方式。"""
    seen: dict[str, tuple[str, str]] = {}
    for index_name in client.list_indexes(name):
        info = client.describe_index(name, index_name)
        field = info.get("field_name")
        if field:
            seen[field] = (info["index_type"], info["metric_type"])
    # 校验 vector 与 sparse 字段上的索引类型与度量方式
    wanted = {
        "vector": (INDEX_PARAMS["index_type"], INDEX_PARAMS["metric_type"]),
        "sparse": (SPARSE_INDEX_PARAMS["index_type"], SPARSE_INDEX_PARAMS["metric_type"]),
    }
    for field, want in wanted.items():
        if field not in seen:
            raise VectorStoreNotReady(
                f"集合 {name!r} 缺少 {field!r} 字段上的索引。"
            )
        if seen[field] != want:
            raise VectorStoreNotReady(
                f"集合 {name!r} 的 {field!r} 索引是 {seen[field]}，预期 {want}。"
            )


# 定义一个函数来判断它负责确保 Milvus 集合存在、结构正确、向量索引正确，并告诉调用者本次是否新建了集合
def ensure_collection() -> bool:
    """确保集合存在且 schema / 索引都符合预期；返回「本次是否新建」。
       三种情况：
          A 不存在        -> 按显式 schema 建集合 + 建索引 + 校验
          B 存在且一致    -> 直接通过（幂等）
          C 存在但不一致  -> 抛 VectorStoreNotReady（不删库、不重建）
          并发：两个请求同时建，一个会收到 MilvusException；
          只吞「另一个已经建好了」这一种，其余原样抛出。
    """
    # 获取配置项中的vectorstore配置
    config = settings.vectorstore
    # 获取milvus客户端
    client = get_milvus_client()
    # 判断是否新建了集合
    created = False

    # 判断集合是否存在
    if not client.has_collection(config.collection_name):
        try:
            # 创建集合
            client.create_collection(config.collection_name, schema=_build_schema())
        except MilvusException as e:
            if not client.has_collection(config.collection_name):
                raise
        created = True

    # 校验集合结构是否符合预期
    _validate_schema(client, config.collection_name)
    # 是否创建了索引
    _ensure_index(client, config.collection_name)
    # 校验索引是否符合预期
    _validate_index(client, config.collection_name)
    return created


# 定义一个函数来获取 Milvus 客户端
@lru_cache(maxsize=1)
def get_vector_store() -> Milvus:
    """构造并复用 Milvus 客户端（全进程单例）。
       必须复用：每次新建会累积 gRPC 通道 -> too_many_pings -> 全部请求 500。
       auto_id=True：与 ensure_collection() 的显式 schema 保持一致。
       不传也不会报错（langchain 会自动翻转并打一条 UserWarning），
       但显式写出来语义清楚、日志干净。
    """
    config = settings.vectorstore
    # 与管理客户端共用同一解析结果，避免两个入口落到不同路径。
    uri = resolve_milvus_uri()
    uri.parent.mkdir(parents=True, exist_ok=True)
    return Milvus(
        embedding_function=get_embedding(),
        collection_name=config.collection_name,
        connection_args={"uri": str(uri)},
        index_params=INDEX_PARAMS,
        # drop_old=False：不每次清库，否则重启就丢数据。
        drop_old=False,
        auto_id=True,
        enable_dynamic_field=False,
    )


def _check_value_types(metadata: dict, index: int) -> None:
    """校验过白名单之后的 metadata 值类型。"""
    for key in ("source", "filename", "file_type", "h1", "h2", "h3"):
        if not isinstance(metadata[key], str):
            raise MissingMetadataError(
                f"第 {index} 个文档块的 {key!r} 必须是 str，"
                f"收到 {type(metadata[key]).__name__}"
            )
    for key in ("start_index", "chunk_index", "page", "document_id", "user_id"):
        value = metadata[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise MissingMetadataError(
                f"第 {index} 个文档块的 {key!r} 必须是 int，"
                f"收到 {type(value).__name__}"
            )


def _uniform_metadata(docs: list[Document]) -> list[Document]:
    """白名单收口 + 补默认值 + 校验必填与类型。
      为什么不能「只要白名单就认为字段齐了」：
       白名单只决定「允许哪些键」，不保证「键存在」。
       缺 start_index 的块写进去就无法溯源，属于静默脏数据，必须报错。
      为什么补空串 / -1 而不是 None：Milvus 是强类型，None 没有类型。
    """
    uniform: list[Document] = []
    for index, doc in enumerate(docs):
        # 校验必填键是否存在
        missing = [k for k in _REQUIRED_FROM_PIPELINE if k not in doc.metadata]
        if missing:
            raise MissingMetadataError(
                f"第 {index} 个文档块缺少必填 metadata：{missing}"
                f"（filename={doc.metadata.get('filename')!r}）。"
                "这些键应由 loaders + splitters 产出，不要绕过流水线手工构造 Document。"
            )
        # 校验身份键是否存在
        missing_identity = [k for k in _REQUIRED_IDENTITY if k not in doc.metadata]
        if missing_identity:
            raise MissingMetadataError(
                f"第 {index} 个文档块缺少身份字段：{missing_identity}。"
                "身份字段只能由 add_documents(document_id=..., user_id=...) 注入。"
            )
        # 校验 metadata 值类型
        metadata = {k: v for k, v in doc.metadata.items() if k in _KEEP_KEYS}
        for key, default in METADATA_DEFAULTS.items():
            metadata.setdefault(key, default)
        # 校验过白名单之后的 metadata 值类型
        _check_value_types(metadata, index)
        uniform.append(Document(page_content=doc.page_content, metadata=metadata))

    return uniform


def add_documents(
        docs: list[Document],
        *,
        document_id: int,
        user_id: int,
) -> list[int]:
    """写入一批文档块，返回主键列表（INT64 主键，元素是 int）。
       身份强制覆盖，不信任调用方逐块填：漏一块 -> 整批 DataNotMatchException。
       身份注入放在这里、不放 _uniform_metadata：
       后者保持「无状态的白名单收口」，职责更单一。
    """
    # 校验 document_id 和 user_id 是否为整数
    _require_positive_int("document_id", document_id)
    _require_positive_int("user_id", user_id)

    # 判断是否有文档块
    if not docs:
        return []

    tagged = [
        Document(
            page_content=doc.page_content,
            metadata={
                **doc.metadata,
                "document_id": document_id,
                "user_id": user_id,
            }
        )
        for doc in docs
    ]

    # 统一元数据格式
    uniform = _uniform_metadata(tagged)

    if ensure_collection():
        # 集合是本次新建的：之前若已构造过 store，它的 self.fields 还是空的，
        # 会按「字段不在集合里」把所有 metadata 静默丢掉。
        # 所以要先清空缓存，再写入。
        get_vector_store.cache_clear()
    return get_vector_store().add_documents(uniform)


# 删出某文档中的全部向量
def delete_by_document(
        document_id: int,
        *,
        user_id: int | None = None,
) -> int:
    """删除某文档的全部向量，返回删除条数。
       幂等：集合不存在、或该文档没有向量时返回 0，不抛异常 ——
        失败清理和重新索引都依赖这个性质。
        返回值是多态的（源码 + 实测）：
        有匹配 -> list（主键列表）；无匹配 -> OmitZeroDict{'delete_count':0,'cost':0}
        所以既不能直接用 .delete_count，也不能直接用 len()。

       🔴 RAG-01：user_id 传入时删除范围同时限定 document_id 与 user_id，
          绝不只按 document_id 宽泛删除。账号永久删除的历史调用方
          （app/services/account_deletion_service.py）不传 user_id，
          行为与修复前完全一致。
    """
    # 先校验 document_id 是否为整数
    _require_positive_int("document_id", document_id)
    if user_id is not None:
        _require_positive_int("user_id", user_id)
    # 获取配置
    config = settings.vectorstore
    # 获取 Milvus 客户端
    client = get_milvus_client()

    # 判断是否有这个集合
    if not client.has_collection(config.collection_name):
        return 0
    # 保守：先确保集合已加载（实测脚本里都是先 load 再 delete）
    client.load_collection(config.collection_name)
    # 删除所有 document_id 为 document_id 的向量
    result = client.delete(
        collection_name=config.collection_name,
        filter=_document_scope_filter(document_id, user_id),
    )
    # 返回删除条数
    if isinstance(result, list):
        return len(result)

    # 其他情况，返回 0
    return int(result.get("delete_count", 0))


# 🔴 RAG-01：删除范围表达式。document_id 与 user_id 同时限定，
#    任何一项缺失都不允许退化成宽泛删除。
def _document_scope_filter(document_id: int, user_id: int | None) -> str:
    if user_id is None:
        return f"document_id == {document_id}"
    return f"document_id == {document_id} and user_id == {user_id}"


def _resolve_target_collection(collection_name: str | None) -> str:
    """核对目标 Collection。

    🔴 RAG-01：删除只允许落在配置声明的那一个 Collection 上。
       传入其它名字一律拒绝 —— 共享 Collection 场景下，
       绝不允许因为调用方传错名字而删到别的业务数据。
    """
    configured = settings.vectorstore.collection_name
    if collection_name is not None and collection_name != configured:
        raise ValueError(
            "目标 Collection 与配置不一致，拒绝删除："
            f"传入 {collection_name!r}，配置 {configured!r}"
        )
    return configured


def delete_document_vectors(
        document_id: int,
        *,
        user_id: int,
        collection_name: str | None = None,
) -> int:
    """RAG-01 删除流程专用：按 document_id + user_id 幂等删除向量。

    与 delete_by_document 的区别：
      - user_id 必须显式提供（不允许只按 document_id 删除）；
      - 显式核对目标 Collection；
      - 集合不存在视为「已无向量」，返回 0（幂等，可安全重试）。
    """
    _require_positive_int("document_id", document_id)
    _require_positive_int("user_id", user_id)
    name = _resolve_target_collection(collection_name)

    client = get_milvus_client()
    if not client.has_collection(name):
        return 0
    client.load_collection(name)
    result = client.delete(
        collection_name=name,
        filter=_document_scope_filter(document_id, user_id),
    )
    if isinstance(result, list):
        return len(result)
    return int(result.get("delete_count", 0))


def count_document_vectors(
        document_id: int,
        *,
        user_id: int,
        collection_name: str | None = None,
) -> int:
    """统计 (document_id, user_id) 范围内**仍然存在**的向量条数。

    🔴 RAG-01：删除后必须复核实际影响范围。返回 0 才允许进入
       数据库最终清理；非 0 一律按「清理未完成」处理，保留恢复依据。
    """
    _require_positive_int("document_id", document_id)
    _require_positive_int("user_id", user_id)
    name = _resolve_target_collection(collection_name)

    client = get_milvus_client()
    if not client.has_collection(name):
        return 0
    client.load_collection(name)
    rows = client.query(
        collection_name=name,
        filter=_document_scope_filter(document_id, user_id),
        output_fields=["pk"],
        limit=16384,
    )
    return len(rows) if isinstance(rows, list) else 0


def _with_visibility_filter(base: str) -> str:
    """把删除隔离条件接到调用方自己的过滤表达式后面。

    🔴 隔离条件只做「排除」，不改变 user_id 归属过滤的语义；
       没有隔离对象时原样返回 base（零行为变化）。
    """
    clause = deletion_visibility.milvus_exclusion_clause()
    if not clause:
        return base
    return f"{base} and {clause}"



# 按语义相似度检索文档块
def search(
        query: str,
        k: int = 5,
        *,
        user_id: int,
) -> list[tuple[Document, float]]:
    """
    按语义相似度检索文档块，返回 (Document, 分数) 列表，分数越大越相似。
    COSINE 度量下分数即相似度，范围 0~1，可用于阈值过滤。
    返回的 Document.metadata 会多一个 pk 字段
    （LangChain 自动加的主键）—— 取值时用 .get()，或直接忽略。
    """
    # 校验 user_id 是否为整数
    _require_positive_int("user_id", user_id)

    # 获取配置
    config = settings.vectorstore

    # 判断是否有这个集合
    if not get_milvus_client().has_collection(config.collection_name):
        raise VectorStoreNotReady(
            f"知识库尚未初始化：集合 {config.collection_name!r} 不存在。"
            "请先通过文档入库流程建立索引。"
        )
    hits = get_vector_store().similarity_search_with_score(
        query,
        k=k,
        expr=_with_visibility_filter(f"user_id == {user_id}"),
    )
    # 🔴 RAG-01：后置过滤兜底 —— 查询发出后文档才进入删除流程时，
    #    Milvus 侧的排除条件已经来不及，这里仍然拦得住。
    return deletion_visibility.filter_scored(hits)


# 按关键词检索文档块
def search_sparse(
        query: str,
        k: int = 5,
        *,
        user_id: int,
) -> list[tuple[Document, float]]:
    """
    BM25 全文检索，返回 (Document, bm25 分数) 列表。
    分数是 BM25 原始分（实测为负数，越大越相关），**不是**相似度，
    不能与 COSINE 混用、不能当阈值 —— 只用于排名。
    必须带 user_id 过滤：漏了就是跨用户检索。
    返回的 Document.metadata 不含 dense vector，所以调用方拿不到
    vector_score —— 这正是「纯 BM25 召回的块 score 为 null」的来源。
    """

    # 校验 user_id 是否为整数
    _require_positive_int("user_id", user_id)

    # 获取配置
    config = settings.vectorstore
    client = get_milvus_client()

    # 判断是否有这个集合
    if not client.has_collection(config.collection_name):
        raise VectorStoreNotReady(
            f"知识库尚未初始化：集合 {config.collection_name!r} 不存在。"
        )
    # 加载集合
    client.load_collection(config.collection_name)

    # query 直接传原始字符串：分词由服务端 analyzer（jieba）完成，
    # 客户端不要自己切词 —— 两边分词规则不一致会漏召回。

    # 关键词检索
    hits = client.search(
        collection_name=config.collection_name,
        data=[query],
        anns_field="sparse",
        search_params={"metric_type": SPARSE_INDEX_PARAMS["metric_type"]},
        limit=k,
        filter=_with_visibility_filter(f"user_id == {user_id}"),
        output_fields=[
            "pk", "text", *_KEEP_KEYS
        ]
    )

    # 创建了一个空列表 out，用于保存处理后的检索结果。
    out: list[tuple[Document, float]] = []
    # 遍历 hits结果，将每个 hit 转换为 Document 对象
    for hit in hits[0]:
        # 提取 hit 中的实体字段（包含 text 和其他元数据）
        entity = hit["entity"]
        # 提取 hit 中的元数据字段（包含 pk 等）
        metadata = {key: entity.get(key) for key in _KEEP_KEYS}
        # 添加 pk 字段到元数据
        metadata["pk"] = hit["pk"]
        # 将 Document 对象和 bm25 分数添加到 out 中
        out.append(
            (Document(page_content=entity.get("text", ""), metadata=metadata),
             float(hit["distance"]))
        )
    # 🔴 RAG-01：后置过滤兜底（与 Dense 路径一致）。
    return deletion_visibility.filter_scored(out)


# 从 Milvus 中取出候选文档已有的 Dense 语义向量，
# 交给 MMR 算法计算文档之间的相似度，减少检索结果重复。
def fetch_vectors(
    pks: Sequence[int],
    *,
    user_id: int,
) -> dict[int, list[float]]:
    """按主键批量取回 Dense 向量，返回 pk -> vector。

    用途：
        MMR 需要候选文档的向量来计算文档之间的相似度。
        直接从 Milvus 读取已有向量，避免重新执行 Embedding。

    注意：
        1. 必须使用 user_id 过滤，避免跨用户读取向量。
        2. pks 为空时提前返回，避免构造空的主键过滤表达式。
    """
    # 校验 user_id 是否符合正整数要求
    _require_positive_int("user_id", user_id)

    # 将主键转换为整数、去重并排序
    wanted = sorted({int(pk) for pk in pks})

    # 主键列表为空时，直接返回空字典
    if not wanted:
        return {}

    # 获取向量数据库配置
    config = settings.vectorstore

    # 获取 Milvus 客户端
    client = get_milvus_client()

    # 检查目标集合是否存在
    if not client.has_collection(config.collection_name):
        raise VectorStoreNotReady(
            f"知识库尚未初始化：集合 {config.collection_name!r} 不存在。"
        )

    # 加载 Milvus 集合
    client.load_collection(config.collection_name)

    # 根据用户 ID 和主键列表批量查询向量
    # 🔴 RAG-01：MMR 取向量同样要排除删除中的文档，
    #    否则删除中的块仍会参与去冗余计算并被选进最终结果。
    rows = client.query(
        collection_name=config.collection_name,
        filter=_with_visibility_filter(f"user_id == {user_id} and pk in {wanted}"),
        output_fields=["pk", "vector"],
    )

    # 将查询结果转换为 pk -> vector 字典，跳过空向量
    return {
        int(row["pk"]): row["vector"]
        for row in rows
        if row.get("vector")
    }

