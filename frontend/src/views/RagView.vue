<script setup>
/**
 * 知识检索 —— ZHISHU Enterprise Knowledge Search
 *
 * 真实调用（契约保持不变）：
 *   POST /api/v1/search     纯语义检索（不调用大模型）
 *   POST /api/v1/chat/rag   检索 + 生成带来源的回答
 *   GET  /api/v1/documents  仅用于「检索范围」的真实计数
 *
 * 🔴 页面上每个字段都来自后端真实响应，绝不伪造来源 / 页码 / 检索分数 / 片段正文。
 * 🔴 SourceItem 不返回正文或摘要字段（见 backend/app/schemas/rag.py），
 *    所以结果区只展示真实元数据与分数，并明确告知这一边界，不生成看似真实的摘要。
 * 🔴 回答用结构化 Markdown 白名单渲染，不用 v-html。
 * 🔴 接口无分页能力（无 total / page / next），因此不做分页器、不虚构总结果数。
 * 🔴 后端没有「知识库」实体接口，因此不提供创建知识库入口；「管理文档」跳转真实页面。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";

import { api, ApiError } from "@/api/client";
import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import EmptyState from "@/components/EmptyState.vue";
import LoadingState from "@/components/LoadingState.vue";
import MarkdownContent from "@/components/MarkdownContent.vue";
import PageHeader from "@/components/PageHeader.vue";
import SearchEmptyState from "@/components/SearchEmptyState.vue";
import SearchPanel from "@/components/SearchPanel.vue";
import SearchResultItem from "@/components/SearchResultItem.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { dismissToast, toast } from "@/composables/useToast";
import { formatMs, prettyJson } from "@/utils/format";

const MAX_Q = 500;
const router = useRouter();

// 连续检索时只保留本页最新一条提示，避免多条 Toast 堆叠遮挡结果区。
// 仅按 id 移除本页自己创建的提示，不影响其他页面的消息。
let lastToastId = null;
function notify(type, title, desc = "") {
  if (lastToastId !== null) dismissToast(lastToastId);
  lastToastId = toast(type, title, desc);
}

// k 默认 5：与后端 SearchRequest.k 默认值一致（ge=1 / le=10）
const form = reactive({ question: "", k: 5 });

const run = reactive({
  state: "idle", // idle | running | ok | error
  mode: "", // search | rag
  question: "", // 本次检索的问题（来自后端响应，未返回时用输入值）
  error: "", code: "", meta: null,
  answer: "", model: "", elapsedMs: null,
  sources: [], rewrittenQueries: [], raw: null,
});

let ctrl = null;
const running = computed(() => run.state === "running");
const isRag = computed(() => run.mode === "rag");
const noResults = computed(() => run.state === "ok" && run.sources.length === 0);

// 上一次成功结果：新检索进行中 / 失败时不清空仍有价值的旧结果，
// 但以「上一次」折叠区明确标注，绝不冒充本次结果。
const previous = ref(null);
const answerOpen = ref(false);
const answerLong = computed(() => {
  const a = String(run.answer || "");
  return a.length > 700 || a.split("\n").length > 16;
});

/* ---------------- 检索范围概况（真实列表数据聚合，逻辑未改） ---------------- */

const overview = reactive({ state: "loading", total: 0, ready: 0, pending: 0, failed: 0, error: "" });

async function loadOverview() {
  overview.state = "loading";
  try {
    const res = await api.listDocuments({ skip: 0, limit: 50 });
    const rows = Array.isArray(res.data) ? res.data : [];
    overview.total = rows.length;
    overview.ready = rows.filter((d) => d.status === "ready").length;
    overview.pending = rows.filter((d) => d.status === "pending").length;
    overview.failed = rows.filter((d) => d.status === "failed").length;
    overview.state = "ok";
  } catch (err) {
    overview.state = "error";
    overview.error = err instanceof ApiError ? err.message : String(err);
  }
}
onMounted(loadOverview);

