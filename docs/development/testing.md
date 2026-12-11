# 测试说明

> 本文命令与仓库实际配置（`backend/pytest.ini`、`frontend/package.json`）一致。
> 测试代码本身不在文档同步范围内修改。

## 1. 后端测试

### 1.1 约定

- 根目录：`backend/tests`（`pytest.ini` 里 `testpaths = tests`，`pythonpath = .`）；
- 默认只跑非集成测试（`pytest.ini` 的 `addopts = -m "not integration" -q --strict-markers`）；
- `integration` 标记：需要真实 MySQL / 子进程 / 本地 HTTP 服务的测试；
- 显式传 `-m` 时需加 `-o addopts=` 覆盖 ini 里的默认值，否则统计会被默认过滤。

### 1.2 单元测试

```bash
cd backend
python -m pytest tests/unit -o addopts= -q
```

覆盖：AUTH-01/02/05、SEC-07、RAG-01/02/03、MCP-01/02/03、AGT-01~05、DEL-01~06、
FE 前端纯逻辑对应后端契约、`/chat/simple`、Skills、上传契约等（共 1869 项，见
「最近一次全量回归」）。

### 1.3 集成测试（需要真实 MySQL）

```bash
cd backend
# 基础集成（不含破坏性/一致性专项）
python -m pytest tests/integration -m integration -o addopts= -q

# 破坏性与一致性专项需要显式开关（不设置时相关用例会被 skip）：
#   ADMIN_DELETION_TEST=1     管理员永久删除真实隔离库演练
#   ADMIN_CONCURRENCY_TEST=1  管理员并发保护
#   COLLATION_TEST=1          checkpoint collation 变体
#   RAG01_DELETION_TEST=1     文档删除一致性隔离库演练
#   DEL_CONSISTENCY_TEST=1    账号删除一致性隔离库演练
```

PowerShell 设置环境变量示例：

```powershell
$env:ADMIN_DELETION_TEST="1"; $env:DEL_CONSISTENCY_TEST="1"
python -m pytest tests/integration -m integration -o addopts= -q
Remove-Item Env:ADMIN_DELETION_TEST; Remove-Item Env:DEL_CONSISTENCY_TEST
```

> 集成测试使用**隔离测试库**（本机为 `ai_project_del_test`），不得指向真实业务库。

### 1.4 最近一次全量回归

| 日期 | 命令 | 结果 |
|---|---|---|
| 2026-12-11（最新） | `python -m pytest tests/unit -o addopts= -q`（未设 `AI_PROJECT_AUDIT_DATA`） | **1875 passed / 7 skipped / 0 failed**，exit 0（7 项为依赖外部真实数据集的用例，见 §3） |
| 2026-12-11 | `python -m pytest tests/unit/test_eval_external_resource.py -o addopts= -q` | 13 passed / 0 failed，exit 0 |
| 2026-12-10 | `python -m pytest tests/unit` | 1869 passed / 0 failed / 0 error / 0 skipped，exit 0 |
| 2026-12-10 | `python -m pytest tests/integration -m integration`（5 开关全开） | 59 collected / 57 passed / 2 skipped / 0 failed，exit 0 |

> 集成测试本轮**未重跑**（需要真实外部服务，且不在本轮范围）；上表 2026-12-10 行为历史结果。

## 2. 前端测试（Node 断言，无需浏览器）

`frontend/tests/` 下 8 个零依赖断言脚本，直接 `node` 运行：

```bash
cd frontend
node tests/extensions.check.mjs          # MCP/Skill 扩展纯逻辑（24 项）
node tests/admin.check.mjs               # 管理页纯逻辑（11 项）
node tests/apiOrigin.check.mjs           # FE-01 可信 Origin（23 项）
node tests/confirm.check.mjs             # 确认卡片纯逻辑（24 项）
node tests/confirmLifecycle.check.mjs    # FE-02 确认请求生命周期（12 项）
node tests/documentDeletion.check.mjs    # RAG-01 删除状态与重试（39 项）
node tests/reindexBusy.check.mjs         # FE-03 reindex 在途反馈（9 项）
node tests/authSync.check.mjs            # FE-04 跨标签页同步（11 项）
```

`package.json` 提供三个快捷脚本（其余用 `node tests/<name>` 直跑）：

```bash
npm run test:extensions
npm run test:admin
npm run test:documents
```

构建校验：

```bash
npm run build
```

## 3. 外部测试资源（`AI_PROJECT_AUDIT_DATA`）

仓库**不附带**以下两类外部数据，使用者需自行准备并通过环境变量
`AI_PROJECT_AUDIT_DATA=<外部数据目录>` 指定目录：

| 依赖外部数据的对象 | 目录内期望的文件 | 未配置时 | 已配置但缺失 / 非法 |
|---|---|---|---|
| 真实 Gold / 运行时快照数据集（`test_judge_gold_loader.py`、`test_judge_snapshot_linker.py`、`test_judge_batch_runner.py`、`test_collect_gold_snapshots.py` 共 7 个用例） | `implement-evidence-gate-stage14/01_GoldDataset_v2_final.jsonl`、`implement-evidence-gate-stage16E-2/_runtime_snapshots/rag_evidence_snapshots.jsonl` | 相关用例 **SKIP**（带明确原因，不计入通过数量） | 用例 FAIL |
| 多页 PDF 样本（`scripts/check_split.py` 第 7 项；`scripts/run_eval.py` 中 `expect_source = rag-architecture.pdf` 的评测用例） | `rag-architecture.pdf`（或 `<目录>/sample/rag-architecture.pdf`） | 第 7 项 **SKIP**；相关评测用例 **SKIP**（写入输出 JSON 的 `external_resource.skipped_cases`，不计入指标） | **FAIL**（`check_split` 退出码 1；`run_eval` 直接返回 1） |

**为什么仓库没有附带该 PDF**：`backend/data/sample/rag-architecture.pdf` 的版权来源
无法确认（无作者/版权元数据，源 HTML 不在仓库内），因此**不纳入公开发布**
（见根 `.gitignore`）。具备合法使用权的使用者请自行准备同名多页 PDF 并放入
`AI_PROJECT_AUDIT_DATA` 指向的目录。

配置与运行示例（PowerShell）：

```powershell
$env:AI_PROJECT_AUDIT_DATA="D:\my-audit-data"     # 目录内放上述文件
python -m pytest tests/unit -o addopts= -q        # 7 个真实数据集用例将执行而非跳过
python -m scripts.check_split                     # 第 7 项执行 PDF 验证
python -m scripts.run_eval --testset data/eval/rag_testset_v2.json
Remove-Item Env:AI_PROJECT_AUDIT_DATA
```

> 🔴 跳过**不等于**验证通过：脚本与评测输出都会显式标注 SKIP 及原因，
> 被跳过的用例不计入通过数量，也不计入评测指标。

## 4. 已知边界

1. 前端**没有组件级测试框架**：UI 行为靠纯逻辑断言 + 构建校验 + 手工浏览器验收；
   自动化浏览器 E2E 未建立（`NOT_RUN`）。
2. 部分 MCP HTTP 测试会在本机起临时 HTTP 服务，高负载机器可能偶发超时，重跑即可。
3. 真实外部系统（Redis / Milvus / LLM / MCP Server / 网关）联调未在自动化测试中覆盖，
   对应项在安全文档中标记 `NOT_RUN`，**不视为已验证**。
