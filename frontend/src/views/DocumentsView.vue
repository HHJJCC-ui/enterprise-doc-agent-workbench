<script setup>
/**
 * 文档管理 —— ZHISHU Enterprise Document Workspace
 *
 * 真实调用（契约完全不变）：
 *   GET    /api/v1/documents?skip=0&limit=50  列表（裸数组，无 total）
 *   POST   /api/v1/documents                  新建
 *   GET    /api/v1/documents/{id}             详情
 *   PUT    /api/v1/documents/{id}             编辑
 *   DELETE /api/v1/documents/{id}             删除（204）
 *   POST   /api/v1/documents/upload           multipart，字段名 file
 *   POST   /api/v1/documents/{id}/reindex     → 200 IngestResult
 *
 * 🔴 DocumentRead 只有 id / title / content / created_at / status / status_detail：
 *    没有 file_type / size，所以不展示文件大小、不伪造占用统计；类型标签由 title
 *    扩展名「前端推断」并明确标注，且只覆盖后端真实支持的 7 种扩展名。
 * 🔴 状态为 pending / ready / failed / deleting（RAG-01 新增）；
 *    未知值中性降级，不默认成功。
 * 🔴 重新索引业务失败 = HTTP 200 + status="failed"，必须看响应字段。
 * 🔴 删除必须等后端结果再刷新，绝不本地先删；后端会同步清理向量与磁盘文件。
 * 🔴 RAG-01：删除未完成时后端返回 503 且文档已持久化为 deleting；
 *    前端**必须重新查询服务端状态**再决定展示，不能只看本次请求是否成功
 *    （超时 / 响应丢失时后端可能已经执行）。
 * 🔴 列表无 total / 服务端搜索 / 服务端分页；搜索、筛选、分页全部是本地处理，
 *    且只作用于已加载的这批真实文档（接口一次最多 50 篇）。
 * 🔴 上传无字节级进度事件：只展示真实的「上传 → 建立索引」两阶段，不伪造百分比。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";

import { api, ApiError } from "@/api/client";
import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import BaseInput from "@/components/BaseInput.vue";
import DocumentEmptyState from "@/components/DocumentEmptyState.vue";
import DocumentItem from "@/components/DocumentItem.vue";
import DocumentUpload from "@/components/DocumentUpload.vue";
import EmptyState from "@/components/EmptyState.vue";
import LoadingState from "@/components/LoadingState.vue";
import PageHeader from "@/components/PageHeader.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { dismissToast, toast } from "@/composables/useToast";
import { currentUser } from "@/composables/useAuth";
import { statusMetaOf, typeKeyOf } from "@/utils/documentMeta";
import {
  STATUS_FILTER_OPTIONS,
  canEdit,
  canReindex,
  canStartDelete,
  classifyDeleteFailure,
  isDeletingDoc,
  planReindexStart,
  resolveDeleteOutcome,
} from "@/utils/documentDeletion";
import { formatDateTime, formatMs, prettyJson } from "@/utils/format";

const PAGE_SIZE = 10;
const LIST_LIMIT = 50; // 与 client.js listDocuments 默认值一致
const UPLOAD_ACCEPT = ".txt,.md,.markdown,.pdf,.docx,.html,.htm";
const UPLOAD_MAX_MIB = 20;
const SUPPORTED_TEXT = "TXT · MD · MARKDOWN · PDF · DOCX · HTML · HTM";

// 连续操作只保留本页最新一条提示，避免 Toast 堆叠遮挡工作区（仅按 id 移除本页消息）。
let lastToastId = null;
function notify(type, title, desc = "") {
  if (lastToastId !== null) dismissToast(lastToastId);
  lastToastId = toast(type, title, desc);
}

/* ---------------- 列表（真实接口） ---------------- */

const docs = ref([]);
const listState = ref("loading"); // loading | ok | error
const listMeta = ref(null);
const listError = ref("");
let listSeq = 0;

/**
 * silent = 操作后的静默刷新：保留旧列表直到新数据返回，避免骨架闪烁与页面抖动。
 * 首次加载 / 手动刷新 / 错误重试仍显示真实加载态。
 */
async function loadList({ silent = false } = {}) {
  const seq = ++listSeq;
  if (!silent) listState.value = "loading";
  listError.value = "";

  try {
    const res = await api.listDocuments({ skip: 0, limit: LIST_LIMIT });
    if (seq !== listSeq) return;
    docs.value = Array.isArray(res.data) ? res.data : [];
    listMeta.value = { status: res.status, ms: res.ms, count: docs.value.length };
    listState.value = "ok";
  } catch (err) {
    if (seq !== listSeq) return;
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    docs.value = [];
    listMeta.value = null;
    listError.value = `${e.message}${e.url ? `\n${e.url}` : ""}`;
    listState.value = "error";
    notify("bad", "列表加载失败", e.message);
  }
}

/* ---------------- 本地搜索 / 筛选 / 分页（基于已加载的真实数据） ---------------- */

const search = ref("");
const statusFilter = ref("all");
const typeFilter = ref("all");
const page = ref(1);

/** 只提供真实存在于当前数据里的类型选项，不凭空列出后端不存在的类型。 */
const availableTypes = computed(() => {
  const set = new Set();
  for (const d of docs.value) {
    const k = typeKeyOf(d.title);
    if (k) set.add(k);
  }
  return [...set].sort();
});

