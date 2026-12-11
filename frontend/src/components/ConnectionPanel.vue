<script setup>
/**
 * 设置页 · 后端连接配置（当前系统唯一真实可编辑的设置项）。
 *
 * 🔴 保存 = 写入浏览器 localStorage（useApiBase → client.js setApiBase），
 *    **不是**服务端保存；不改任何 API 地址、方法、请求体、JWT 或响应契约。
 * 🔴 服务状态复用全局 useBackendStatus；「重新检查」调用现有 GET /health，
 *    不新增健康检查接口、不重复实现 Dashboard 的检测逻辑。
 * 🔴 未检测时用中性「尚未检查」，不静态显示绿点；失败展示真实错误，不默认在线。
 * 🔴 FE-01：`?api=` 覆盖已被彻底移除（不可信输入不得控制认证请求目标）。
 *    保存时 client.js 会校验可信 origin 白名单，不可信地址直接抛错并在此展示。
 */
import { computed, ref } from "vue";

import { api, ApiError, DEV_PROXY_TARGET, getApiBase } from "@/api/client";
import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseInput from "@/components/BaseInput.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { useApiBase } from "@/composables/useApiBase";
import { backendStatus, setBackendStatus } from "@/composables/useBackendStatus";
import { dismissToast, toast } from "@/composables/useToast";
import { formatClock, formatMs } from "@/utils/format";

const { display, save, reset } = useApiBase();

const input = ref(getApiBase());
// 已保存值的响应式快照：getApiBase() 读 localStorage 不是响应式的，
// 若 dirty 直接与它比较，保存后 input 值不变时 computed 不会重算，「已保存」标记会卡住。
const savedBase = ref(getApiBase());
const saving = ref(false);
const testing = ref(false);
const formError = ref("");
const saveFeedback = ref("");
const testResult = ref(null);

let lastToastId = null;
function notify(type, title, desc = "") {
  if (lastToastId !== null) dismissToast(lastToastId);
  lastToastId = toast(type, title, desc);
}

/** 与 client.js trimSlash 同语义，仅用于判断「是否有未保存的更改」 */
const trimSlash = (v) => String(v || "").trim().replace(/\/+$/, "");
const dirty = computed(() => trimSlash(input.value) !== savedBase.value);
const absoluteHint = computed(() => /^https?:\/\//i.test(trimSlash(input.value)));

const statusMeta = computed(() => {
  if (testing.value) return { tone: "busy", title: "正在检查连接", desc: "正在发起真实 GET /health 请求…" };
  const r = testResult.value;
  if (r) {
    if (r.tone === "ok") {
      return { tone: "ok", title: "连接正常", desc: `HTTP ${r.status} · ${formatMs(r.ms)} · 本地记录 ${r.at}` };
    }
    return { tone: "bad", title: "连接失败", desc: r.error };
  }
  const s = backendStatus.state;
  if (s === "ok") return { tone: "ok", title: "服务正常", desc: `全局状态：${backendStatus.text}（与顶栏/侧边栏同一状态源）` };
  if (s === "bad") return { tone: "bad", title: "连接异常", desc: `全局状态：${backendStatus.text}` };
  if (s === "busy") return { tone: "busy", title: "检查中", desc: `全局状态：${backendStatus.text}` };
  return { tone: "unknown", title: "尚未检查", desc: "点击「重新检查」发起真实 GET /health 请求；未检测时不假定在线。" };
});

function onSave() {
  if (saving.value || testing.value) return; // 防止重复提交
  saving.value = true;
  try {
    const value = save(input.value);
    input.value = getApiBase();
    savedBase.value = getApiBase();
    formError.value = "";
    saveFeedback.value = value ? `已保存：${value}` : `已恢复为空（使用 Vite 代理 ${DEV_PROXY_TARGET}）`;
    notify("ok", "已保存后端地址", value || `（留空 → 使用 Vite 代理 ${DEV_PROXY_TARGET}）`);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    saveFeedback.value = "";
    formError.value = `保存失败：${msg}`; // 保留用户输入，不重置
    notify("bad", "保存失败", msg);
  } finally {
    saving.value = false;
  }
}
function onReset() {
  if (saving.value || testing.value) return;
  saving.value = true;
  try {
    const value = reset();
    input.value = getApiBase();
    savedBase.value = getApiBase();
    formError.value = "";
    saveFeedback.value = value
      ? `已移除浏览器配置，当前生效：${value}`
      : `已恢复默认（使用 Vite 代理 ${DEV_PROXY_TARGET}）`;
    notify("ok", "已恢复默认地址", value || `（默认 → 使用 Vite 代理 ${DEV_PROXY_TARGET}）`);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    saveFeedback.value = "";
    formError.value = `重置失败：${msg}`;
    notify("bad", "重置失败", msg);
  } finally {
    saving.value = false;
  }
}
async function onTest() {
  if (testing.value || saving.value) return; // 防止重复提交
  testing.value = true;
  testResult.value = null;
  try {
    const res = await api.health();
    setBackendStatus("ok", "后端服务正常");
    testResult.value = { tone: "ok", status: res.status, ms: res.ms, at: formatClock(new Date()) };
    notify("ok", "连接成功", `GET /health → ${res.status} · ${formatMs(res.ms)}`);
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String(err && err.message));
    setBackendStatus("bad", e.isNetworkError ? "后端未连接" : `异常 ${e.status}`);
    testResult.value = { tone: "bad", error: e.message, at: formatClock(new Date()) };
    notify("bad", "连接失败", e.message);
  } finally {
    testing.value = false;
  }
}
</script>

