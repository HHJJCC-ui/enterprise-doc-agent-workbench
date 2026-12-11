/**
 * RAG-01 普通文档删除的前端状态与失败处理（纯函数 / 纯常量，不含任何请求逻辑）。
 *
 * 🔴 后端真实契约（app/api/routes/documents.py，RAG-01 之后）：
 *   DELETE /api/v1/documents/{id}
 *     204  删除完成（行已物理删除，无响应体）
 *     404  不存在 / 不属于当前用户        detail = "文档不存在"
 *     409  账号永久删除进行中（fence）     detail = "该账号正在被永久删除，…"
 *     503  删除未完成、已保留可恢复状态     detail = "文档删除未完成，已保留可恢复状态，请稍后重试"
 *   POST /api/v1/documents/{id}/reindex
 *     409  文档正在删除中                  detail = "文档 {id} 正在删除中，不能重新索引"
 *   PUT  /api/v1/documents/{id}
 *     404  文档正在删除中（后端返回 None → 404）
 *
 * 🔴 绝不允许：
 *   · 把 deleting 文档显示成 ready；
 *   · 仅凭前端请求是否成功判断后端是否完成删除（超时 / 响应丢失时后端可能已执行）；
 *   · 把所有 503 都解释成「删除任务已经开始」。
 */

/** 后端 DocumentRead.status 的真实取值。 */
export const DOC_STATUS = Object.freeze({
  READY: "ready",
  PENDING: "pending",
  FAILED: "failed",
  DELETING: "deleting",
});

/** 后端 DELETE 503 的固定 detail（唯一可判为「删除未完成、可重试」的文案）。 */
export const DELETE_INCOMPLETE_DETAIL =
  "文档删除未完成，已保留可恢复状态，请稍后重试";

/** 后端 reindex 409（文档删除中）的 detail 前缀。 */
export const REINDEX_DELETING_PREFIX = "正在删除中，不能重新索引";

/**
 * 归一化文档状态：只识别，绝不提升。
 * 🔴 未知值原样返回，由展示层中性降级 —— 不允许把任何值猜成 ready。
 */
export function normalizeDocumentStatus(status) {
  if (typeof status !== "string") return "";
  return status.trim();
}

/** 该文档是否处于后端持久化的「删除中」状态。 */
export function isDeletingStatus(status) {
  return normalizeDocumentStatus(status) === DOC_STATUS.DELETING;
}

export function isDeletingDoc(doc) {
  return Boolean(doc) && isDeletingStatus(doc.status);
}

/** deleting 文档不可重新索引（后端会 409，前端提前禁用避免无效请求）。 */
export function canReindex(doc) {
  return Boolean(doc) && !isDeletingDoc(doc);
}

/** deleting 文档不可编辑 / 更新（后端会 404）。 */
export function canEdit(doc) {
  return Boolean(doc) && !isDeletingDoc(doc);
}

/**
 * deleting 文档允许再次发起删除 —— 后端删除是幂等的，
 * 重试会走 takeover 并从断点继续（不是新建另一套删除接口）。
 */
export function canDelete(doc) {
  return Boolean(doc);
}

/** 列表 / 详情共用的「是否可执行常规写操作」判据。 */
export function canOperate(doc) {
  return canReindex(doc) && canEdit(doc);
}

/**
 * 是否可以发起一次删除 / 重试请求。
 * 🔴 防重复点击：必须同时有目标文档且当前没有在途的删除请求。
 */
export function canStartDelete(state) {
  return Boolean(state && state.doc && !state.submitting);
}

/* ==================== 删除失败分类 ==================== */

/**
 * 把一次 DELETE 的结果分类。
 *
 * @param {{status?: number, statusText?: string, data?: any, message?: string}} err
 *        ApiError 或同形状对象；成功时传 null / undefined
 * @returns {{kind: string, retryable: boolean, refetch: boolean}}
 *   kind:
 *     deleted        204，删除完成
 *     incomplete     503 且 detail 精确等于后端固定文案 → 删除已开始但未完成，可重试
 *     fenced         409 账号永久删除进行中（文档状态未改变）
 *     not_found      404 文档不存在 / 不属于当前用户
 *     timeout        前端超时（后端可能仍在执行或已完成）
 *     network        连不上后端（后端可能仍在执行或已完成）
 *     aborted        用户主动取消
 *     other_503      其它 503（网关 / 代理 / 其它来源）—— 不得当成「删除已开始」
 *     server_error   其它 5xx
 *     client_error   其它 4xx
 *     unknown        无法识别
 *   refetch: 是否必须重新查询服务端状态（凡是「无法确认后端状态」的都为 true）
 */