const filteredDocs = computed(() => {
  const kw = search.value.trim().toLowerCase();
  return docs.value.filter((d) => {
    if (statusFilter.value !== "all" && d.status !== statusFilter.value) return false;
    if (typeFilter.value !== "all" && typeKeyOf(d.title) !== typeFilter.value) return false;
    if (kw && !String(d.title || "").toLowerCase().includes(kw)) return false;
    return true;
  });
});
const hasFilters = computed(() =>
  Boolean(search.value.trim()) || statusFilter.value !== "all" || typeFilter.value !== "all");
const totalPages = computed(() => Math.max(1, Math.ceil(filteredDocs.value.length / PAGE_SIZE)));
const pagedDocs = computed(() => {
  const p = Math.min(page.value, totalPages.value);
  return filteredDocs.value.slice((p - 1) * PAGE_SIZE, p * PAGE_SIZE);
});
const visiblePages = computed(() => {
  const total = totalPages.value;
  const cur = Math.min(page.value, total);
  const start = Math.max(1, Math.min(cur - 2, total - 4));
  const end = Math.min(total, start + 4);
  return Array.from({ length: Math.max(0, end - start + 1) }, (_, i) => start + i);
});
function gotoPage(p) {
  page.value = Math.max(1, Math.min(p, totalPages.value));
}
function onFilterChange() {
  page.value = 1;
}
function clearFilters() {
  search.value = "";
  statusFilter.value = "all";
  typeFilter.value = "all";
  onFilterChange();
}

/* ---------------- 详情（真实 GET /{id}） ---------------- */

const selectedId = ref(null);
const detail = reactive({ state: "placeholder", doc: null, meta: null, error: "", code: "" });
let detailSeq = 0;

function showDetailPlaceholder() {
  detail.state = "placeholder";
  detail.doc = null;
  detail.meta = null;
  detail.error = "";
  detail.code = "";
}
async function loadDetail(id) {
  const seq = ++detailSeq;
  selectedId.value = id;
  detail.state = "loading";
  try {
    const res = await api.getDocument(id);
    if (seq !== detailSeq) return;
    detail.doc = res.data;
    detail.meta = { status: res.status, statusText: res.statusText, ms: res.ms, url: res.url };
    detail.state = "ok";
  } catch (err) {
    if (seq !== detailSeq) return;
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    detail.error = e.message;
    detail.code = `${e.url}${e.status ? `  →  ${e.status} ${e.statusText}` : ""}`;
    detail.state = "error";
    notify("bad", `加载文档 #${id} 失败`, e.message);
  }
}
const lookupId = ref("");
function onLookup() {
  const raw = String(lookupId.value).trim();
  if (!raw) {
    notify("warn", "请输入文档 ID");
    return;
  }
  loadDetail(raw);
}

/* ---------------- 新建 / 编辑（POST / PUT，功能保留） ---------------- */

const form = reactive({
  open: false, mode: "create", id: null, title: "", content: "",
  errTitle: "", errContent: "", submitErr: "", submitting: false,
});
const formIsEdit = computed(() => form.mode === "edit");

function openCreate() {
  Object.assign(form, {
    open: true, mode: "create", id: null, title: "", content: "",
    errTitle: "", errContent: "", submitErr: "", submitting: false,
  });
}
function openEdit(doc) {
  // 🔴 RAG-01：删除中的文档不可编辑（后端会 404），前端提前拦截。
  if (!canEdit(doc)) {
    notify("warn", "文档正在删除中", `#${doc.id} 处于删除中状态，不能编辑`);
    return;
  }
  Object.assign(form, {
    open: true, mode: "edit", id: doc.id, title: doc.title ?? "", content: doc.content ?? "",
    errTitle: "", errContent: "", submitErr: "", submitting: false,
  });
}
function closeForm() {
  form.open = false;
}
async function submitForm() {
  const title = form.title.trim();
  const content = form.content.trim();
  form.errTitle = !title ? "标题不能为空" : title.length > 100 ? "标题不能超过 100 字" : "";
  form.errContent = !content ? "正文不能为空" : "";
  form.submitErr = "";
  if (form.errTitle || form.errContent) {
    notify("warn", "请先修正表单", form.errTitle || form.errContent);
    return;
  }
  form.submitting = true;
  try {
    const res = formIsEdit.value
      ? await api.updateDocument(form.id, { title, content })
      : await api.createDocument({ title, content });
    closeForm();
    notify("ok", formIsEdit.value ? "文档已更新" : "文档创建成功", `HTTP ${res.status} · id = ${res.data.id}`);
    await loadList({ silent: true });
    loadDetail(res.data.id);
    lookupId.value = res.data.id;
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    form.submitErr = e.message;
    notify("bad", formIsEdit.value ? "更新失败" : "创建失败", e.message);
  } finally {
    form.submitting = false;
  }
}

/* ---------------- 删除（确认 → 真实 DELETE → 重新查询服务端状态） ---------------- */

const del = reactive({ open: false, doc: null, submitting: false, error: "", retry: false });
const deletingId = ref(null);