<template>
  <div class="cp">
    <!-- 服务状态：复用全局 backendStatus + 本页本次真实检测结果 -->
    <div class="cp-status" :class="`is-${statusMeta.tone}`" role="status">
      <span class="cp-dot" />
      <div class="cp-status-main">
        <strong>{{ statusMeta.title }}</strong>
        <span>{{ statusMeta.desc }}</span>
      </div>
      <BaseButton size="sm" icon="refresh" :loading="testing" :disabled="saving" @click="onTest">重新检查</BaseButton>
    </div>

    <!-- 唯一真实可编辑配置 -->
    <div class="cp-form">
      <div class="cp-form-head">
        <div class="cp-form-titles">
          <h3>后端服务地址</h3>
          <p>仅保存在本浏览器（localStorage），不写入后端、不改变任何接口契约。</p>
        </div>
        <StatusBadge v-if="dirty" tone="warn" label="有未保存的更改" />
        <StatusBadge v-else tone="ok" label="已生效" />
      </div>

      <BaseInput
        id="s-base"
        :model-value="input"
        label="后端地址"
        :placeholder="DEV_PROXY_TARGET"
        :disabled="saving || testing"
        :error="formError"
        hint="留空并保存 = 使用 Vite 代理（相对路径）；Enter 可快速保存。"
        autocomplete="off"
        @update:model-value="input = $event"
        @enter="onSave"
      />

      <p v-if="absoluteHint" class="cp-hint">
        指定绝对地址会产生跨域请求，需要后端开启 CORS；留空则由 Vite 代理转发，不产生跨域。
        🔴 只有落在可信白名单（页面自身 origin、构建期 <code>VITE_API_BASE</code> 与
        <code>VITE_API_TRUSTED_ORIGINS</code>）内的地址才会被接受并携带登录令牌。
      </p>

      <div class="cp-actions">
        <BaseButton variant="primary" :loading="saving" :disabled="testing" @click="onSave">保存</BaseButton>
        <BaseButton :disabled="saving || testing" @click="onReset">恢复默认</BaseButton>
      </div>

      <div v-if="saveFeedback" class="cp-feedback" role="status">
        <AppIcon name="check-circle" :size="14" />
        <span>{{ saveFeedback }}</span>
      </div>
    </div>

    <!-- 当前生效地址：真实 describeApiBase() -->
    <div class="cp-current">
      <span class="cp-label">当前生效地址</span>
      <code class="cp-value">{{ display }}</code>
    </div>

    <!-- 原「配置说明」全部内容，收进折叠，避免与表单重复占屏 -->
    <details class="cp-details">
      <summary>地址解析优先级与存储位置</summary>
      <div class="cp-kv">
        <div><span>优先级</span><strong>浏览器存储 &gt; 构建变量 &gt; Vite 代理</strong></div>
        <div><span>存储位置</span><strong class="mono">localStorage["aiProject.apiBase"]</strong></div>
        <div><span>令牌位置</span><strong class="mono">localStorage["aiProject.token"]</strong></div>
        <div><span>可信白名单</span><strong>页面自身 origin + <code>VITE_API_BASE</code> + <code>VITE_API_TRUSTED_ORIGINS</code></strong></div>
        <div><span>生产环境</span><strong>构建时注入 <code>VITE_API_BASE</code>（留空即同源）</strong></div>
      </div>
      <p class="cp-details-note">
        开发环境由 Vite 代理转发 <code>/health</code> 与 <code>/api</code>，前端使用相对路径请求，不产生跨域；
        直接指定绝对地址时属于跨域，后端需开启 CORS。
        🔴 URL 查询参数 <code>?api=</code> <strong>已不再生效</strong>：不可信输入不得控制认证请求的发送目标，
        不可信 origin 不会收到登录令牌。
      </p>
    </details>
  </div>