/* ---------------- 检索 / 生成（请求契约完全未改） ---------------- */

function cancel() {
  if (ctrl) ctrl.abort();
}
function validate() {
  const q = form.question.trim();
  if (!q) {
    notify("warn", "请输入问题", "问题不能为空");
    return null;
  }
  if (q.length > MAX_Q) {
    notify("warn", "问题过长", `最多 ${MAX_Q} 个字符，当前 ${q.length} 个`);
    return null;
  }
  // 与后端 SearchRequest.k 的 ge=1 / le=10 一致：提前给出清楚的提示，避免只靠 422 报错。
  const k = Number(form.k);
  if (!Number.isInteger(k) || k < 1 || k > 10) {
    notify("warn", "返回条数无效", "k 需为 1–10 的整数");
    return null;
  }
  return { q, k };
}

function snapshotPrevious() {
  if (run.state !== "ok") return;
  previous.value = {
    question: run.question,
    mode: run.mode,
    sources: [...run.sources],
    answer: run.answer,
    model: run.model,
    elapsedMs: run.elapsedMs,
    meta: run.meta ? { ...run.meta } : null,
    raw: run.raw,
  };
}

async function execute(mode) {
  const v = validate();
  if (!v) return;
  if (running.value) return; // 防止重复提交

  snapshotPrevious();
  answerOpen.value = false;
  ctrl = new AbortController();
  Object.assign(run, {
    state: "running", mode, question: v.q,
    error: "", code: "", meta: null,
    answer: "", model: "", elapsedMs: null,
    sources: [], rewrittenQueries: [], raw: null,
  });

  try {
    const res = mode === "rag"
      ? await api.ragChat({ question: v.q, k: v.k }, { signal: ctrl.signal })
      : await api.search({ question: v.q, k: v.k }, { signal: ctrl.signal });

    const d = res.data || {};
    Object.assign(run, {
      state: "ok",
      meta: { status: res.status, statusText: res.statusText, ms: res.ms, url: res.url },
      sources: Array.isArray(d.sources) ? d.sources : [],
      answer: mode === "rag" ? String(d.answer ?? "") : "",
      model: mode === "rag" ? String(d.model ?? "") : "",
      elapsedMs: d.elapsed_ms ?? null,
      rewrittenQueries: Array.isArray(d.rewritten_queries) ? d.rewritten_queries : [],
      raw: d,
      question: typeof d.question === "string" && d.question ? d.question : v.q,
    });
    previous.value = null;
    // 无结果不是「成功检索」，不能弹成功提示
    if (run.sources.length) {
      notify("ok", mode === "rag" ? "回答已生成" : "检索完成", `${run.sources.length} 条来源 · ${formatMs(res.ms)}`);
    } else {
      notify("info", "未找到匹配来源", "本次检索没有命中内容，可调整问题或返回条数");
    }
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    run.state = "error";
    run.error = e.message;
    run.code = `${e.url}${e.status ? `  →  ${e.status} ${e.statusText}` : ""}`;
    notify(e.isAborted ? "info" : "bad", e.isAborted ? "已取消" : "请求失败", e.message);
  } finally {
    ctrl = null;
  }
}

function retry() {
  execute(run.mode || "search");
}
function pickExample(q) {
  form.question = q;
  const el = document.getElementById("rag-q");
  if (el) el.focus();
}

onBeforeUnmount(() => cancel());

/* ---------------- 展示辅助（分数判空，避免 null 显示成 0.0000） ---------------- */

function hasScore(score) {
  return score !== null && score !== undefined && score !== "" && Number.isFinite(Number(score));
}
function hasRerank(s) {
  return hasScore(s.rerank_score);
}
function primaryScore(s) {
  return hasRerank(s) ? s.rerank_score : s.score;
}
const rerankOn = computed(() => run.sources.some((s) => hasRerank(s)));