function openDelete(doc) {
  del.open = true;
  del.doc = doc;
  del.submitting = false;
  del.error = "";
  // 🔴 删除中的文档再次发起删除 = 重试（后端幂等，走同一个 DELETE 接口）。
  del.retry = isDeletingDoc(doc);
}
function closeDelete() {
  if (del.submitting) return; // 删除进行中不允许关闭，避免状态错乱
  del.open = false;
  del.doc = null;
  del.error = "";
  del.retry = false;
}

/**
 * 重新查询服务端文档状态。
 * 🔴 这是判断「后端是否真的删完」的唯一依据 —— 不能只看本次请求是否成功。
 */
async function refetchDocumentState(id) {
  try {
    const res = await api.getDocument(id);
    return { state: "present", doc: res.data };
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    if (e.status === 404) return { state: "gone", doc: null };
    return { state: "unknown", doc: null, error: e.message };
  }
}

async function confirmDelete() {
  const doc = del.doc;
  // 🔴 防止重复提交 / 短时间重复点击（同一时刻只允许一个在途删除请求）
  if (!canStartDelete(del)) return;
  del.submitting = true;
  del.error = "";
  deletingId.value = doc.id;

  let requestError = null;
  try {
    await api.deleteDocument(doc.id);
  } catch (err) {
    requestError = err instanceof ApiError ? err : new ApiError(String(err && err.message));
  }
  const outcome = classifyDeleteFailure(requestError);

  // 🔴 无论本次请求成功还是失败，都必须重新查询服务端状态再决定展示：
  //    超时 / 响应丢失 / 503 之后，后端可能已经删完，也可能停在 deleting。
  const server = await refetchDocumentState(doc.id);
  const decision = resolveDeleteOutcome(outcome, server);

  if (decision.closeDialog) {
    del.open = false;
    del.doc = null;
    del.retry = false;
  } else {
    // 弹窗保留：展示后端真实错误，不误导用户
    del.error = requestError ? requestError.message : decision.detail;
  }

  if (decision.clearDetail && String(selectedId.value) === String(doc.id)) {
    selectedId.value = null;
    showDetailPlaceholder();
  }

  notify(decision.tone, decision.title, decision.detail);

  if (decision.reloadList) await loadList({ silent: true });
  if (
    decision.keepRow
    && String(selectedId.value) === String(doc.id)
    && server.state === "present"
  ) {
    loadDetail(doc.id);
  }

  del.submitting = false;
  deletingId.value = null;
}

/* ---------------- 上传（真实两阶段，无伪造进度） ---------------- */

const uploadPanel = ref(null);
const upload = reactive({
  submitting: false, stage: 0, name: "", error: "", lastResult: null,
});

function triggerUpload() {
  uploadPanel.value?.pickFile();
}
function onUploadReject(msg) {
  upload.error = msg;
  upload.name = "";
  upload.lastResult = null;
  notify("warn", "无法上传", msg);
}
function dismissUploadError() {
  upload.error = "";
  upload.name = "";
}
function dismissUploadResult() {
  upload.lastResult = null;
}

/** 上传（只入库、返回 pending）→ 真实刷新列表 → 自动重新索引。两步都分别反馈。 */
async function runUpload(file) {
  if (upload.submitting) return; // 防止重复提交
  upload.submitting = true;
  upload.stage = 1;
  upload.name = file.name;
  upload.error = "";
  upload.lastResult = null;
  reindexFeedback.value = null;

  let doc = null;
  try {
    const res = await api.uploadDocument(file);
    doc = res.data;
    // 只记录上传瞬间的真实事实；索引结果另由 reindexFeedback 依据 IngestResult 展示，
    // 不把 pending 状态固化成过时的成功文案。
    upload.lastResult = { id: doc.id, title: doc.title };
    notify("ok", "上传成功", `${doc.title} → #${doc.id}（HTTP ${res.status}）`);
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    upload.error = e.message; // 保留文件信息与真实错误，不清空 upload.name
    upload.submitting = false;
    upload.stage = 0;
    notify("bad", "上传失败", e.message);
    return;
  }

  upload.stage = 2;
  await loadList({ silent: true });
  try {
    const outcome = await reindexOne(doc, { silentStart: true });
    // 🔴 FE-03：新文件已入库，但上一轮索引仍在途 → 明确展示"未开始"，
    //    不谎报已索引，也不重复发送 reindex 请求。
    if (outcome && outcome.status === "busy") {
      reindexFeedback.value = { ...outcome.feedback, docTitle: doc.title };
      notify("warn", "索引尚未开始", outcome.message);
    }
    await loadDetail(doc.id);
    lookupId.value = doc.id;
  } finally {
    upload.submitting = false;
    upload.stage = 0;
    upload.name = "";
  }
}

/* ---------------- 重新索引（HTTP 200 不等于业务成功） ---------------- */

const reindexingId = ref(null);
const reindexFeedback = ref(null);