export function classifyDeleteFailure(err) {
  if (!err) return { kind: "deleted", retryable: false, refetch: true };

  const status = Number(err.status || 0);
  const statusText = String(err.statusText || "");
  const detail =
    err.data && typeof err.data.detail === "string" ? err.data.detail : "";

  if (status === 0) {
    if (statusText === "TIMEOUT") {
      return { kind: "timeout", retryable: true, refetch: true };
    }
    if (statusText === "ABORTED") {
      return { kind: "aborted", retryable: false, refetch: true };
    }
    return { kind: "network", retryable: true, refetch: true };
  }

  if (status === 404) {
    return { kind: "not_found", retryable: false, refetch: true };
  }

  if (status === 409) {
    return { kind: "fenced", retryable: false, refetch: true };
  }

  if (status === 503) {
    // 🔴 只有 detail 精确匹配后端固定文案，才判为「删除未完成、可重试」。
    //    其它 503（网关 / 代理 / 其它来源）不得被解释成删除任务已经开始。
    if (detail === DELETE_INCOMPLETE_DETAIL) {
      return { kind: "incomplete", retryable: true, refetch: true };
    }
    return { kind: "other_503", retryable: false, refetch: true };
  }

  if (status >= 500) {
    return { kind: "server_error", retryable: false, refetch: true };
  }
  if (status >= 400) {
    return { kind: "client_error", retryable: false, refetch: true };
  }
  return { kind: "unknown", retryable: false, refetch: true };
}

/* ==================== 删除后的展示决策 ==================== */

/**
 * 结合「本次请求结果」与「重新查询到的服务端状态」决定展示。
 *
 * 🔴 决定权在**服务端状态**，不在前端请求是否成功：
 *   超时 / 网络错误 / 503 之后，后端可能已经删完，也可能停在 deleting。
 *
 * @param {{kind: string}} outcome classifyDeleteFailure 的结果
 * @param {{state: "present"|"gone"|"unknown", doc?: object|null}} server
 *        refetchDocumentState() 的结果
 * @returns {{
 *   closeDialog: boolean,
 *   clearDetail: boolean,
 *   reloadList: boolean,
 *   keepRow: boolean,
 *   offerRetry: boolean,
 *   tone: "ok"|"warn"|"bad"|"info",
 *   title: string,
 *   detail: string,
 * }}
 */