/** 只描述「本次返回」，不虚构全库总数 / 总页数。 */
const sourcesSummary = computed(() => {
  if (!run.sources.length) return "";
  const scores = run.sources.map(primaryScore).filter(hasScore).map(Number);
  const head = `本次返回 ${run.sources.length} 条命中来源`;
  if (!scores.length) return `${head} · 本次命中均无可用的相关度分数`;
  const label = rerankOn.value ? "重排相关度" : "召回相似度";
  const missing = run.sources.length - scores.length;
  const tail = missing > 0 ? ` · ${missing} 条无主分数` : "";
  return `${head} · ${label} ${Math.max(...scores).toFixed(4)} ~ ${Math.min(...scores).toFixed(4)}${tail}`;
});

const panelStatus = computed(() => {
  switch (run.state) {
    case "running":
      return { text: isRag.value ? "正在检索并调用模型生成回答…" : "正在检索知识库…", tone: "busy" };
    case "ok":
      return noResults.value
        ? { text: "检索已完成，但没有找到匹配内容", tone: "warn" }
        : { text: `检索完成 · 本次返回 ${run.sources.length} 条命中来源`, tone: "ok" };
    case "error":
      return { text: "请求失败 · 详见结果区错误信息", tone: "bad" };
    default:
      return { text: "等待输入 · 输入问题后开始检索", tone: "" };
  }
});
</script>