async function reindexOne(doc, { silentStart = false } = {}) {
  // 🔴 FE-03：用纯函数统一裁决「能否启动」。在途 / 删除中都不能启动，
  //    且**必须给出明确反馈**，绝不静默 return（修复前用户看不到任何提示）。
  const plan = planReindexStart({ runningId: reindexingId.value, doc });
  if (plan.action === "busy") {
    notify("warn", "索引尚未开始", plan.message);
    return { status: "busy", runningId: plan.runningId, message: plan.message, feedback: plan.feedback };
  }
  if (plan.action === "deleted") {
    notify("warn", "文档正在删除中", plan.message);
    return { status: "deleted", message: plan.message };
  }
  reindexingId.value = doc.id;
  reindexFeedback.value = {
    tone: "busy", docId: doc.id, docTitle: doc.title,
    title: "正在建立索引", detail: "",
  };
  if (!silentStart) {
    notify("info", `正在建立索引 #${doc.id}`, "会真实调用 embedding 并写入向量库，可能需要数秒");
  }

  try {
    const res = await api.reindexDocument(doc.id);
    const r = res.data || {};
    if (r.status === "ready") {
      reindexFeedback.value = {
        tone: "ok", docId: doc.id, docTitle: doc.title,
        title: "索引完成",
        detail: `${r.chunks} 块 / ${r.vectors} 向量 · ${formatMs(r.elapsed_ms)}`,
      };
      notify("ok", `索引完成 #${doc.id}`, `${r.chunks} 块 / ${r.vectors} 向量 · ${formatMs(r.elapsed_ms)}`);
      await loadList({ silent: true });
      if (String(selectedId.value) === String(doc.id)) loadDetail(doc.id);
      return { status: "ok" };
    }
    // 🔴 业务失败：HTTP 200 + status="failed"，不能当成完成
    const reason = r.detail || "后端未返回失败原因";
    reindexFeedback.value = {
      tone: "bad", docId: doc.id, docTitle: doc.title,
      title: "索引失败", detail: reason,
    };
    notify("bad", `索引失败 #${doc.id}`, reason);
    await loadList({ silent: true });
    if (String(selectedId.value) === String(doc.id)) loadDetail(doc.id);
    return { status: "failed", detail: reason };
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    reindexFeedback.value = {
      tone: "bad", docId: doc.id, docTitle: doc.title,
      title: "索引请求失败", detail: e.message,
    };
    notify("bad", "索引请求失败", e.message);
    return { status: "error", error: e };
  } finally {
    reindexingId.value = null;
  }
}
function dismissFeedback() {
  reindexFeedback.value = null;
}

onMounted(() => {
  loadList();
  showDetailPlaceholder();
});

/**
 * FE-04：跨标签页登出 / 换账号后，身份键发生变化 →
 * 立刻丢弃上一个用户的文档列表与详情，再按新身份重新拉取，
 * 避免在页面上残留别人的数据。
 */
watch(
  () => (currentUser.value ? currentUser.value.id : null),
  (now, before) => {
    if (now === before) return;
    docs.value = [];
    listMeta.value = null;
    page.value = 1;
    showDetailPlaceholder();
    selectedId.value = null;
    if (now === null) {
      listState.value = "ok";
      return;
    }
    loadList();
  },
);
</script>

