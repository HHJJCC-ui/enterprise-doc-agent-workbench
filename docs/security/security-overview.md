# 安全机制总览

> 本文只描述代码中**确实存在、且有测试覆盖**的机制；每项都注明验证状态。
> 「真实外部系统联调」与「已知限制」见 [known-limitations.md](known-limitations.md)。
> 历史专项证据见各轮审计报告（不在本仓库内，仅结论收录于收尾总报告）。

## 1. AUTH / SEC

| 编号 | 机制（实际作用，非夸大承诺） | 测试 |
|---|---|---|
| AUTH-01 | 登录/注册失败限流：账号维度（默认 5 次/300s）+ IP 维度（20 次/300s）双独立计数，超限 429，冷却后自动恢复；计数键存 SHA-256 摘要；Redis 不可用可退回进程内计数（重启清零，可配置关闭） | `test_auth01_login_rate_limit.py` |
| AUTH-02 | CORS 白名单：默认空 = 不允许任何跨域；`*` 在配置校验期直接报错；凭据 + 显式来源强校验 | `test_auth02_cors.py` |
| AUTH-05 | 注册时间差缓解：先哈希再查重（弱化用户名枚举时间差）+ 注册并入限流 | 相关路由测试 |
| SEC-07 | 安全响应头：HSTS（仅 HTTPS 请求，不信任可伪造的 X-Forwarded-Proto）、X-Content-Type-Options、Referrer-Policy 等；最外层中间件覆盖含异常的响应 | `test_sec07_security_headers.py` |

## 2. RAG

| 编号 | 机制 | 测试 |
|---|---|---|
| RAG-01 | 文档删除状态机：`deleting` 状态 + `version`/`delete_token` CAS；先删向量后删行，中断可恢复；删除期间检索隔离（内存注册表 + 启动从库同步 + 检索后置过滤） | `test_rag01_*`（3 文件）+ 集成 |
| RAG-02 | 无证据确定性拒答：NO_DOCS / 空正文 / 全部被过滤 → `refused_no_evidence` 固定话术，不调模型、不引用任何文档；**硬编码执行，不依赖配置开关**（不存在"配置缺失静默降级为关闭"） | `test_rag02_no_evidence_refusal.py` |
| RAG-03 | 不可信检索上下文隔离：检索上下文与文档目录隔离、来源白名单、不可信内容不注入生成链路 | `test_rag03_untrusted_context_boundary.py` |

## 3. MCP

| 编号 | 机制 | 测试 |
|---|---|---|
| MCP-01 | STDIO 命令安全：管理接口新增需运维预登记完整 argv 前缀白名单（绝对路径、非软链、不含 `..`、钉死包/脚本）；默认空白名单 = 拒绝 | `test_mcp01_stdio_argv_hardening.py` |
| MCP-02 | 工具参数 Schema 校验 + 人工审批：外部 annotations 不信任；参数按本地 Schema 校验；策略 ALLOWED/CONFIRM/BLOCKED；CONFIRM 需用户在确认卡片批准 | `test_mcp02_argument_schema.py` 等 |
| MCP-03 | 可信描述 + Schema 清理 + 审批指纹：工具描述只信本地可信源；调用前用 arguments_hash + 定义指纹复核「要执行的仍是当初审批的那个调用」；指纹漂移 → 409 拒绝 | `test_mcp03_*`（2 文件） |
| 附加 | SSRF 防护（私网/元数据拦截、拒绝 userinfo、不跟随重定向、DNS 解析校验）；HTTP SSE 总时限 120s；Session 404 不自动重放；配置损坏 fail-closed | `test_mcp_ssrf.py` 等 |

## 4. AGT