<template>
  <div class="zs-page">
    <PageHeader
      eyebrow="知识资产"
      title="知识检索"
      subtitle="从企业文档中查找相关内容，查看匹配结果与原始来源。"
    >
      <template #actions>
        <BaseButton icon="file-text" trailing-icon="arrow-right" @click="router.push({ name: 'documents' })">
          管理文档
        </BaseButton>
      </template>
    </PageHeader>

    <SearchPanel
      :question="form.question"
      :k="form.k"
      :running="running"
      :mode="run.mode"
      :max-q="MAX_Q"
      :status-text="panelStatus.text"
      :status-tone="panelStatus.tone"
      @update:question="form.question = $event"
      @update:k="form.k = $event"
      @search="execute"
      @cancel="cancel"
    />

    <div class="zs-workspace">
      <!-- ==================== 主区：状态 / 回答 / 命中来源 ==================== -->
      <main class="zs-main">
        <!-- 初始空状态 -->
        <SearchEmptyState v-if="run.state === 'idle'" @pick="pickExample" />

        <!-- 加载中：真实状态 + 骨架占位，不模拟进度 -->
        <section v-else-if="run.state === 'running'" class="zs-block" aria-live="polite">
          <div class="zs-block-head">
            <h2>正在检索</h2>
            <span class="zs-block-sub">{{ isRag ? "检索 + 生成回答" : "只检索" }}</span>
          </div>
          <LoadingState :title="isRag ? '正在检索并调用模型生成回答…' : '正在检索知识库…'" />
          <div class="zs-skeleton" aria-hidden="true">
            <div v-for="n in 3" :key="n" class="zs-sk-row">
              <div class="skeleton zs-sk-rank" />
              <div class="zs-sk-lines">
                <div class="skeleton zs-sk-line" :style="{ width: `${[52, 68, 44][n - 1]}%` }" />
                <div class="skeleton zs-sk-line" :style="{ width: `${[84, 62, 76][n - 1]}%` }" />
                <div class="skeleton zs-sk-line is-short" :style="{ width: `${[38, 54, 32][n - 1]}%` }" />
              </div>
              <div class="skeleton zs-sk-score" />
            </div>
          </div>
        </section>

        <!-- 请求失败：真实错误信息 + 重试，不吞异常、不显示空结果成功页 -->
        <section v-else-if="run.state === 'error'" class="zs-error" role="alert">
          <div class="zs-error-icon"><AppIcon name="alert-circle" :size="20" /></div>
          <div class="zs-error-body">
            <h2>检索失败</h2>
            <p class="zs-error-msg">{{ run.error }}</p>
            <p v-if="run.code" class="zs-error-code mono">{{ run.code }}</p>
            <div class="zs-error-actions">
              <BaseButton variant="primary" icon="refresh" @click="retry">重新检索</BaseButton>
              <BaseButton icon="file-text" @click="router.push({ name: 'documents' })">检查文档索引</BaseButton>
            </div>
          </div>
        </section>

        <!-- 检索成功 -->
        <template v-else>
          <!-- 无匹配结果：明确不是成功命中 -->
          <section v-if="noResults" class="zs-block">
            <EmptyState
              icon="search"
              title="没有找到匹配内容"
              desc="本次检索没有命中任何来源片段。检索入口保留在页面顶部，可以直接调整后重试。"
            />
            <div class="zs-tips">
              <p class="zs-tips-title">可以试试</p>
              <ul>
                <li>换用更贴近文档原文的表述，或缩短问题中的限定条件。</li>
                <li>适当增大「返回条数 k」（1–10），让更多候选进入结果。</li>
                <li>在「文档库」确认目标文档已建立索引并处于可检索状态。</li>
              </ul>
            </div>
          </section>

          <template v-else>
            <!-- 本次检索摘要（全部来自真实响应） -->
            <div class="zs-summary">
              <div class="zs-summary-main">
                <span class="zs-summary-eyebrow">本次检索</span>
                <strong class="zs-summary-q" :title="run.question">{{ run.question || "—" }}</strong>
              </div>
              <div class="zs-summary-meta">
                <StatusBadge :tone="isRag ? 'primary' : ''" :label="isRag ? '检索 + 生成' : '只检索'" />
                <span>{{ run.sources.length }} 条来源</span>
                <span>服务端 {{ formatMs(run.elapsedMs) }}</span>
              </div>
            </div>

            <!-- RAG 模式：唯一真实正文（模型回答），白名单 Markdown 渲染 -->
            <section v-if="isRag" class="zs-answer-block">
              <div class="zs-answer-head">
                <div class="zs-answer-title"><AppIcon name="sparkles" :size="15" /> 模型回答</div>
                <div class="zs-answer-meta">
                  <StatusBadge :label="run.model || '未知模型'" mono />
                  <span class="faint">端到端 {{ formatMs(run.meta && run.meta.ms) }}</span>
                </div>
              </div>

              <div v-if="run.rewrittenQueries.length" class="zs-rewrite">
                额外改写了 {{ run.rewrittenQueries.length }} 条检索查询：
                <span v-for="(q, i) in run.rewrittenQueries" :key="i" class="badge mono">{{ q }}</span>
              </div>

              <div class="zs-answer" :class="{ 'is-clamped': answerLong && !answerOpen }">
                <MarkdownContent v-if="run.answer" :text="run.answer" />
                <span v-else class="muted">（模型返回了空回答）</span>
              </div>
              <button
                v-if="answerLong"
                class="zs-answer-toggle"
                type="button"
                :aria-expanded="answerOpen"
                @click="answerOpen = !answerOpen"
              >
                <AppIcon :name="answerOpen ? 'chevron-up' : 'chevron-down'" :size="13" />
                {{ answerOpen ? "收起回答" : "展开完整回答" }}
              </button>
              <p class="zs-answer-hint">回答由模型基于下方来源生成，可能有误，请对照来源自行核对。</p>
            </section>

            <!-- 纯检索模式：如实说明接口边界 -->
            <div v-else class="zs-notice">
              <AppIcon name="info" :size="16" />
              <span>纯检索结果未调用大模型，响应不含 answer / model。检索接口只返回来源元数据与分数，不返回片段正文；以下为本次真实命中的来源。</span>
            </div>

            <!-- 命中来源：列表行而非拥挤卡片堆叠 -->
            <section class="zs-results">
              <div class="zs-results-head">
                <div>
                  <h2>命中来源</h2>
                  <span class="zs-results-sub">按后端最终排序展示，前端不重排</span>
                </div>
                <StatusBadge :label="`${run.sources.length} 条`" />
              </div>

              <div class="zs-results-list">
                <SearchResultItem v-for="(s, i) in run.sources" :key="i" :source="s" :index="i" />
              </div>

              <p class="zs-results-summary">{{ sourcesSummary }}</p>
              <p class="zs-results-note">
                接口按最终排序一次返回最多 k 条来源，不提供分页；以上为本次返回的全部结果。
                来源、页码、章节与分数均由后端响应提供，前端不推断、不补齐、不伪造片段正文。
              </p>
            </section>
          </template>
        </template>

        <!-- 进行中 / 失败时保留上一次结果，明确标注为「上一次」 -->
        <details v-if="previous && (running || run.state === 'error')" class="zs-prev">
          <summary>查看上一次检索结果（{{ previous.sources.length }} 条来源）</summary>
          <div class="zs-prev-inner">
            <p class="zs-prev-q">上次问题：{{ previous.question || "—" }}</p>
            <div v-if="previous.answer" class="zs-prev-answer"><MarkdownContent :text="previous.answer" /></div>
            <div v-if="previous.sources.length" class="zs-prev-list">
              <SearchResultItem v-for="(s, i) in previous.sources" :key="i" :source="s" :index="i" />
            </div>
          </div>
        </details>
      </main>

      <!-- ==================== 侧栏：上下文与真实性说明 ==================== -->
      <aside class="zs-aside">
        <section class="zs-side">
          <h3>请求明细</h3>
          <div v-if="run.state === 'idle'" class="zs-side-idle">尚未发起检索。</div>
          <div v-else class="zs-kv">
            <div class="zs-kv-row"><span>端点</span><strong class="mono">{{ run.meta ? run.meta.url : (isRag ? "POST /api/v1/chat/rag" : "POST /api/v1/search") }}</strong></div>
            <div class="zs-kv-row"><span>HTTP</span><strong class="mono">{{ run.meta ? `${run.meta.status} ${run.meta.statusText}` : "—" }}</strong></div>
            <div class="zs-kv-row"><span>端到端</span><strong class="mono">{{ formatMs(run.meta && run.meta.ms) }}</strong></div>
          </div>
        </section>

        <section class="zs-side">
          <h3>如何看相关度</h3>
          <ul class="zs-legend">
            <li><b>召回相似度 score</b><span>向量 COSINE，0–1，越大越接近；仅关键词命中的块可能为 null。</span></li>
            <li><b>重排相关度 rerank_score</b><span>0–1，启用重排时才有，是最终排序依据。</span></li>
            <li><b>BM25 关键词分 bm25_score</b><span>量纲不同、可能为负，只能在同一路内部比较。</span></li>
          </ul>
          <p class="zs-side-note">显示「—」表示后端未返回该分数，不是 0 分；前端不换算、不混算。</p>
        </section>

        <section class="zs-side">
          <div class="zs-side-head">
            <h3>检索范围</h3>
            <BaseButton size="sm" icon="refresh" @click="loadOverview">刷新</BaseButton>
          </div>
          <div v-if="overview.state === 'loading'" class="zs-side-idle">正在读取文档列表…</div>
          <div v-else-if="overview.state === 'error'" class="zs-side-bad">概况读取失败：{{ overview.error }}</div>
          <div v-else class="zs-range">
            <div><strong>{{ overview.total }}</strong><span>篇文档</span></div>
            <div><strong class="is-ok">{{ overview.ready }}</strong><span>可检索</span></div>
            <div><strong class="is-warn">{{ overview.pending }}</strong><span>待索引</span></div>
            <div><strong :class="{ 'is-bad': overview.failed > 0 }">{{ overview.failed }}</strong><span>索引失败</span></div>
          </div>
          <p class="zs-side-note">基于 GET /api/v1/documents 的真实列表数据（最多读取 50 篇）。</p>
        </section>

        <section class="zs-side">
          <details class="detail-raw">
            <summary>接口与原始响应</summary>
            <div v-if="run.meta" class="zs-kv zs-raw-kv">
              <div class="zs-kv-row"><span>HTTP</span><strong class="mono">{{ run.meta.status }} {{ run.meta.statusText }}</strong></div>
              <div class="zs-kv-row"><span>地址</span><strong class="mono">{{ run.meta.url }}</strong></div>
            </div>
            <pre class="code zs-raw-code">{{ prettyJson(run.raw) }}</pre>
          </details>
          <p class="zs-side-note">原始响应未做任何加工，可用于核对页面上的每个字段。</p>
        </section>

        <p class="zs-boundary">
          来源、页码、章节与分数均由后端检索响应提供，前端不做任何推断、补齐或伪造。
        </p>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.zs-page { width: 100%; max-width: 1180px; margin: 0 auto; }