<template>
  <div class="dw-page">
    <PageHeader
      eyebrow="知识资产"
      title="文档管理"
      subtitle="统一管理企业文档，查看解析与索引状态。"
    >
      <template #actions>
        <BaseButton icon="refresh" :disabled="listState === 'loading'" @click="loadList()">刷新</BaseButton>
        <BaseButton icon="plus" @click="openCreate">新建文档</BaseButton>
        <BaseButton variant="primary" icon="upload" :disabled="upload.submitting" @click="triggerUpload">上传文件</BaseButton>
      </template>
    </PageHeader>

    <DocumentUpload
      ref="uploadPanel"
      :busy="upload.submitting"
      :stage="upload.stage"
      :file-name="upload.name"
      :error="upload.error"
      :last-result="upload.lastResult"
      :accept="UPLOAD_ACCEPT"
      :max-mib="UPLOAD_MAX_MIB"
      :supported-text="SUPPORTED_TEXT"
      @file="runUpload"
      @reject="onUploadReject"
      @dismiss-error="dismissUploadError"
      @dismiss-result="dismissUploadResult"
    />

    <!-- 最近一次索引结果：来自真实 IngestResult，不是计时器模拟 -->
    <div v-if="reindexFeedback" class="dw-feedback" :class="`is-${reindexFeedback.tone}`" role="status">
      <span class="dw-fb-icon">
        <i v-if="reindexFeedback.tone === 'busy'" class="dw-spin" />
        <AppIcon v-else :name="reindexFeedback.tone === 'ok' ? 'check-circle' : 'alert-circle'" :size="16" />
      </span>
      <div class="dw-fb-main">
        <strong>{{ reindexFeedback.title }}</strong>
        <span :title="reindexFeedback.docTitle">#{{ reindexFeedback.docId }} · {{ reindexFeedback.docTitle }}</span>
        <span v-if="reindexFeedback.detail">{{ reindexFeedback.detail }}</span>
      </div>
      <button
        v-if="reindexFeedback.tone !== 'busy'"
        class="dw-fb-x"
        type="button"
        aria-label="关闭索引结果"
        @click="dismissFeedback"
      ><AppIcon name="x" :size="13" /></button>
    </div>

    <div class="dw-workspace">
      <!-- ==================== 主区：文档列表 ==================== -->
      <main class="dw-main">
        <section class="dw-list">
          <div class="dw-list-head">
            <div>
              <h2>文档列表</h2>
              <span class="dw-head-sub">已加载 {{ docs.length }} 篇 · 列表接口一次最多返回 {{ LIST_LIMIT }} 篇</span>
            </div>
            <StatusBadge v-if="listMeta" :label="`${listMeta.status} · ${formatMs(listMeta.ms)}`" mono />
          </div>

          <div class="dw-toolbar">
            <div class="search-field grow">
              <span class="search-icon"><AppIcon name="search" :size="15" /></span>
              <input v-model="search" type="search" placeholder="按文件名搜索…" aria-label="搜索文档" @input="onFilterChange" />
            </div>
            <select v-model="statusFilter" class="select-field" aria-label="按状态筛选" @change="onFilterChange">
              <option v-for="opt in STATUS_FILTER_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
            <select v-model="typeFilter" class="select-field" aria-label="按文件类型筛选（前端按扩展名推断）" @change="onFilterChange">
              <option value="all">全部类型</option>
              <option v-for="t in availableTypes" :key="t" :value="t">{{ t }}</option>
            </select>
            <span class="dw-count">{{ filteredDocs.length }} 条结果</span>
            <button v-if="hasFilters" class="dw-clear" type="button" @click="clearFilters">
              <AppIcon name="x" :size="12" /> 清除
            </button>
          </div>
          <p class="dw-local-note">
            本地搜索与筛选，仅作用于已加载的这 {{ docs.length }} 篇真实文档；类型按文件名扩展名推断（前端）。
            接口无服务端搜索、无 total 字段，也不提供服务端分页。
          </p>

          <!-- 加载：稳定高度的骨架，不重复显示加载文案 -->
          <div v-if="listState === 'loading'" class="dw-skeleton" aria-live="polite">
            <div v-for="n in 4" :key="n" class="dw-sk-row">
              <div class="skeleton dw-sk-icon" />
              <div class="dw-sk-lines">
                <div class="skeleton dw-sk-line" :style="{ width: `${[58, 72, 46, 64][n - 1]}%` }" />
                <div class="skeleton dw-sk-line is-sub" :style="{ width: `${[38, 52, 32, 44][n - 1]}%` }" />
              </div>
              <div class="skeleton dw-sk-side" />
            </div>
          </div>

          <!-- 页面错误：不吞异常，不伪装成空库 -->
          <div v-else-if="listState === 'error'" class="dw-error" role="alert">
            <div class="dw-error-icon"><AppIcon name="alert-circle" :size="20" /></div>
            <div class="dw-error-body">
              <h3>列表加载失败</h3>
              <p>{{ listError }}</p>
              <BaseButton size="sm" variant="primary" icon="refresh" @click="loadList()">重新加载</BaseButton>
            </div>
          </div>

          <!-- 初始空状态：品牌化，不展示虚构文件与统计 -->
          <DocumentEmptyState
            v-else-if="!docs.length"
            :supported-text="SUPPORTED_TEXT"
            :max-mib="UPLOAD_MAX_MIB"
            @upload="triggerUpload"
          />

          <!-- 有文档但筛选无结果：明确区分，不误显示为空库 -->
          <EmptyState
            v-else-if="!filteredDocs.length"
            icon="search"
            title="没有匹配的文档"
            desc="当前搜索或筛选条件下没有结果，可清除条件后重试。"
          >
            <template #actions><BaseButton size="sm" @click="clearFilters">清除筛选</BaseButton></template>
          </EmptyState>

          <template v-else>
            <DocumentItem
              v-for="d in pagedDocs"
              :key="d.id"
              :doc="d"
              :selected="String(d.id) === String(selectedId)"
              :reindexing="reindexingId !== null"
              :is-reindexing="String(reindexingId) === String(d.id)"
              :deleting="String(deletingId) === String(d.id)"
              @select="loadDetail"
              @reindex="reindexOne"
              @edit="openEdit"
              @delete="openDelete"
            />

            <div class="pagination dw-pager">
              <span>本地分页 · 基于已加载 {{ filteredDocs.length }} 篇 · 第 {{ Math.min(page, totalPages) }} / {{ totalPages }} 页</span>
              <div class="pager">
                <button class="page-num" type="button" :disabled="page <= 1" @click="gotoPage(page - 1)">‹</button>
                <button
                  v-for="p in visiblePages"
                  :key="p"
                  class="page-num"
                  :class="{ 'is-active': p === Math.min(page, totalPages) }"
                  type="button"
                  @click="gotoPage(p)"
                >{{ p }}</button>
                <button class="page-num" type="button" :disabled="page >= totalPages" @click="gotoPage(page + 1)">›</button>
              </div>
            </div>
          </template>
        </section>
      </main>

      <!-- ==================== 侧栏：详情与边界说明 ==================== -->
      <aside class="dw-aside">
        <section class="dw-detail">
          <div class="dw-detail-head">
            <h2>文档详情</h2>
            <div class="dw-lookup">
              <input
                v-model="lookupId"
                class="lookup-input"
                type="number"
                min="1"
                placeholder="按 ID 查询"
                aria-label="按 ID 查询"
                @keydown.enter="onLookup"
              />
              <BaseButton size="sm" @click="onLookup">查询</BaseButton>
            </div>
          </div>

          <div class="dw-detail-body">
            <EmptyState
              v-if="detail.state === 'placeholder'"
              icon="file-text"
              title="未选择文档"
              desc="从左侧列表选择，或按 ID 查询"
              compact
            />
            <LoadingState v-else-if="detail.state === 'loading'" title="正在加载文档详情…" />
            <EmptyState
              v-else-if="detail.state === 'error'"
              tone="bad"
              icon="alert-circle"
              :title="detail.error"
              :desc="detail.code"
              compact
            />

            <template v-else>
              <div class="dw-dh">
                <strong class="dw-dh-title">{{ detail.doc.title }}</strong>
                <span class="faint">文档 #{{ detail.doc.id }}</span>
              </div>
              <StatusBadge
                :tone="statusMetaOf(detail.doc.status).tone"
                :label="statusMetaOf(detail.doc.status).text"
                :title="`后端状态值：${detail.doc.status}`"
                dot
              />

              <div class="kv dw-kv">
                <div class="kv-row"><span class="k">创建时间</span><span class="v">{{ formatDateTime(detail.doc.created_at) }}</span></div>
                <div v-if="typeKeyOf(detail.doc.title)" class="kv-row">
                  <span class="k">文件类型</span>
                  <span class="v"><StatusBadge :label="typeKeyOf(detail.doc.title)" mono :title="'按文件名扩展名推断（前端），非后端字段'" /></span>
                </div>
                <div class="kv-row"><span class="k">索引状态</span><span class="v mono">{{ detail.doc.status }}</span></div>
                <div v-if="detail.doc.status_detail" class="kv-row">
                  <span class="k">失败原因</span><span class="v dw-fail-text">{{ detail.doc.status_detail }}</span>
                </div>
              </div>

              <p v-if="detail.doc.status === 'pending'" class="dw-hint">
                该文档尚未建立向量索引，检索不到。可点下方「重新索引」。
              </p>
              <p v-else-if="isDeletingDoc(detail.doc)" class="dw-hint is-deleting">
                该文档正在删除中：已不可检索，不能编辑或重新索引。
                删除未完成时后端会返回 503 并保留可恢复状态，可点下方「重试删除」继续。
              </p>

              <div class="form-actions dw-detail-actions">
                <BaseButton
                  size="sm"
                  icon="refresh"
                  :disabled="reindexingId !== null || !canReindex(detail.doc)"
                  @click="reindexOne(detail.doc)"
                >
                  {{ String(reindexingId) === String(detail.doc.id) ? "索引中…" : "重新索引" }}
                </BaseButton>
                <BaseButton
                  size="sm"
                  icon="pencil"
                  :disabled="!canEdit(detail.doc)"
                  @click="openEdit(detail.doc)"
                >编辑</BaseButton>
                <BaseButton
                  size="sm"
                  variant="danger"
                  icon="trash"
                  @click="openDelete(detail.doc)"
                >{{ isDeletingDoc(detail.doc) ? "重试删除" : "删除" }}</BaseButton>
              </div>

              <p class="section-label">正文预览</p>
              <pre class="code dw-preview">{{ detail.doc.content || "（空）" }}</pre>

              <details class="dw-raw">
                <summary>接口与原始响应</summary>
                <div class="kv dw-kv">
                  <div class="kv-row"><span class="k">HTTP</span><span class="v mono">{{ detail.meta.status }} {{ detail.meta.statusText }}</span></div>
                  <div class="kv-row"><span class="k">耗时</span><span class="v mono">{{ formatMs(detail.meta.ms) }}</span></div>
                  <div class="kv-row"><span class="k">地址</span><span class="v mono">{{ detail.meta.url }}</span></div>
                </div>
                <pre class="code dw-preview">{{ prettyJson(detail.doc) }}</pre>
              </details>
            </template>
          </div>
        </section>

        <section class="dw-notes">
          <h3>能力与边界</h3>
          <ul>
            <li>状态来自后端真实字段：<span class="mono">pending / ready / failed / deleting</span>。</li>
            <li>重新索引业务失败会返回 <span class="mono">HTTP 200 + status="failed"</span>，页面按真实结果判定。</li>
            <li><span class="mono">deleting</span> 表示删除未完成：文档已不可检索，不能编辑或重新索引，只能继续删除。</li>
            <li>删除未完成时后端返回 <span class="mono">503</span> 并保留可恢复状态；页面会重新查询服务端状态，绝不本地先删。</li>
            <li>删除会同步移除文档记录、向量索引与服务器原文件。</li>
            <li>接口不返回文件大小，页面不展示大小或占用统计。</li>
          </ul>
        </section>
      </aside>
    </div>

    <!-- ======================== 新建 / 编辑 ======================== -->
    <BaseDialog
      v-if="form.open"
      :title="formIsEdit ? `编辑文档 #${form.id}` : '新建文档'"
      icon="file-text"
      @close="closeForm"
    >
      <BaseInput
        id="m-title"
        v-model="form.title"
        label="标题"
        placeholder="例如：FastAPI 入门笔记"
        :maxlength="100"
        :error="form.errTitle"
        hint="必填，1–100 字"
      />
      <BaseInput
        id="m-content"
        v-model="form.content"
        label="正文"
        placeholder="文档内容…"
        :rows="6"
        :error="form.errContent"
      />
      <p v-if="form.submitErr" class="err dw-form-err">{{ form.submitErr }}</p>
      <template #footer>
        <BaseButton :disabled="form.submitting" @click="closeForm">取消</BaseButton>
        <BaseButton variant="primary" :loading="form.submitting" @click="submitForm">
          {{ formIsEdit ? "保存" : "创建" }}
        </BaseButton>
      </template>
    </BaseDialog>

    <!-- ======================== 删除确认 ======================== -->
    <BaseDialog
      v-if="del.open && del.doc"
      :title="del.retry ? '重试删除文档' : '删除文档'"
      icon="trash"
      icon-tone="danger"
      @close="closeDelete"
    >
      <p v-if="del.retry">
        该文档已处于<strong>删除中</strong>状态（后端已持久化，文档已不可检索）。
        重试会继续完成向量与数据清理；后端删除是幂等的，不会造成额外数据损失。
      </p>
      <p v-else>确定要删除下面这份文档吗？此操作不可撤销。</p>
      <p class="dw-del-name" :title="del.doc.title">{{ del.doc.title }}</p>
      <p class="muted dw-del-note">
        文档记录、向量索引与服务器上的原文件都会被移除。将真实调用
        <code>DELETE /api/v1/documents/{{ del.doc.id }}</code>。
        请求结束后会重新查询服务端状态，再决定展示。
      </p>
      <p v-if="del.error" class="dw-del-err" role="alert">{{ del.error }}</p>
      <template #footer>
        <BaseButton :disabled="del.submitting" @click="closeDelete">取消</BaseButton>
        <BaseButton variant="danger-solid" :loading="del.submitting" @click="confirmDelete">
          {{ del.retry ? "确认重试" : "确认删除" }}
        </BaseButton>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.dw-page { width: 100%; max-width: 1180px; margin: 0 auto; }

