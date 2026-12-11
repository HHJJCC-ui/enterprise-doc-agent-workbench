# 数据库说明

## 1. 概览

| 项 | 值 |
|---|---|
| 数据库 | MySQL 8（本地默认 `127.0.0.1:3306` / 库 `ai_project`） |
| 字符集/排序规则 | `utf8mb4` / `utf8mb4_0900_ai_ci`（checkpoint 表的硬要求） |
| 迁移工具 | Alembic（`backend/alembic`） |
| 业务表 | 由 12 个 Alembic 迁移管理 |
| checkpoint 表 | 4 张（`checkpoints` / `checkpoint_blobs` / `checkpoint_writes` / `checkpoint_migrations`），由 `AIOMySQLSaver.setup()` 启动时幂等创建，**不在 Alembic 管理范围** |

## 2. 迁移链（head = `9d4e2f7a1c63`）

```
c540bbb69cd9 initial_documents
 └─ e63fb59d7567 documents.status
     └─ ea3e1c575d53 initial_users
         └─ 40a40abcc752 documents.user_id
             └─ d2656b4708dd document_index_status
                 └─ 8085946370dd document mediumtext + storage_path
                     └─ 019dc1fdb82a conversations
                         └─ 65cea296c180 agent_requests + thread_execution
                             └─ a28ae26f0e1b 加宽执行状态列
                                 └─ b7f1c3d9e2a4 users.is_admin / is_active
                                     └─ f3c8a91d6e24 user_deletions（永久删除任务留痕）
                                         └─ 9d4e2f7a1c63 documents 删除状态机（deleting/version/delete_token）
```

## 3. 业务表与模型对应

| 表 | 模型（`app/models/`） | 关键字段（与安全机制相关） |
|---|---|---|
| users | User | `is_admin` / `is_active`（停用） |
| documents | Document | `status`（pending/ready/failed/**deleting**）、`version`、`delete_token`（RAG-01 删除 CAS） |
| conversations | Conversation | 会话归属 `user_id` |
| agent_requests | AgentRequest | `status`（processing/awaiting_confirmation/completed/failed/**recovery_required**）、`owner_id`、`version`、`lease_expires_at`（AGT-01/02） |
| thread_execution | ThreadExecution | `status`、`active_request_id`、`owner_id`、`version`（同会话串行） |
| user_deletions | UserDeletion | `status`/`stage`/`payload`/`owner_token`/`last_error`、生成列 `active_lock`（DEL-01/03/05 留痕与重试） |

## 4. 常用命令（在 `backend/` 下执行）

```bash
python -m alembic upgrade head    # 升级到最新
python -m alembic downgrade -1    # 回滚一步
python -m alembic current         # 当前版本
python -m alembic check           # 模型与库结构一致性检查
```

## 5. 注意事项

1. **真实库升级前先备份**；本项目文档撰写时未对任何生产库执行迁移。
2. `user_deletions` 无外键指向 `users`：用户行被物理删除后任务记录必须继续存在
   （唯一持久化恢复依据）；`active_lock` 生成列保证「一个用户最多一个未完成任务」。
3. checkpoint 表若 collation 不是 `utf8mb4_0900_ai_ci`，`json_table` 的 channel 列
   会报 1267 —— Docker Compose 已显式配置，本地建库命令见 setup.md。
4. 迁移只依赖数据库连接信息（`app/db/migration_config.py` 已与模型密钥解耦），
   不需要任何 LLM / Embedding / Reranker Key。