.zs-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 288px;
  gap: var(--space-5);
  align-items: start;
  margin-top: var(--space-5);
}
.zs-main { min-width: 0; display: grid; gap: var(--space-5); align-content: start; }
.zs-aside { min-width: 0; display: grid; gap: var(--space-4); }

/* ---------------- 通用区块 ---------------- */
.zs-block {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  overflow: hidden;
}
.zs-block-head {
  display: flex; align-items: baseline; justify-content: space-between; gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  border-bottom: 1px solid var(--border);
}
.zs-block-head h2 { font-size: var(--fs-14); font-weight: 650; }
.zs-block-sub { font-size: var(--fs-12); color: var(--faint); }

/* ---------------- 骨架 ---------------- */
.zs-skeleton { padding: var(--space-2) var(--space-5) var(--space-5); display: grid; gap: var(--space-4); }
.zs-sk-row { display: grid; grid-template-columns: 26px minmax(0, 1fr) 96px; gap: var(--space-4); align-items: start; }
.zs-sk-rank { height: 24px; width: 24px; border-radius: var(--radius-xs); }
.zs-sk-lines { display: grid; gap: 9px; min-width: 0; }
.zs-sk-line { height: 10px; }
.zs-sk-line.is-short { height: 8px; }
.zs-sk-score { height: 30px; }