/* ---------------- 索引结果反馈 ---------------- */
.dw-feedback {
  display: flex; align-items: flex-start; gap: var(--space-3);
  margin-top: var(--space-4); padding: var(--space-3) var(--space-4);
  border: 1px solid var(--border); border-left: 3px solid var(--brand);
  border-radius: var(--radius-md); background: var(--surface); box-shadow: var(--shadow-xs);
}
.dw-feedback.is-ok { border-left-color: var(--ok); background: var(--ok-soft); border-color: var(--ok-border); }
.dw-feedback.is-bad { border-left-color: var(--bad); background: var(--bad-soft); border-color: var(--bad-border); }
.dw-fb-icon { flex: 0 0 auto; display: grid; place-items: center; width: 22px; height: 22px; color: var(--brand-ink); }
.dw-feedback.is-ok .dw-fb-icon { color: var(--ok); }
.dw-feedback.is-bad .dw-fb-icon { color: var(--bad); }
.dw-fb-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.dw-fb-main strong { font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.dw-fb-main span { font-size: var(--fs-12); line-height: 1.55; color: var(--muted); word-break: break-word; }
.dw-fb-x { flex: 0 0 auto; display: grid; place-items: center; width: 24px; height: 24px; border: none; border-radius: var(--radius-xs); background: transparent; color: var(--muted); cursor: pointer; }
.dw-fb-x:hover { background: var(--surface); color: var(--text); }
.dw-spin { display: block; width: 14px; height: 14px; border: 2px solid var(--brand-border); border-top-color: var(--brand); border-radius: 50%; animation: dw-rotate 0.7s linear infinite; }
@keyframes dw-rotate { to { transform: rotate(360deg); } }

.dw-workspace { display: grid; grid-template-columns: minmax(0, 1fr) 306px; gap: var(--space-5); align-items: start; margin-top: var(--space-5); }
.dw-main, .dw-aside { min-width: 0; display: grid; gap: var(--space-4); align-content: start; }

/* ---------------- 列表面板 ---------------- */
.dw-list { border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface); box-shadow: var(--shadow-xs); overflow: hidden; }
.dw-list-head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); flex-wrap: wrap; padding: var(--space-4) var(--space-5); border-bottom: 1px solid var(--border); }
.dw-list-head h2 { font-size: var(--fs-14); font-weight: 650; }
.dw-head-sub { font-size: var(--fs-11); color: var(--faint); }