export function resolveDeleteOutcome(outcome, server) {
  const kind = (outcome && outcome.kind) || "unknown";
  const state = (server && server.state) || "unknown";
  const serverStatus = state === "present" ? normalizeDocumentStatus(server.doc && server.doc.status) : "";
  const serverDeleting = state === "present" && isDeletingStatus(serverStatus);

  // 服务端确认行已消失 → 删除确实完成（无论前端请求看起来成功还是失败）
  if (state === "gone") {
    return {
      closeDialog: true,
      clearDetail: true,
      reloadList: true,
      keepRow: false,
      offerRetry: false,
      tone: "ok",
      title: "文档已删除",
      detail: "服务端已确认该文档不存在。",
    };
  }

  // 服务端仍是 deleting → 保留记录、展示删除中、提供重试入口
  if (serverDeleting) {
    return {
      closeDialog: true,
      clearDetail: false,
      reloadList: true,
      keepRow: true,
      offerRetry: true,
      tone: "warn",
      title: "删除未完成，可重试",
      detail:
        kind === "incomplete"
          ? "后端已记录删除中状态，但向量或数据尚未清理完成；文档已不可检索，可稍后重试。"
          : "服务端显示该文档仍处于删除中；文档已不可检索，可稍后重试。",
    };
  }

  // 服务端状态未知（重新查询也失败）→ 不移除记录，如实报错
  if (state === "unknown") {
    return {
      closeDialog: false,
      clearDetail: false,
      reloadList: false,
      keepRow: true,
      offerRetry: kind === "timeout" || kind === "network" || kind === "incomplete",
      tone: "bad",
      title: "无法确认删除结果",
      detail: "删除请求未成功，且重新查询文档状态也失败；请稍后刷新页面确认。",
    };
  }

  // 服务端文档存在且不是 deleting
  if (kind === "deleted") {
    // 204 之后仍能查到 → 极端竞态（并发重新创建 / 读到旧副本），如实展示
    return {
      closeDialog: true,
      clearDetail: false,
      reloadList: true,
      keepRow: true,
      offerRetry: false,
      tone: "warn",
      title: "删除结果与预期不一致",
      detail: "删除请求返回成功，但服务端仍能查到该文档；已按服务端最新状态展示。",
    };
  }

  if (kind === "fenced") {
    return {
      closeDialog: false,
      clearDetail: false,
      reloadList: true,
      keepRow: true,
      offerRetry: false,
      tone: "bad",
      title: "无法删除",
      detail: "该账号正在被永久删除，文档删除已被拒绝；文档状态未改变。",
    };
  }

  if (kind === "not_found") {
    return {
      closeDialog: true,
      clearDetail: true,
      reloadList: true,
      keepRow: false,
      offerRetry: false,
      tone: "info",
      title: "文档已不存在",
      detail: "服务端返回 404：该文档不存在或不属于当前账号。",
    };
  }

  // 其它 503 / 5xx / 4xx：按真实错误展示，不误导为「删除已开始」
  return {
    closeDialog: false,
    clearDetail: false,
    reloadList: true,
    keepRow: true,
    offerRetry: false,
    tone: "bad",
    title: "删除失败",
    detail: "服务端未确认删除，文档状态未进入删除中；请按错误提示处理。",
  };
}

/** 状态筛选下拉的可选项（与后端真实取值一致）。 */
export const STATUS_FILTER_OPTIONS = Object.freeze([
  { value: "all", label: "全部状态" },
  { value: DOC_STATUS.READY, label: "可检索" },
  { value: DOC_STATUS.PENDING, label: "待索引" },
  { value: DOC_STATUS.FAILED, label: "索引失败" },
  { value: DOC_STATUS.DELETING, label: "删除中" },
]);

/* ==================== FE-03：reindex 在途提示 ==================== */

/**
 * 已有 reindex 在途时，为「本次没有启动索引」生成明确、可展示的说明。
 *
 * 🔴 修复前 `reindexOne` 发现 `reindexingId !== null` 就静默 return：
 *    新上传的文件看起来"已上传"，用户不知道索引根本没开始。
 * 🔴 文案只陈述事实：本次**未开始**，等待在途任务完成后手动重试；
 *    绝不写成"已开始 / 索引中"，也不伪造排队。
 */
export function resolveReindexBusy({ requestedId, runningId, requestedTitle = "" } = {}) {
  const running = String(runningId);
  const requested = String(requestedId);
  return {
    status: "busy",
    runningId: running,
    message:
      `#${running} 正在建立索引，#${requested} 本次未开始；` +
      `请等待 #${running} 完成后对 #${requested} 点击「重新索引」`,
    feedback: {
      tone: "warn",
      docId: requestedId,
      docTitle: requestedTitle,
      title: "索引尚未开始",
      detail: `#${running} 的索引任务正在进行；完成后请对 #${requested} 点击「重新索引」`,
    },
  };
}

/**
 * 是否允许发起一次 reindex（组件与测试共用的唯一判定）。
 *
 * @param {{runningId?: number|string|null, doc?: object}} input
 * @returns {{action: "start"|"busy"|"deleted", message?: string, feedback?: object, runningId?: string}}
 */
export function planReindexStart({ runningId = null, doc } = {}) {
  // 在途任务优先：无论点的是不是同一个文档，都不得再发一次请求。
  if (runningId !== null && runningId !== undefined) {
    return { action: "busy", ...resolveReindexBusy({
      requestedId: doc && doc.id,
      runningId,
      requestedTitle: (doc && doc.title) || "",
    }) };
  }
  if (!canReindex(doc)) {
    return {
      action: "deleted",
      message: `#${doc && doc.id} 处于删除中状态，不能重新索引`,
    };
  }
  return { action: "start" };
}