/* ---------------- 错误 ---------------- */
.zs-error {
  display: flex; gap: var(--space-4);
  padding: var(--space-5);
  border: 1px solid var(--bad-border);
  border-left: 3px solid var(--bad);
  border-radius: var(--radius-lg);
  background: var(--bad-soft);
}
.zs-error-icon {
  width: 38px; height: 38px; flex: 0 0 auto;
  display: grid; place-items: center;
  border-radius: var(--radius-md);
  background: var(--surface); color: var(--bad);
  border: 1px solid var(--bad-border);
}
.zs-error-body { min-width: 0; }
.zs-error-body h2 { font-size: var(--fs-15); font-weight: 650; color: var(--bad); }
.zs-error-msg { margin-top: var(--space-2); font-size: var(--fs-13); line-height: var(--lh-relaxed); color: var(--bad); word-break: break-word; }
.zs-error-code { margin-top: var(--space-2); font-size: var(--fs-11); color: var(--muted); word-break: break-all; }
.zs-error-actions { display: flex; gap: var(--space-2); flex-wrap: wrap; margin-top: var(--space-4); }

/* ---------------- 无结果建议 ---------------- */
.zs-tips { padding: 0 var(--space-5) var(--space-5); }
.zs-tips-title { font-size: var(--fs-12); font-weight: 650; color: var(--text); margin-bottom: var(--space-2); }
.zs-tips ul { margin: 0; padding-left: var(--space-5); display: grid; gap: 6px; }
.zs-tips li { font-size: var(--fs-12); line-height: var(--lh-relaxed); color: var(--muted); }