.dw-toolbar { display: flex; align-items: center; gap: var(--space-2); flex-wrap: wrap; padding: var(--space-3) var(--space-5); border-bottom: 1px solid var(--border-subtle); background: var(--surface-2); }
.dw-toolbar .search-field { min-width: 180px; }
.dw-count { font-size: var(--fs-12); color: var(--muted); white-space: nowrap; }
.dw-clear { display: inline-flex; align-items: center; gap: 4px; border: 1px solid var(--border); border-radius: var(--radius-xs); background: var(--surface); color: var(--muted); font: inherit; font-size: var(--fs-11); padding: 5px 9px; cursor: pointer; }
.dw-clear:hover { border-color: var(--brand-border); color: var(--brand-ink); }
.dw-local-note { padding: var(--space-2) var(--space-5); font-size: var(--fs-11); line-height: 1.6; color: var(--faint); border-bottom: 1px solid var(--border-subtle); }

/* ---------------- 骨架 / 错误 ---------------- */
.dw-skeleton { padding: var(--space-2) var(--space-5) var(--space-4); display: grid; gap: var(--space-3); }
.dw-sk-row { display: grid; grid-template-columns: 30px minmax(0, 1fr) 130px; gap: var(--space-3); align-items: center; padding: var(--space-2) 0; }
.dw-sk-icon { width: 30px; height: 30px; border-radius: var(--radius-sm); }
.dw-sk-lines { display: grid; gap: 8px; min-width: 0; }
.dw-sk-line { height: 10px; }
.dw-sk-line.is-sub { height: 8px; }
.dw-sk-side { height: 22px; border-radius: var(--radius-full); }