| 编号 | 机制 | 测试 |
|---|---|---|
| AGT-01 | 任务结算 fencing：`complete/fail/cancel_pending` 全部条件 UPDATE（owner+version）；旧执行者/旧版本结算一律失败；任何路径最多结算一次 | `test_agt01_fenced_settlement.py` |
| AGT-02 | 陈旧 processing 恢复：租约过期 + 同 request_id → CAS 接管（owner_token+version）继续执行；不同请求遇陈旧占用 → 冻结 `recovery_required` 不重跑；未过期（含一次心跳延迟）绝不接管；租约缺失 fail closed；停用/删除中账号不恢复 | `test_agt02_stale_processing_recovery.py` |
| AGT-03 / AUTH-06 | `/chat/confirm` thread 归属校验：只允许会话当前 owner 确认；防跨用户/跨会话确认 | `test_chat_confirm_route.py` 等 |
| AGT-04 | 停用用户工具执行限制：工具执行前重查 `is_active`（不信任闭包捕获的 user_id）；普通停用 fence 与永久删除 fence 互不解除 | `test_agt04_deactivated_user_tools.py` |
| AGT-05 | SSE 心跳：`: ping` 注释帧（默认 15s，可配置）；不改变业务事件结构、不进入答案；生产者/消费者队列不吞 token；断开/异常时清理后台任务 | `test_agt05_sse_heartbeat.py` |

## 5. DEL

| 编号 | 机制 | 测试 |
|---|---|---|
| DEL-01 | 账号删除三段一致性：A 隔离提交 → B 外部清理逐段提交 → C 物理删除提交；owner_token 贯穿；失败留痕可从失败阶段重试 | `test_admin_account_deletion.py` 等 + 集成 |
| DEL-02 | claim/claim_resume/cancel_pending 在 `write_gate.acquire_async` 许可内执行；gate 关闭后无法再获得执行许可；异常/取消正确释放 permit | `test_del02_claim_write_gate.py` |
| DEL-03 | 取消留痕：`CancelledError` → shield + 5s 边界写失败记录后重新抛出；留痕 CAS 带 owner_token；未完成保持 fence/gate 关闭（fail closed） | `test_del03_cancellation_lifecycle.py` |
| DEL-04 | 删除流程锁定读（`FOR UPDATE`）：读-改-写竞态收敛 | `test_deletion_phase4_hardening.py` |
| DEL-05 | checkpoint 扫描 fail closed：`ThreadScanResult` 区分「成功且空/成功且有/无法确认」；扫描失败 → `_CheckpointScanFailed`，不标 completed、不进 C 段 | `test_del05_checkpoint_scan_fail_closed.py` |
| DEL-06 | 单实例锁断线恢复：`IS_USED_LOCK==CONNECTION_ID` 每次核对；断线丢弃旧连接、退避重连重抢；释放前核对持有者；删除 A/B/C 段前复查领导权 | `test_del06_instance_lock_recovery.py` + `test_p5_cross_stage_links.py` |

## 6. FE

| 编号 | 机制 | 测试 |
|---|---|---|
| FE-01 | API Origin 白名单：可信集合 = 页面自身 origin ∪ VITE_API_BASE ∪ VITE_API_TRUSTED_ORIGINS（仅构建期配置）；不可信 origin 请求根本不会发出（JWT 不外泄）；`?api=` 已彻底移除 | `apiOrigin.check.mjs`（23 项） |
| FE-02 | confirmToolCall 请求生命周期：lifecycle.begin + AbortSignal；卸载/停止中止真实 fetch；旧请求迟到帧/结果不写新状态；取消不伪装成「服务端一定未执行」；409 如实提示冲突 | `confirmLifecycle.check.mjs`（12 项） |
| FE-03 | reindex 在途反馈：在途/删除中一律不启动且给出「索引尚未开始」明确提示；不重复发请求；不谎报已开始 | `reindexBusy.check.mjs`（9 项） |
| FE-04 | 多标签页同步：storage 事件纯判定（ignore/logout/revalidate）；只依据「令牌是否存在」，不读取/转发令牌值；无关 key、sessionStorage 忽略；无事件循环 | `authSync.check.mjs`（11 项） |

## 7. 验证状态口径

- `TEST_VERIFIED`：对应专项测试通过（文件见上表）；
- `INTEGRATION_VERIFIED`：隔离 MySQL 环境已验证（DEL 系列、确认端到端等）；
- 真实 MySQL 空闲超时 / Redis / Milvus / LLM / MCP Server / 网关 / 浏览器 E2E：
  均为 `NOT_RUN`，见 [known-limitations.md](known-limitations.md)。