</template>

<style scoped>
.cp { display: grid; gap: var(--space-5); }

.cp-status {
  display: flex; align-items: center; gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--border); border-left: 3px solid var(--gray-400);
  border-radius: var(--radius-md); background: var(--surface-2);
}
.cp-status.is-ok { border-left-color: var(--ok); background: var(--ok-soft); border-color: var(--ok-border); }
.cp-status.is-bad { border-left-color: var(--bad); background: var(--bad-soft); border-color: var(--bad-border); }
.cp-status.is-busy { border-left-color: var(--accent); background: var(--brand-softer); border-color: var(--brand-border); }
.cp-dot { width: 8px; height: 8px; flex: 0 0 auto; border-radius: 50%; background: var(--gray-400); }
.cp-status.is-ok .cp-dot { background: var(--ok); }
.cp-status.is-bad .cp-dot { background: var(--bad); }
.cp-status.is-busy .cp-dot { background: var(--accent); animation: pulse-soft 1.2s var(--ease) infinite; }
.cp-status-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.cp-status-main strong { font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.cp-status-main span { font-size: var(--fs-12); line-height: 1.55; color: var(--muted); word-break: break-word; }

.cp-form { border-top: 1px solid var(--border-subtle); padding-top: var(--space-5); }
.cp-form-head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--space-3); flex-wrap: wrap; margin-bottom: var(--space-4); }
.cp-form-titles { min-width: 0; }
.cp-form-titles h3 { font-size: var(--fs-13); font-weight: 650; }
.cp-form-titles p { margin-top: 3px; font-size: var(--fs-12); line-height: 1.6; color: var(--faint); }
.cp-warn, .cp-hint { margin-top: var(--space-2); font-size: var(--fs-11); line-height: 1.65; }
.cp-warn { color: var(--warn); }
.cp-hint { color: var(--faint); }
.cp-warn code, .cp-hint code { font-family: var(--mono); font-size: var(--fs-11); }

.cp-actions { display: flex; gap: var(--space-2); flex-wrap: wrap; margin-top: var(--space-4); }
.cp-feedback {
  display: flex; align-items: center; gap: var(--space-2);
  margin-top: var(--space-3); padding: var(--space-2) var(--space-3);
  border: 1px solid var(--ok-border); border-radius: var(--radius-sm);
  background: var(--ok-soft); color: var(--ok);
  font-size: var(--fs-12); line-height: 1.55; word-break: break-word;
}

.cp-current { display: grid; gap: 6px; min-width: 0; }
.cp-label { font-size: var(--fs-11); font-weight: 650; letter-spacing: 0.04em; color: var(--faint); }
.cp-value {
  display: block; padding: var(--space-3);
  border: 1px solid var(--border); border-radius: var(--radius-sm);
  background: var(--code-bg); color: var(--gray-800);
  font-family: var(--mono); font-size: var(--fs-12);
  word-break: break-all; line-height: 1.6;
}

.cp-details { border-top: 1px solid var(--border-subtle); padding-top: var(--space-4); }
.cp-details summary { cursor: pointer; font-size: var(--fs-12); font-weight: 600; color: var(--muted); }
.cp-details summary:hover { color: var(--brand); }
.cp-kv { display: grid; gap: 10px; margin-top: var(--space-3); }
.cp-kv > div { display: grid; grid-template-columns: 78px minmax(0, 1fr); gap: var(--space-2); align-items: baseline; }
.cp-kv span { font-size: var(--fs-11); color: var(--faint); }
.cp-kv strong { font-size: var(--fs-12); font-weight: 550; color: var(--text); word-break: break-word; min-width: 0; }
.cp-kv .mono { font-weight: 500; font-size: var(--fs-11); }
.cp-kv code { font-family: var(--mono); font-size: var(--fs-11); background: var(--code-bg); padding: 1px 4px; border-radius: 4px; }
.cp-details-note { margin-top: var(--space-3); font-size: var(--fs-11); line-height: 1.7; color: var(--faint); }
.cp-details-note code { font-family: var(--mono); font-size: var(--fs-11); }

@media (max-width: 700px) {
  .cp-status { flex-wrap: wrap; }
  .cp-status :deep(.btn) { width: 100%; min-height: 40px; }
  .cp-actions :deep(.btn) { flex: 1 1 120px; min-height: 40px; }
  .cp-kv > div { grid-template-columns: 68px minmax(0, 1fr); }
}
</style>