/* ---------------- 结果摘要条 ---------------- */
.zs-summary {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-4); flex-wrap: wrap;
  padding: var(--space-3) var(--space-5);
  border: 1px solid var(--brand-border);
  border-radius: var(--radius-md);
  background: var(--brand-softer);
}
.zs-summary-main { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.zs-summary-eyebrow { font-size: var(--fs-11); font-weight: 650; letter-spacing: 0.06em; color: var(--brand-ink); }
.zs-summary-q {
  font-size: var(--fs-14); font-weight: 600; color: var(--text-strong);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 560px;
}
.zs-summary-meta { display: flex; align-items: center; gap: var(--space-3); flex-wrap: wrap; font-size: var(--fs-12); color: var(--muted); }

/* ---------------- RAG 回答 ---------------- */
.zs-answer-block {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  overflow: hidden;
}
.zs-answer-head {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); flex-wrap: wrap;
  padding: var(--space-3) var(--space-5);
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
}
.zs-answer-title { display: inline-flex; align-items: center; gap: 7px; font-size: var(--fs-13); font-weight: 650; color: var(--brand-ink); }
.zs-answer-meta { display: flex; align-items: center; gap: var(--space-2); font-size: var(--fs-11); }
.zs-rewrite { padding: var(--space-3) var(--space-5) 0; font-size: var(--fs-12); color: var(--muted); line-height: 2; }
.zs-rewrite .badge { margin-left: 5px; }
.zs-answer {
  padding: var(--space-5);
  font-size: var(--fs-14);
  line-height: var(--lh-relaxed);
  color: var(--text);
  word-break: break-word;
}
.zs-answer.is-clamped { max-height: 420px; overflow: hidden; }
.zs-answer-toggle {
  display: flex; align-items: center; justify-content: center; gap: 6px;
  width: 100%; padding: var(--space-2);
  border: none; border-top: 1px solid var(--border);
  background: var(--surface-2); color: var(--brand-ink);
  font: inherit; font-size: var(--fs-12); font-weight: 600; cursor: pointer;
}
.zs-answer-toggle:hover { background: var(--brand-soft); }
.zs-answer-hint { padding: var(--space-2) var(--space-5) var(--space-4); font-size: var(--fs-11); line-height: 1.6; color: var(--faint); }

/* ---------------- 纯检索提示 ---------------- */
.zs-notice {
  display: flex; align-items: flex-start; gap: var(--space-2);
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--info-border);
  border-radius: var(--radius-sm);
  background: var(--info-soft);
  color: var(--info);
  font-size: var(--fs-12);
  line-height: var(--lh-relaxed);
}
.zs-notice svg { flex: 0 0 auto; margin-top: 2px; }

/* ---------------- 命中来源列表 ---------------- */
.zs-results {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-xs);
  overflow: hidden;
}
.zs-results-head {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
}
.zs-results-head h2 { font-size: var(--fs-14); font-weight: 650; }
.zs-results-sub { font-size: var(--fs-11); color: var(--faint); }
.zs-results-list > :deep(.zs-item:last-child) { border-bottom: none; }
.zs-results-summary { padding: var(--space-3) var(--space-5) 0; font-size: var(--fs-12); color: var(--muted); }
.zs-results-note { padding: var(--space-2) var(--space-5) var(--space-4); font-size: var(--fs-11); line-height: 1.7; color: var(--faint); }

/* ---------------- 上一次结果 ---------------- */
.zs-prev { border: 1px solid var(--border); border-radius: var(--radius-md); background: var(--surface-2); }
.zs-prev summary { cursor: pointer; padding: var(--space-3) var(--space-4); font-size: var(--fs-12); font-weight: 600; color: var(--muted); }
.zs-prev summary:hover { color: var(--brand); }
.zs-prev-inner { border-top: 1px solid var(--border); padding: var(--space-3) var(--space-4) var(--space-4); }
.zs-prev-q { font-size: var(--fs-12); color: var(--muted); word-break: break-word; }
.zs-prev-answer { margin-top: var(--space-3); padding: var(--space-3); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--surface); max-height: 260px; overflow: auto; }
.zs-prev-list { margin-top: var(--space-3); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--surface); }
.zs-prev-list > :deep(.zs-item:last-child) { border-bottom: none; }