.dw-error { display: flex; gap: var(--space-3); margin: var(--space-5); padding: var(--space-4); border: 1px solid var(--bad-border); border-left: 3px solid var(--bad); border-radius: var(--radius-md); background: var(--bad-soft); }
.dw-error-icon { flex: 0 0 auto; display: grid; place-items: center; width: 34px; height: 34px; border-radius: var(--radius-md); background: var(--surface); border: 1px solid var(--bad-border); color: var(--bad); }
.dw-error-body { min-width: 0; }
.dw-error-body h3 { font-size: var(--fs-14); font-weight: 650; color: var(--bad); }
.dw-error-body p { margin-top: var(--space-2); font-size: var(--fs-12); line-height: 1.6; color: var(--bad); white-space: pre-line; word-break: break-word; }
.dw-error-body :deep(.btn) { margin-top: var(--space-3); }

/* ---------------- 侧栏 ---------------- */
.dw-detail, .dw-notes { border: 1px solid var(--border); border-radius: var(--radius-md); background: var(--surface); overflow: hidden; }
.dw-detail-head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-2); flex-wrap: wrap; padding: var(--space-3) var(--space-4); border-bottom: 1px solid var(--border); background: var(--surface-2); }
.dw-detail-head h2 { font-size: var(--fs-13); font-weight: 650; }
.dw-lookup { display: flex; align-items: center; gap: var(--space-2); }
.dw-lookup .lookup-input { width: 96px; }
.dw-detail-body { padding: var(--space-4); min-width: 0; }
.dw-dh { display: flex; flex-direction: column; gap: 2px; margin-bottom: var(--space-3); min-width: 0; }
.dw-dh-title { font-size: var(--fs-14); font-weight: 650; color: var(--text-strong); word-break: break-word; }
.dw-kv { margin-top: var(--space-4); }
.dw-kv .kv-row { grid-template-columns: 72px minmax(0, 1fr); }
.dw-kv .v { font-size: var(--fs-12); word-break: break-word; }
.dw-fail-text { color: var(--bad); }
.dw-hint { margin-top: var(--space-3); padding: var(--space-2) var(--space-3); background: var(--warn-soft); border: 1px solid var(--warn-border); border-radius: var(--radius-sm); color: var(--warn); font-size: var(--fs-12); line-height: 1.6; }
.dw-hint.is-deleting { background: var(--info-soft); border-color: var(--info-border); color: var(--info); }
.dw-detail-actions { margin-top: var(--space-4); }
.dw-preview { max-height: 200px; font-size: var(--fs-11); }
.dw-raw { margin-top: var(--space-5); border-top: 1px solid var(--border); padding-top: var(--space-3); }
.dw-raw summary { cursor: pointer; font-size: var(--fs-12); font-weight: 600; color: var(--muted); }
.dw-raw summary:hover { color: var(--brand); }
.dw-raw .dw-preview { margin-top: var(--space-3); }

.dw-notes { padding: var(--space-4); }
.dw-notes h3 { font-size: var(--fs-12); font-weight: 650; margin-bottom: var(--space-3); }
.dw-notes ul { margin: 0; padding-left: var(--space-4); display: grid; gap: 7px; }
.dw-notes li { font-size: var(--fs-11); line-height: 1.65; color: var(--muted); }
.dw-notes .mono { font-size: 10px; color: var(--brand-ink); }

/* ---------------- 分页（明确本地） ---------------- */
.dw-pager { font-size: var(--fs-11); }

/* ---------------- 弹窗 ---------------- */
.dw-form-err { margin-top: var(--space-2); font-size: var(--fs-12); color: var(--bad); }
.dw-del-name { margin-top: var(--space-3); padding: var(--space-3); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--surface-2); font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); word-break: break-all; }
.dw-del-note { margin-top: var(--space-3); font-size: var(--fs-12); line-height: 1.65; }
.dw-del-note code { font-size: var(--fs-11); word-break: break-all; }
.dw-del-err { margin-top: var(--space-3); padding: var(--space-2) var(--space-3); border: 1px solid var(--bad-border); border-radius: var(--radius-sm); background: var(--bad-soft); color: var(--bad); font-size: var(--fs-12); word-break: break-word; }

/* ---------------- 响应式 ---------------- */
@media (max-width: 1100px) {
  .dw-workspace { grid-template-columns: minmax(0, 1fr); }
  .dw-aside { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .dw-page { max-width: 100%; }
  .dw-workspace { gap: var(--space-4); margin-top: var(--space-4); }
  .dw-aside { grid-template-columns: minmax(0, 1fr); gap: var(--space-3); }
  .dw-list-head { padding: var(--space-3) var(--space-4); }
  .dw-toolbar { padding: var(--space-3) var(--space-4); }
  .dw-toolbar .search-field { flex-basis: 100%; }
  .dw-local-note { padding: var(--space-2) var(--space-4); }
  .dw-skeleton { padding: var(--space-2) var(--space-4) var(--space-4); }
  .dw-sk-row { grid-template-columns: 28px minmax(0, 1fr); }
  .dw-sk-side { display: none; }
  .dw-error { margin: var(--space-4); }
}
</style>