/* ---------------- 侧栏 ---------------- */
.zs-side {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  padding: var(--space-4);
  min-width: 0;
}
.zs-side h3 { font-size: var(--fs-12); font-weight: 650; color: var(--text-strong); margin-bottom: var(--space-3); }
.zs-side-head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-2); margin-bottom: var(--space-3); }
.zs-side-head h3 { margin-bottom: 0; }
.zs-side-idle { font-size: var(--fs-12); color: var(--faint); }
.zs-side-bad { font-size: var(--fs-12); color: var(--bad); word-break: break-word; }
.zs-side-note { margin-top: var(--space-3); font-size: var(--fs-11); line-height: 1.65; color: var(--faint); }

.zs-kv { display: grid; gap: 9px; min-width: 0; }
.zs-kv-row { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: var(--space-2); font-size: var(--fs-12); align-items: baseline; }
.zs-kv-row > span { color: var(--faint); }
.zs-kv-row > strong { font-weight: 600; color: var(--text); word-break: break-all; min-width: 0; }
.zs-kv-row > strong.mono { font-weight: 500; font-size: var(--fs-11); }

.zs-legend { margin: 0; padding: 0; list-style: none; display: grid; gap: var(--space-3); }
.zs-legend li { display: grid; gap: 2px; }
.zs-legend b { font-size: var(--fs-12); font-weight: 650; color: var(--text); }
.zs-legend span { font-size: var(--fs-11); line-height: 1.6; color: var(--muted); }

.zs-range { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--space-1); }
.zs-range > div { display: grid; gap: 2px; text-align: center; }
.zs-range strong { font-size: var(--fs-15); font-weight: 650; color: var(--text-strong); }
.zs-range strong.is-ok { color: var(--ok); }
.zs-range strong.is-warn { color: var(--warn); }
.zs-range strong.is-bad { color: var(--bad); }
.zs-range span { font-size: 10px; color: var(--faint); white-space: nowrap; }

.detail-raw summary { cursor: pointer; font-size: var(--fs-12); font-weight: 600; color: var(--muted); }
.detail-raw summary:hover { color: var(--brand); }
.zs-raw-kv { margin-top: var(--space-3); }
.zs-raw-code { margin-top: var(--space-3); max-height: 240px; font-size: var(--fs-11); }
.zs-boundary { font-size: var(--fs-11); line-height: 1.7; color: var(--faint); padding: 0 var(--space-1); }

/* ---------------- 响应式 ---------------- */
@media (max-width: 1100px) {
  .zs-workspace { grid-template-columns: minmax(0, 1fr); }
  .zs-aside { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .zs-boundary { grid-column: 1 / -1; }
}
@media (max-width: 760px) {
  .zs-page { max-width: 100%; }
  .zs-workspace { gap: var(--space-4); margin-top: var(--space-4); }
  .zs-main { gap: var(--space-4); }
  .zs-aside { grid-template-columns: minmax(0, 1fr); gap: var(--space-3); }
  .zs-summary-q { max-width: 100%; }
  .zs-summary-meta { width: 100%; }
  .zs-answer { padding: var(--space-4); }
  .zs-results-head, .zs-results-summary, .zs-results-note { padding-left: var(--space-4); padding-right: var(--space-4); }
  .zs-block-head { padding: var(--space-3) var(--space-4); }
  .zs-skeleton { padding: var(--space-2) var(--space-4) var(--space-4); }
  .zs-sk-row { grid-template-columns: 24px minmax(0, 1fr); }
  .zs-sk-score { display: none; }
  .zs-tips { padding: 0 var(--space-4) var(--space-4); }
}
</style>
